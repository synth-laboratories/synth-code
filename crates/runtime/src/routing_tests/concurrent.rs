//! Drive Core and two delegated turns through repeated recovery on disk.
use super::*;
use crate::step_settle::settle_steps;
use std::fs;
use std::future::{Future, poll_fn};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};

const DELEGATE: &str = r#"{"call_id":"d1","name":"delegate_subagents","arguments":"{\"assignments\":[{\"id\":\"scout\",\"goal\":\"Map\"},{\"id\":\"tester\",\"goal\":\"Test\"}]}"}"#;
const BEFORE: &str = "Durability fixture role revision before restart.";
const AFTER: &str = "Durability fixture role revision after restart.";
const LIMIT: usize = 192;

#[derive(Default)]
struct Requests {
    // Store the first request and the receiver's immutable answer across daemon loss.
    steps: Vec<(String, String, StepReceipt)>,
    retries: usize,
}

#[derive(Clone)]
struct Scripted {
    requests: Arc<Mutex<Requests>>,
    script: &'static [&'static str],
    release_parent: Option<Arc<AtomicBool>>,
}

fn same_request(old: (&str, &str), new: (&str, &str)) -> Result<()> {
    ensure!(old.0 == new.0, "retry changed its operation identity");
    ensure!(old.1 == new.1, "retry changed its request bytes");
    Ok(())
}

impl StepTransport for Scripted {
    async fn send(&mut self, body: &RawValue, key: &str) -> Result<StepReceipt> {
        let step = serde_json::from_str::<Head>(body.get())?.step as usize;
        ensure!(step < self.script.len(), "unexpected model step {step}");
        let mut answer = Answers {
            script: self.script.to_vec(),
            sent: Arc::default(),
        };
        let candidate = answer.send(body, key).await?;
        let receipt = {
            let mut receiver = self
                .requests
                .lock()
                .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
            if let Some((old_key, old_body, previous)) = receiver.steps.get(step) {
                same_request((old_key, old_body), (key, body.get()))?;
                let previous = previous.clone();
                receiver.retries += 1;
                previous
            } else {
                ensure!(step == receiver.steps.len(), "skipped model step {step}");
                receiver
                    .steps
                    .push((key.to_owned(), body.get().to_owned(), candidate.clone()));
                candidate
            }
        };
        // The receiver already has an answer even if the runtime loses the reply.
        boundary().await;
        if step == 1 {
            if let Some(release) = &self.release_parent {
                poll_fn(|_| {
                    if release.load(Ordering::Relaxed) {
                        Poll::Ready(())
                    } else {
                        Poll::Pending
                    }
                })
                .await;
            }
        }
        Ok(receipt)
    }
}

async fn drive(db: &Mutex<Connection>, id: &str, mut model: Scripted, resumed: bool) -> Result<()> {
    let journal = Lane(db);
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    if resumed {
        let resume = StepResume {
            rebuild: crate::step_surface::rebuild_step_turn,
            registry,
            transport: Box::new(move |_, _| Ok(model.clone())),
            surface: Box::new(DrainSurface::default()),
        };
        let result = resume_step_turn(&journal, &resume, RUN, id, &|| false).await?;
        ensure!(
            matches!(result, StepResumed::Settled(_)),
            "{id} did not settle: {result:?}"
        );
    } else {
        locked(db, |db| {
            crate::turn_settlement::step_turn_started(db, RUN, id)
        })?;
        boundary().await;
        let turn = dispatched(db, id)?;
        let outcome =
            drive_cancellable(&journal, &registry, &turn.view(), &mut model, &|| false).await?;
        let StepLoopOutcome::Finished(receipt) = outcome else {
            anyhow::bail!("{id} did not finish");
        };
        settle_steps(&journal, RUN, id, receipt).await?;
    }
    Ok(())
}

fn journal_events(db: &Mutex<Connection>) -> Result<Vec<String>> {
    locked(db, |db| {
        let mut query = db.prepare(
            "SELECT json_array(seq,kind,cause,payload) FROM events WHERE run=? ORDER BY seq",
        )?;
        let rows = query.query_map([RUN], |row| row.get(0))?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    })
}

fn prefix(before: &[String], after: &[String]) -> Result<()> {
    ensure!(
        after.starts_with(before),
        "committed journal prefix changed"
    );
    Ok(())
}

