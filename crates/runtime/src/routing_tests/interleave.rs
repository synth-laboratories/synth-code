//! The scheduler polls one real child worker to its next journal or model
//! boundary. A daemon loss drops *all* workers, including suspended siblings.
use super::*;
use crate::step_loop::StepJournal;
use anyhow::ensure;
use std::task::{Poll, Waker};

const CALL: &str = r#"{"call_id":"probe","name":"no_such_tool","arguments":"{}"}"#;
const DRAIN_POLLS: usize = 128;

// One cooperative suspension. No background work or wall clock decides the order.
async fn boundary() {
    let mut first = true;
    std::future::poll_fn(|cx| {
        if std::mem::take(&mut first) {
            cx.waker().wake_by_ref();
            Poll::Pending
        } else {
            Poll::Ready(())
        }
    })
    .await;
}

struct Lane<'a>(&'a Mutex<Connection>);
impl StepJournal for Lane<'_> {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let result = self.0.transact(work).await.inspect_err(|error| {
            eprintln!("interleave journal error {error:#}");
        })?;
        boundary().await;
        Ok(result)
    }
}

#[derive(Default)]
struct Receiver {
    requests: [Option<(String, String)>; 2],
    answered: usize,
    retries: usize,
}

struct Adapter(Arc<Mutex<Receiver>>);
impl StepTransport for Adapter {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        let step = serde_json::from_str::<Head>(request.get())?.step as usize;
        {
            let mut data = self
                .0
                .lock()
                .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
            ensure!(
                step == data.answered && step < 2,
                "unexpected step {step} after {} answers",
                data.answered
            );
            let identity = (key.to_owned(), request.get().to_owned());
            if let Some(old) = &data.requests[step] {
                ensure!(old == &identity, "retry identity drift at step {step}");
                data.retries += 1;
            } else {
                data.requests[step] = Some(identity);
            }
        }
        boundary().await;
        let answer = Answers {
            script: vec![CALL, ""],
            sent: Arc::default(),
        }
        .send(request, key)
        .await?;
        // No suspension until the driver commits the answer.
        self.0
            .lock()
            .map_err(|_| anyhow::anyhow!("receiver poisoned"))?
            .answered += 1;
        Ok(answer)
    }
}

async fn worker(db: &Mutex<Connection>, turn: &str, receiver: Arc<Mutex<Receiver>>) -> Result<()> {
    let resume = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::WorkspaceAndAgent),
        transport: Box::new(move |_, _| Ok(Adapter(receiver.clone()))),
        surface: Box::new(DrainSurface::default()),
    };
    let result = resume_step_turn(&Lane(db), &resume, RUN, turn, &|| false).await?;
    if !matches!(result, StepResumed::Settled(_)) {
        let detail: String =
            locked(db, |db| {
                Ok(db.query_row(
            "SELECT payload FROM events WHERE kind='turn.finished' ORDER BY seq DESC LIMIT 1",
            [], |r|r.get(0))?)
            })?;
        anyhow::bail!("{turn} {result:?} last terminal {detail}");
    }
    Ok(())
}

#[derive(Debug, PartialEq)]
struct Snapshot {
    wakes: Vec<String>,
    rows: Vec<String>,
}

