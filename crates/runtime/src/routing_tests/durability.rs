//! Deterministic crash schedules over the production Temper step loop.
//! Drop the driver after a successful journal phase or a model send, before
//! the caller sees its result. Reopen SQLite and throw away all worker state.
use super::super::step_park::{TURN, fixture};
use super::*;
use crate::step_loop::StepJournal;
use crate::step_settle::{StepPark, park_step_turn};
use anyhow::ensure;
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::sync::Notify;

#[derive(Default)]
struct Schedule {
    cuts: Vec<usize>,
    position: AtomicUsize,
    crash: Notify,
    lost: AtomicUsize,
    requests: Mutex<Vec<(u32, String, String)>>,
}

impl Schedule {
    async fn boundary(&self) {
        let index = self.position.fetch_add(1, Ordering::SeqCst);
        if self.cuts.contains(&index) {
            self.crash.notify_one();
            std::future::pending::<()>().await;
        }
    }
}

struct Driver<'a> {
    db: &'a Mutex<Connection>,
    plan: Arc<Schedule>,
}

impl StepJournal for Driver<'_> {
    async fn transact<R: Send + 'static>(
        &self,
        work: impl FnOnce(&mut Connection) -> Result<R> + Send + 'static,
    ) -> Result<R> {
        let result = self.db.transact(work).await?;
        self.plan.boundary().await;
        Ok(result)
    }
}

struct Model(Arc<Schedule>);

impl StepTransport for Model {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        let head: Head = serde_json::from_str(request.get())?;
        ensure!(head.step <= 1, "unexpected model step {}", head.step);
        {
            let mut requests = self
                .0
                .requests
                .lock()
                .map_err(|_| anyhow::anyhow!("trace poisoned"))?;
            if let Some((last, old_key, bytes)) = requests.last() {
                ensure!(head.step >= *last, "step regressed");
                if head.step == *last {
                    ensure!(
                        old_key == key && bytes == request.get(),
                        "retry changed key or bytes"
                    );
                }
            }
            requests.push((head.step, key.to_owned(), request.get().to_owned()));
        }
        if self
            .0
            .cuts
            .contains(&self.0.position.load(Ordering::SeqCst))
        {
            self.0.lost.fetch_add(1, Ordering::SeqCst);
        }
        self.0.boundary().await;
        Answers {
            script: vec![CREATE, ""],
            sent: Arc::default(),
        }
        .send(request, key)
        .await
    }
}

// Project immutable facts in this script’s causal order, excluding transient
// ownership, wakeups and timestamps. Each observation must extend the last.
fn facts(db: &Mutex<Connection>) -> Result<Vec<String>> {
    locked(db, |db| {
        let mut query = db.prepare(
            "SELECT json_array(step,request_digest,idempotency_key,receipt)
             FROM turn_steps WHERE run=? AND turn=? AND answered_seq IS NOT NULL ORDER BY step",
        )?;
        let mut rows = query
            .query_map([RUN, TURN], |row| row.get(0))?
            .collect::<rusqlite::Result<Vec<String>>>()?;
        let mut calls = db.prepare(
            "SELECT json_array(step,call_id,effect_id,output) FROM turn_step_calls
             WHERE run=? AND turn=? AND state='settled' ORDER BY step,ordinal",
        )?;
        let outputs = calls
            .query_map([RUN, TURN], |row| row.get(0))?
            .collect::<rusqlite::Result<Vec<String>>>()?;
        ensure!(outputs.len() <= 1 && rows.len() <= 2, "duplicate facts");
        if let Some(output) = outputs.into_iter().next() {
            ensure!(!rows.is_empty(), "call settled before answer");
            rows.insert(1, output);
        }
        Ok(rows)
    })
}

fn reopen(db: &Mutex<Connection>) -> Result<Vec<String>> {
    let before = facts(db)?;
    locked(db, |db| {
        let old = std::mem::replace(db, Connection::open_in_memory()?);
        old.close().map_err(|(_, error)| error)?;
        *db = crate::journal::open(std::path::Path::new("."))?;
        Ok(())
    })?;
    let wakes = locked(db, |db| {
        crate::turn_settlement::recover(db)?;
        crate::effect_delivery::recover(db)?;
        Ok(crate::turn_settlement::sweep_settled_parked_turns(db)?
            .into_iter()
            .map(|wake| wake.turn)
            .collect())
    })?;
    ensure!(
        facts(db)?.starts_with(&before),
        "recovery rewrote a committed fact"
    );
    Ok(wakes)
}