fn deliveries(expected: &[i64], actual: &[i64]) -> Result<()> {
    ensure!(
        expected == actual,
        "delivery conservation: expected {expected:?}, observed {actual:?}"
    );
    Ok(())
}

fn reopen(db: &Mutex<Connection>) -> Result<()> {
    locked(db, |db| {
        let old = std::mem::replace(db, Connection::open_in_memory()?);
        old.close().map_err(|(_, error)| error)?;
        *db = crate::journal::open(std::path::Path::new("."))?;
        Ok(())
    })
}

#[derive(Default, serde::Serialize)]
struct Coverage {
    polls: usize,
    daemon_losses: usize,
    recovery_losses: usize,
    losses_by_startup_pass: [usize; 6],
    unique_requests: usize,
    retries: usize,
    committed_events: usize,
    delegate_results: usize,
}

// Interrupt startup between production recovery passes. These tests use a clean
// SQLite close, with no active transaction at the injected startup boundary.
fn restart_during_recovery(
    db: &Mutex<Connection>,
    cut: usize,
    coverage: &mut Coverage,
) -> Result<()> {
    type Pass = fn(&mut Connection) -> Result<()>;
    let passes: [Pass; 6] = [
        crate::surface::view::recover_detached_panels,
        crate::turn_settlement::recover,
        crate::effect_delivery::recover,
        crate::rex_custody::delivery::recover,
        crate::advice::recover,
        crate::approval_grants::close_stale,
    ];
    let original = journal_events(db)?;
    reopen(db)?;
    coverage.daemon_losses += 1;
    for pass in &passes[..cut] {
        locked(db, *pass)?;
    }
    let interrupted = journal_events(db)?;
    prefix(&original, &interrupted)?;
    reopen(db)?;
    coverage.recovery_losses += 1;
    coverage.losses_by_startup_pass[cut - 1] += 1;
    for pass in passes {
        locked(db, pass)?;
    }
    let recovered = journal_events(db)?;
    ensure!(stable(db)?.len() <= 3, "unexpected recovery wakes");
    ensure!(
        recovered == journal_events(db)?,
        "recovery appended events after its fixed point"
    );
    prefix(&interrupted, &recovered)?;
    Ok(())
}

type Actor<'a> = Pin<Box<dyn Future<Output = Result<()>> + 'a>>;

fn tick(
    actor: &mut Option<Actor<'_>>,
    name: char,
    trace: &mut String,
    coverage: &mut Coverage,
) -> Result<()> {
    let Some(worker) = actor.as_mut() else {
        return Ok(());
    };
    trace.push(name);
    coverage.polls += 1;
    if let Poll::Ready(result) = worker
        .as_mut()
        .poll(&mut std::task::Context::from_waker(Waker::noop()))
    {
        result.with_context(|| format!("actor {name}"))?;
        *actor = None;
    }
    Ok(())
}

fn claim_child(db: &Mutex<Connection>) -> Result<String> {
    locked(db, |db| match crate::composition::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => Ok(id),
        other => anyhow::bail!("expected a child claim, got dispatch={}", other.is_some()),
    })
}

fn request_count(model: &Scripted) -> Result<usize> {
    Ok(model
        .requests
        .lock()
        .map_err(|_| anyhow::anyhow!("receiver poisoned"))?
        .steps
        .len())
}