// Use the same startup order as main. A second recovery must not change
// ownership, receipts, inbox consumption, scheduler state or append events.
fn recover(db: &Mutex<Connection>) -> Result<Snapshot> {
    locked(db, |db| {
        crate::turn_settlement::recover(db)?;
        crate::effect_delivery::recover(db)?;
        crate::advice::recover(db)?;
        let wakes = crate::turn_settlement::sweep_settled_parked_turns(db)?
            .into_iter()
            .map(|wake| wake.turn)
            .collect();
        let mut rows = Vec::new();
        for sql in [
            "SELECT json_array(id,phase) FROM jobs ORDER BY id",
            "SELECT json_array(id,state) FROM module_jobs ORDER BY id",
            "SELECT json_array(turn,step,state,idempotency_key,request_digest,receipt) FROM turn_steps ORDER BY turn,step",
            "SELECT json_array(turn,step,call_id,state,output) FROM turn_step_calls ORDER BY turn,step,ordinal",
            "SELECT json_array(seq,recipient,message,consumed) FROM inbox ORDER BY seq",
            "SELECT json_array(id,phase) FROM effects ORDER BY id",
            "SELECT json_array(count(*),max(seq)) FROM events",
        ] {
            let mut q = db.prepare(sql)?;
            for row in q.query_map([], |r| r.get::<_, String>(0))? {
                rows.push(row?);
            }
        }
        Ok(Snapshot { wakes, rows })
    })
}

fn stable(db: &Mutex<Connection>) -> Result<Vec<String>> {
    let first = recover(db)?;
    let second = recover(db)?;
    ensure!(
        first == second,
        "recovery is not idempotent: {first:?} vs {second:?}"
    );
    Ok(second.wakes)
}

#[derive(Default, Debug, serde::Serialize)]
struct Stats {
    crashes: usize,
    retries: usize,
    paused: usize,
    polls: usize,
    orders: [usize; 2],
}

fn random(seed: &mut u64) -> usize {
    *seed = seed
        .wrapping_mul(6364136223846793005)
        .wrapping_add(1442695040888963407);
    (*seed >> 32) as usize
}

fn run_pair(mut seed: u64, stats: &mut Stats, trace: &mut String) -> Result<()> {
    let fixture = super::super::step_park::fixture("interleave")?;
    let db = &fixture.db;
    let turns = delegate_pair(db)?;
    let receivers: [Arc<Mutex<Receiver>>; 2] = Default::default();
    let faults = random(&mut seed) % 5;
    let mut wakes = stable(db)?;
    for epoch in 0..=faults {
        let mut actors = [0, 1].map(|i| {
            wakes
                .contains(&turns[i])
                .then(|| Box::pin(worker(db, &turns[i], receivers[i].clone())))
        });
        let drain = epoch == faults;
        let budget = if drain {
            DRAIN_POLLS
        } else {
            1 + random(&mut seed) % 21
        };
        for tick in 0..budget {
            if actors.iter().all(Option::is_none) {
                break;
            }
            let mut i = if drain {
                tick % 2
            } else {
                random(&mut seed) % 2
            };
            if actors[i].is_none() {
                i = 1 - i;
            }
            let actor = actors[i].as_mut().context("lost actor")?;
            stats.polls += 1;
            trace.push(if i == 0 { 'a' } else { 'b' });
            let mut cx = std::task::Context::from_waker(Waker::noop());
            if let Poll::Ready(result) = actor.as_mut().poll(&mut cx) {
                result?;
                actors[i] = None;
            }
        }
        if drain {
            ensure!(actors.iter().all(Option::is_none), "fair drain exhausted");
            break;
        }
        drop(actors);
        trace.push('|');
        stats.crashes += 1;
        wakes = stable(db)?;
        for turn in &turns {
            ensure!(
                wakes.contains(turn) == (phase(db, turn)? != "complete"),
                "wrong wake {turn}"
            );
        }
    }
    for (turn, receiver) in turns.iter().zip(receivers) {
        let data = receiver
            .lock()
            .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
        stats.retries += data.retries;
        ensure!(
            data.answered == 2 && phase(db, turn)? == "complete",
            "incomplete {turn}"
        );
    }
    ensure!(
        count(
            db,
            "SELECT count(*) FROM turn_step_calls WHERE run=? AND state='settled'"
        )? == 2
    );
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='turn.finished'"
        )? == 3
    );
    finish_parent(db, stats, seed & 1 == 0)
}