impl Driver<'_> {
    async fn dispatch(&self) -> Result<()> {
        let owned = dispatched(self.db, TURN)?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut model = Model(self.plan.clone());
        let StepLoopOutcome::AwaitingApproval { effect_ids } =
            drive_cancellable(self, &registry, &owned.view(), &mut model, &|| false).await?
        else {
            anyhow::bail!("create_file did not request approval")
        };
        ensure!(park_step_turn(self, RUN, TURN, effect_ids).await? == StepPark::Parked);
        Ok(())
    }

    async fn resume(&self) -> Result<()> {
        let plan = self.plan.clone();
        let resume = StepResume {
            rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
            registry: ToolRegistry::new(ToolSurface::Workspace),
            transport: Box::new(move |_, _| Ok(Model(plan.clone()))),
            surface: Box::new(DrainSurface::default()),
        };
        let result = resume_step_turn(self, &resume, RUN, TURN, &|| false).await?;
        ensure!(
            matches!(result, StepResumed::Settled(_) | StepResumed::Parked),
            "{result:?}"
        );
        Ok(())
    }

    async fn decide(&self, approve: bool) -> Result<()> {
        ensure!(
            !std::path::Path::new("notes/new.txt").try_exists()?,
            "unapproved write"
        );
        let id = locked(self.db, |db| {
            let (id, digest): (String, String) =
                db.query_row("SELECT id,digest FROM effects WHERE run=?", [RUN], |r| {
                    Ok((r.get(0)?, r.get(1)?))
                })?;
            let tx = db.transaction()?;
            if approve {
                crate::effect_delivery::approve(&tx, RUN, &id, &digest)?;
            } else {
                crate::effect_delivery::deny(&tx, RUN, &id, &digest)?;
            }
            tx.commit()?;
            Ok(id)
        })?;
        if approve {
            let step = locked(self.db, |db| {
                crate::effect_delivery::execute(db, RUN, &id, &|| {})
            })?;
            locked(self.db, |db| {
                crate::effect_worker::settle_inline(
                    db,
                    crate::effect_worker::Step::file(step),
                    &|| {},
                )?;
                Ok(())
            })?;
        }
        self.plan.boundary().await;
        Ok(())
    }
}

#[derive(Debug, PartialEq, Eq)]
struct Outcome {
    messages: Vec<String>,
    call: (String, String, String),
    file: Option<String>,
}

fn outcome(db: &Mutex<Connection>, file: &std::path::Path) -> Result<Outcome> {
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='turn.finished'"
        )? == 1,
        "expected one terminal fact"
    );
    let (messages, call) = locked(db, |db| {
        let mut query =
            db.prepare("SELECT messages FROM turn_steps WHERE run=? AND turn=? ORDER BY step")?;
        let messages = query
            .query_map([RUN, TURN], |r| r.get(0))?
            .collect::<rusqlite::Result<Vec<String>>>()?;
        let call = db.query_row(
            "SELECT call_id,name,arguments FROM turn_step_calls WHERE run=? AND turn=?",
            [RUN, TURN],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )?;
        Ok((messages, call))
    })?;
    let file = if file.try_exists()? {
        Some(std::fs::read_to_string(file)?)
    } else {
        None
    };
    Ok(Outcome {
        messages,
        call,
        file,
    })
}

async fn exercise(approve: bool, cuts: &[usize]) -> Result<(usize, Outcome)> {
    let fixture = fixture("durability")?;
    let db = &fixture.db;
    on_disk(db)?;
    let plan = Arc::new(Schedule {
        cuts: cuts.to_vec(),
        ..Default::default()
    });
    let driver = Driver {
        db,
        plan: plan.clone(),
    };
    let mut crashes = 0;
    let mut first = true;
    let mut prefix = Vec::new();
    for _ in 0..(cuts.len() + 5) {
        let phase_now = phase(db, TURN)?;
        if phase_now == "complete" {
            break;
        }
        let action = async {
            if first {
                driver.dispatch().await
            } else {
                ensure!(phase_now == "awaiting_approval", "stuck in {phase_now}");
                if count(
                    db,
                    "SELECT count(*) FROM turn_step_calls WHERE run=? AND state='awaiting_approval'",
                )? == 1
                {
                    driver.decide(approve).await
                } else {
                    driver.resume().await
                }
            }
        };
        let crashed = tokio::select! {
            result = action => { result?; false },
            () = plan.crash.notified() => true,
        };
        first = false;
        if crashed {
            crashes += 1;
            let wakes = reopen(db)?;
            let waiting = count(
                db,
                "SELECT count(*) FROM turn_step_calls WHERE run=? AND state='awaiting_approval'",
            )?;
            let ready = phase(db, TURN)? != "complete" && waiting == 0;
            ensure!(
                wakes.len() == usize::from(ready) && wakes.iter().all(|id| id == TURN),
                "bad wakes {wakes:?}"
            );
        }
        let current = facts(db)?;
        ensure!(current.starts_with(&prefix), "committed prefix lost");
        prefix = current;
    }
    ensure!(crashes == cuts.len(), "missed cut {crashes}");
    ensure!(
        phase(db, TURN)? == "complete" && prefix.len() == 3,
        "unfinished turn"
    );
    ensure!(
        reopen(db)?.is_empty() && phase(db, TURN)? == "complete",
        "terminal turn revived"
    );
    ensure!(
        count(db, "SELECT count(*) FROM effects WHERE run=?")? == 1,
        "effect multiplicity"
    );
    let file = std::path::Path::new("notes/new.txt");
    if approve {
        ensure!(std::fs::read_to_string(file)? == "hello");
    } else {
        ensure!(
            !file.try_exists()? && prefix[1].contains("denied"),
            "denial lost"
        );
    }
    let requests = plan
        .requests
        .lock()
        .map_err(|_| anyhow::anyhow!("trace poisoned"))?;
    ensure!(requests.first().map(|r| r.0) == Some(0) && requests.last().map(|r| r.0) == Some(1));
    ensure!(
        requests.len() == 2 + plan.lost.load(Ordering::SeqCst),
        "replayed a completed request"
    );
    Ok((plan.position.load(Ordering::SeqCst), outcome(db, file)?))
}