fn verify_delivery(db: &Mutex<Connection>, parent: &Scripted) -> Result<()> {
    let expected = locked(db, |db| {
        let mut query =
            db.prepare("SELECT seq FROM inbox WHERE run=? AND recipient='core' ORDER BY seq")?;
        let rows = query.query_map([RUN], |row| row.get::<_, i64>(0))?;
        Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
    })?;
    ensure!(
        expected.len() == 3,
        "expected two delegate results and the queued fixture input: {expected:?}"
    );
    let observed: String = locked(db, |db| {
        Ok(db.query_row(
            "SELECT events FROM turn_step_inbox WHERE run=? AND turn=? AND step=2",
            [RUN, super::super::super::step_park::TURN],
            |row| row.get(0),
        )?)
    })?;
    deliveries(&expected, &serde_json::from_str::<Vec<i64>>(&observed)?)?;
    ensure!(
        count(
            db,
            "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL"
        )? == 0
    );
    ensure!(
        count(db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")? == 1,
        "duplicate delivery rows"
    );
    let receiver = parent
        .requests
        .lock()
        .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
    ensure!(receiver.steps.len() == 3, "parent skipped a model step");
    for (_, body, _) in &receiver.steps {
        ensure!(
            body.contains(BEFORE) && !body.contains(AFTER),
            "parent role document was not pinned"
        );
    }
    for text in ["Subagent scout", "Subagent tester", "input-during-recovery"] {
        ensure!(
            receiver.steps[1].1.matches(text).count() == 0,
            "early or rewritten request: {text}"
        );
        ensure!(
            receiver.steps[2].1.matches(text).count() == 1,
            "wrong model delivery: {text}"
        );
    }
    Ok(())
}

fn run(seed: u64, trace: &mut String, coverage: &mut Coverage) -> Result<()> {
    use super::super::super::step_park::{TURN, fixture};
    let mut random_state = seed;
    let fixture = fixture("concurrent-recovery")?;
    let db = &fixture.db;
    fs::create_dir("agents")?;
    // Override only the workspace bodies. The shipped role configuration still
    // selects these paths and the journal binds them to this fixture workspace.
    fs::write("agents/core.md", BEFORE)?;
    fs::write("agents/subagent.md", BEFORE)?;
    let root = std::env::current_dir()?;
    locked(db, |db| {
        db.execute(
            "INSERT INTO binding VALUES(1,?)",
            [root.to_str().context("workspace UTF-8")?],
        )?;
        db.execute_batch("VACUUM INTO 'journal.sqlite'")?;
        Ok(())
    })?;
    reopen(db)?;
    let release = Arc::new(AtomicBool::new(false));
    let parent = Scripted {
        requests: Arc::default(),
        script: &[DELEGATE, CALL, ""],
        release_parent: Some(release.clone()),
    };
    let child = || Scripted {
        requests: Arc::default(),
        script: &[CALL, ""],
        release_parent: None,
    };
    let models = [parent, child(), child()];
    let mut core: Option<Actor<'_>> = Some(Box::pin(drive(db, TURN, models[0].clone(), false)));
    for _ in 0..LIMIT {
        tick(&mut core, 'p', trace, coverage)?;
        if request_count(&models[0])? == 2 {
            break;
        }
    }
    ensure!(
        request_count(&models[0])? == 2,
        "parent did not reach its outstanding request"
    );
    let turns = [TURN.to_owned(), claim_child(db)?, claim_child(db)?];
    let mut actors = [
        core,
        Some(Box::pin(drive(db, &turns[1], models[1].clone(), false)) as Actor<'_>),
        Some(Box::pin(drive(db, &turns[2], models[2].clone(), false)) as Actor<'_>),
    ];
    for epoch in 0..=3 {
        let budget = if epoch == 3 {
            LIMIT
        } else {
            1 + random(&mut random_state) % 14
        };
        for poll in 0..budget {
            let actor = if epoch == 3 {
                poll % 3
            } else {
                random(&mut random_state) % 3
            };
            tick(&mut actors[actor], ['p', 'a', 'b'][actor], trace, coverage)?;
            if actors[1].is_none() && actors[2].is_none() {
                break;
            }
        }
        if actors[1].is_none() && actors[2].is_none() {
            break;
        }
        ensure!(epoch != 3, "fair drain left a child running");
        drop(actors);
        let cut = 1 + random(&mut random_state) % 6;
        trace.push('|');
        trace.push(char::from(b'0' + cut as u8));
        restart_during_recovery(db, cut, coverage)?;
        fs::write("agents/core.md", AFTER)?;
        fs::write("agents/subagent.md", AFTER)?;
        let wakes = stable(db)?;
        actors = std::array::from_fn(|i| {
            wakes
                .contains(&turns[i])
                .then(|| Box::pin(drive(db, &turns[i], models[i].clone(), true)) as Actor<'_>)
        });
    }
    ensure!(
        matches!(phase(db, TURN)?.as_str(), "running" | "awaiting_approval"),
        "parent lost while waiting for children"
    );
    ensure!(
        count(db, READY_WAKES)? == 1,
        "expected a delegation wake after the last child"
    );
    drop(actors);
    trace.push_str("|5");
    restart_during_recovery(db, 5, coverage)?;
    fs::write("agents/core.md", AFTER)?;
    ensure!(
        count(
            db,
            "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND id LIKE 'delegation-%' AND state='paused'"
        )? == 1,
        "startup did not pause the outstanding delegation wake"
    );
    // This delivery is deliberately later than the parent's pinned step 1.
    locked(db, |db| queue_to_core(db, "input-during-recovery"))?;
    ensure!(
        stable(db)? == [TURN],
        "parent never became the sole runnable turn"
    );
    release.store(true, Ordering::Relaxed);
    let mut core: Option<Actor<'_>> = Some(Box::pin(drive(db, TURN, models[0].clone(), true)));
    for _ in 0..LIMIT {
        tick(&mut core, 'p', trace, coverage)?;
        if core.is_none() {
            break;
        }
    }
    ensure!(core.is_none(), "parent did not finish");
    verify_delivery(db, &models[0])?;
    let expected_steps = [3, 2, 2];
    for ((turn, model), expected) in turns.iter().zip(models.iter()).zip(expected_steps) {
        ensure!(phase(db, turn)? == "complete", "{turn} did not complete");
        let requests = model
            .requests
            .lock()
            .map_err(|_| anyhow::anyhow!("receiver poisoned"))?;
        ensure!(
            requests.steps.len() == expected,
            "{turn} skipped a model step"
        );
        coverage.unique_requests += requests.steps.len();
        coverage.retries += requests.retries;
    }
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='turn.finished'"
        )? == 3,
        "duplicate terminal settlement"
    );
    ensure!(
        count(
            db,
            "SELECT count(*) FROM nodes WHERE run=? AND id IN ('scout','tester') AND state='open'"
        )? == 0,
        "orphaned delegate"
    );
    ensure!(
        count(
            db,
            "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND id LIKE 'delegation-%' AND state IN ('ready','paused','blocked')"
        )? == 0,
        "delivery left an obsolete parent wake"
    );
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='wake.superseded' AND json_extract(payload,'$.reason')='delivered_at_step'"
        )? == 1,
        "step delivery must journal exactly one wake retirement"
    );
    ensure!(
        locked(db, |db| Ok(crate::advice::resume(db, RUN)?.resumed))? == 0,
        "owner resume revived the obsolete delegation wake"
    );
    ensure!(stable(db)?.is_empty(), "terminal work was resurrected");
    ensure!(
        locked(db, |db| Ok(crate::composition::claim(db)?.is_none()))?,
        "extra work after completion"
    );
    coverage.committed_events += journal_events(db)?.len();
    coverage.delegate_results += 2;
    Ok(())
}