fn finish_parent(db: &Mutex<Connection>, stats: &mut Stats, restart_parent: bool) -> Result<()> {
    ensure!(
        count(
            db,
            "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL"
        )? == 2
    );
    if restart_parent {
        ensure!(stable(db)?.is_empty());
    }
    if count(db, READY_WAKES)? == 0 {
        ensure!(
            count(
                db,
                "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND state='paused'"
            )? == 1,
            "unexplained missing delegation wake"
        );
        ensure!(
            locked(db, |db| Ok(crate::advice::resume(db, RUN)?.resumed))? == 1,
            "missing paused wake"
        );
        stats.paused += 1;
    }
    ensure!(count(db, READY_WAKES)? == 1, "expected one parent wake");
    let (id, body) = locked(db, |db| match crate::composition::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) => {
            Ok((id, serde_json::to_string(&work)?))
        }
        _ => anyhow::bail!("parent never reclaimed its work"),
    })?;
    for name in ["Subagent scout", "Subagent tester"] {
        ensure!(
            body.matches(name).count() == 1,
            "wrong delivery count for {name}"
        );
    }
    stats.orders[usize::from(body.find("Subagent scout") > body.find("Subagent tester"))] += 1;
    ensure!(
        settle_core_then_claim(db, &id)?.is_none(),
        "duplicate parent claim"
    );
    ensure!(stable(db)?.is_empty());
    ensure!(
        count(
            db,
            "SELECT count(*) FROM inbox WHERE run=? AND consumed IS NULL"
        )? == 0
    );
    Ok(())
}

fn seed_range(quick: u64, stress: u64) -> Result<(u64, u64)> {
    if let Some(value) = std::env::var_os("TEMPER_RUNTIME_SEED") {
        let seed = value
            .to_str()
            .context("runtime replay seed must be UTF-8")?
            .parse::<u64>()?;
        ensure!(
            seed < u64::MAX,
            "runtime replay seed must be below u64::MAX"
        );
        return Ok((seed, 1));
    }
    let seeds = match std::env::var("TEMPER_SCALE") {
        Ok(value) if value == "1" => stress,
        Err(std::env::VarError::NotPresent) => quick,
        _ => anyhow::bail!("expected TEMPER_SCALE=1 for runtime stress"),
    };
    Ok((0, seeds))
}

#[tokio::test]
async fn interleaved_delegates() -> Result<()> {
    if reran_with_provider("interleave::interleaved_delegates")? {
        return Ok(());
    }
    let (first_seed, seeds) = seed_range(12, 1024)?;
    let mut stats = Stats::default();
    let mut failures = 0;
    let mut first = None;
    for seed in first_seed..first_seed + seeds {
        tokio::task::yield_now().await;
        let mut trace = String::new();
        let result =
            tokio::task::unconstrained(async { run_pair(seed, &mut stats, &mut trace) }).await;
        if let Err(error) = result {
            failures += 1;
            if failures <= 3 {
                eprintln!("seed={seed} polls={trace} error={error:#}");
            }
            first.get_or_insert_with(|| error.context(format!("seed={seed} polls={trace}")));
            if failures >= 8 {
                break;
            }
        }
        if (seed - first_seed + 1) % 128 == 0 {
            println!("interleave progress={} {stats:?}", seed + 1);
        }
    }
    if let Some(error) = first {
        return Err(error.context(format!("{failures} failed schedules")));
    }
    println!("interleaved_delegates seeds={seeds} {stats:?}");
    println!(
        "TEMPER_COVERAGE interleave {{\"first_seed\":{first_seed},\"seeds\":{seeds},\"counts\":{}}}",
        serde_json::to_string(&stats)?
    );
    if std::env::var_os("TEMPER_RUNTIME_SEED").is_none() {
        ensure!(stats.crashes > 0 && stats.paused > 0 && stats.orders.iter().all(|n| *n > 0));
    }
    Ok(())
}

#[path = "concurrent.rs"]
mod concurrent;