async fn scenario(approve: bool, cuts: &[usize]) -> Result<(usize, Outcome)> {
    tokio::time::timeout(std::time::Duration::from_secs(20), exercise(approve, cuts))
        .await
        .context("scenario exceeded 20 seconds")?
        .with_context(|| format!("approve={approve} cuts={cuts:?}"))
}

#[tokio::test]
async fn durable_prefix_survives_every_boundary() -> Result<()> {
    for approve in [false, true] {
        let (width, reference) = scenario(approve, &[]).await?;
        ensure!(width >= 5, "empty schedule");
        let mut repeated = 0;
        for cut in 0..width {
            let (after, observed) = scenario(approve, &[cut]).await?;
            ensure!(
                observed == reference,
                "single cut {cut} changed outcome: {observed:?}"
            );
            // Derive the second cut from the measured recovery path. A terminal
            // commit has no more work, and must not be forced to resume.
            if after > cut + 1 {
                let seed = (cut as u64 + 1).wrapping_mul(0x9e3779b97f4a7c15);
                let second = cut + 1 + ((seed >> 32) as usize % (after - cut - 1));
                let (_, twice) = scenario(approve, &[cut, second]).await?;
                ensure!(
                    twice == reference,
                    "cuts {cut},{second} changed outcome: {twice:?}"
                );
                repeated += 1;
            }
        }
        ensure!(repeated > 0);
        println!("durability approve={approve} single cuts={width} double cuts={repeated}");
    }
    Ok(())
}

fn on_disk(db: &Mutex<Connection>) -> Result<()> {
    locked(db, |db| {
        crate::turn_settlement::step_turn_started(db, RUN, TURN)?;
        db.execute_batch("VACUUM INTO 'journal.sqlite'")?;
        *db = crate::journal::open(std::path::Path::new("."))?;
        Ok(())
    })
}

#[path = "publication.rs"]
mod publication;

/// A failed rebuild must roll back the claim, the new start and all role
/// documents. On retry the first driver sees the same context as later ones.
#[tokio::test]
async fn first_resume_pins_context_before_rebuild() -> Result<()> {
    fn refuse(db: &Connection, run: &str, turn: &str) -> Result<OwnedStepTurn> {
        ensure!(
            !crate::turn_settlement::needs_step_start(db, run, turn)?,
            "missing start"
        );
        let docs: i64 = db.query_row(
            "SELECT count(*) FROM turn_context_docs WHERE run=? AND turn=?",
            [run, turn],
            |row| row.get(0),
        )?;
        ensure!(docs > 0, "missing initial documents");
        anyhow::bail!("injected_rebuild_failure")
    }
    let f = fixture("rollback-start")?;
    let db = &f.db;
    ensure!(restart(db)? == [TURN]);
    let sent = Sent::default();
    let mut resume = restarted(&sent, vec![""]);
    resume.rebuild = refuse;
    let Err(error) = resume_step_turn(db, &resume, RUN, TURN, &|| false).await else {
        anyhow::bail!("broken rebuild was admitted");
    };
    ensure!(error.to_string() == "injected_rebuild_failure", "{error:#}");
    ensure!(phase(db, TURN)? == "awaiting_approval" && sends(&sent)?.is_empty());
    ensure!(count(db, "SELECT count(*) FROM turn_context_docs WHERE run=?")? == 0);
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='turn.started'"
        )? == 0
    );
    ensure!(restart(db)? == [TURN]);
    let recovered = restarted(&sent, vec![""]);
    let observed = Arc::new(Mutex::new(String::new()));
    let copy = observed.clone();
    let resume = StepResume {
        transport: Box::new(move |owned, sink| {
            *copy
                .lock()
                .map_err(|_| anyhow::anyhow!("observer poisoned"))? =
                owned.view().instructions.to_owned();
            (recovered.transport)(owned, sink)
        }),
        ..recovered
    };
    let result = resume_step_turn(db, &resume, RUN, TURN, &|| false).await?;
    ensure!(matches!(result, StepResumed::Settled(_)));
    ensure!(
        *observed
            .lock()
            .map_err(|_| anyhow::anyhow!("observer poisoned"))?
            == dispatched(db, TURN)?.view().instructions
    );
    ensure!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='turn.started'"
        )? == 1
    );
    Ok(())
}