#[tokio::test]
async fn concurrent_parent_recovers_with_delegates() -> Result<()> {
    if reran_with_provider("interleave::concurrent::concurrent_parent_recovers_with_delegates")? {
        return Ok(());
    }
    let (first_seed, seeds) = super::seed_range(8, 128)?;
    let mut coverage = Coverage::default();
    for seed in first_seed..first_seed + seeds {
        let mut trace = String::new();
        tokio::task::unconstrained(async { run(seed, &mut trace, &mut coverage) })
            .await
            .with_context(|| format!("seed={seed} polls={trace}"))?;
    }
    ensure!(
        coverage.retries >= seeds as usize,
        "missing interrupted model replies"
    );
    if seeds == 128 {
        ensure!(
            coverage
                .losses_by_startup_pass
                .iter()
                .all(|count| *count > 0),
            "missed a startup recovery pass"
        );
    }
    println!(
        "TEMPER_COVERAGE concurrent {{\"first_seed\":{first_seed},\"seeds\":{seeds},\"counts\":{}}}",
        serde_json::to_string(&coverage)?
    );
    Ok(())
}

#[test]
fn concurrent_oracles_detect_corruption() -> Result<()> {
    let original = [String::from("first"), String::from("second")];
    prefix(
        &original,
        &[
            original[0].clone(),
            original[1].clone(),
            String::from("later"),
        ],
    )?;
    ensure!(prefix(&original, &[original[1].clone(), original[0].clone()]).is_err());
    ensure!(prefix(&original, &original[..1]).is_err());
    same_request(("key", "body"), ("key", "body"))?;
    ensure!(same_request(("key", "body"), ("key", "changed")).is_err());
    ensure!(same_request(("key", "body"), ("another-key", "body")).is_err());
    deliveries(&[4, 6], &[4, 6])?;
    ensure!(deliveries(&[4, 6], &[4]).is_err());
    ensure!(deliveries(&[4, 6], &[4, 6, 6]).is_err());
    ensure!(deliveries(&[4, 6], &[6, 4]).is_err());
    Ok(())
}

#[path = "checkpoint_recovery.rs"]
mod checkpoint_recovery;
