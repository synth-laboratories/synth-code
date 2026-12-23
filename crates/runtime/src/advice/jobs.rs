//! Scheduler job state and durable transitions share the writer transaction.
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use engine_core::lifecycle::{Job, JobChange, Wake};
use rusqlite::{Transaction, params};
use serde::Serialize;
use serde_json::json;

#[derive(Clone, Copy)]
pub(crate) enum Queue {
    Advice,
    Module,
}

impl Queue {
    pub(crate) const ALL: [Self; 2] = [Self::Advice, Self::Module];

    pub(crate) fn table(self) -> &'static str {
        match self {
            Self::Advice => "advice",
            Self::Module => "module_jobs",
        }
    }

    pub(crate) fn source_column(self) -> &'static str {
        match self {
            Self::Advice => "wake",
            Self::Module => "cause",
        }
    }

    /// Whose work the job is. A client must not take a subagent's job for a review.
    fn role(self, tx: &Transaction<'_>, run: &str, id: &str) -> Result<String> {
        match self {
            Self::Advice => super::delivery::queued_role(tx, run, id),
            Self::Module => Ok(tx.query_row(
                "SELECT role FROM module_jobs WHERE run=? AND id=?",
                params![run, id],
                |row| row.get(0),
            )?),
        }
    }

    pub(crate) fn update(
        self,
        tx: &Transaction<'_>,
        run: &str,
        id: &str,
        from: &str,
        to: &str,
    ) -> Result<()> {
        let changed = tx.execute(
            &format!(
                "UPDATE {} SET state=? WHERE run=? AND id=? AND state=?",
                self.table()
            ),
            params![to, run, id, from],
        )?;
        ensure!(
            changed == 1,
            "scheduler_job_state_changed: run={run} job={id} expected={from}"
        );
        Ok(())
    }
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum Claim {
    Dispatch {
        run: String,
        id: String,
        work: Box<crate::roles::ProviderDispatch>,
    },
    Deadline {
        ready_after_ms: u64,
    },
    Retry {
        retry_admission: bool,
    },
}

pub(crate) fn start(
    tx: &Transaction<'_>,
    queue: Queue,
    run: &str,
    id: &str,
    scheduled: i64,
    reserved: i64,
) -> Result<()> {
    let claimed = Job::Ready.advance(&JobChange::Claim)?;
    queue.update(tx, run, id, Job::Ready.phase(), claimed.phase())?;
    let claim = append_explicit(
        tx,
        run,
        "advice.claimed",
        reserved,
        json!({"job":id,"wake":scheduled,"state":claimed.phase()}),
        job_metadata(id, Some(id), CauseRef::Turn(id)),
    )?;
    super::facts::wake_fired_for_turn(tx, run, claim, id, scheduled)?;
    let running = claimed.advance(&JobChange::Start)?;
    queue.update(tx, run, id, claimed.phase(), running.phase())
}

pub(crate) enum Completion<'a, T> {
    Done,
    Failed {
        code: &'a str,
        detail: &'a str,
        fault: T,
    },
}

pub(crate) fn complete<T: Serialize>(
    tx: &Transaction<'_>,
    queue: Queue,
    run: &str,
    id: &str,
    parent: i64,
    completion: Completion<'_, T>,
) -> Result<i64> {
    let (change, reason, detail, fault) = match completion {
        Completion::Done => (JobChange::Complete, None, None, None),
        Completion::Failed {
            code,
            detail,
            fault,
        } => (JobChange::Fail, Some(code), Some(detail), Some(fault)),
    };
    let done = Job::Running.advance(&change)?;
    queue.update(tx, run, id, Job::Running.phase(), done.phase())?;
    let payload =
        json!({"job":id,"role":queue.role(tx, run, id)?,"state":done.phase(),"reason":reason,"detail":detail,"fault":fault});
    append_explicit(
        tx,
        run,
        "advice.completed",
        parent,
        payload,
        job_metadata(id, Some(id), CauseRef::Turn(id)),
    )
}

fn job_metadata<'a>(id: &'a str, turn: Option<&'a str>, cause: CauseRef<'a>) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Engine,
        cause,
        subject: SubjectId::Job(id),
        turn,
        kind_version: 1,
    }
}

pub(crate) fn pause(
    tx: &Transaction<'_>,
    queue: Queue,
    run: &str,
    id: &str,
    parent: i64,
    reason: &str,
    blocked_wake: bool,
) -> Result<i64> {
    let paused = Job::Ready.advance(&JobChange::Pause)?;
    let row_state = if blocked_wake {
        Wake::Blocked.phase()
    } else {
        paused.phase()
    };
    queue.update(tx, run, id, Job::Ready.phase(), row_state)?;
    append_explicit(
        tx,
        run,
        super::facts::ADVICE_PAUSED,
        parent,
        json!({"job":id,"state":paused.phase(),"reason":reason}),
        job_metadata(id, None, CauseRef::System("scheduler_pause")),
    )
}

pub(crate) fn resume(
    tx: &Transaction<'_>,
    queue: Queue,
    run: &str,
    id: &str,
    source: i64,
    state: &str,
) -> Result<()> {
    let ready = Job::Paused.advance(&JobChange::Resume)?;
    queue.update(tx, run, id, state, ready.phase())?;
    let latest: Option<i64> = tx.query_row(
        "SELECT max(e.seq) FROM events e JOIN fact_metadata m USING(run,seq)
         WHERE e.run=? AND e.kind='advice.paused' AND json_extract(m.subject,'$.id')=?",
        params![run, id],
        |row| row.get(0),
    )?;
    let parent = latest.unwrap_or(source);
    append_explicit(
        tx,
        run,
        "advice.resumed",
        parent,
        json!({"job":id,"state":ready.phase()}),
        FactMetadata {
            actor: ActorRef::Owner,
            ..job_metadata(id, None, CauseRef::System("scheduler_resume"))
        },
    )?;
    if state == "blocked" {
        let wake = super::facts::wake_rescheduled(tx, run, parent, id, source)?;
        crate::composition::resume_invocation(tx, run, wake, id)?;
        tx.execute(
            &format!(
                "UPDATE {} SET {}=? WHERE run=? AND id=?",
                queue.table(),
                queue.source_column()
            ),
            params![wake, run, id],
        )?;
    }
    Ok(())
}

#[derive(Clone, Copy, Eq, PartialEq)]
pub(crate) enum ModuleJobExit {
    Cancelled,
}

impl ModuleJobExit {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Cancelled => "cancelled",
        }
    }
}

#[derive(Clone, Copy)]
pub(crate) enum Cancellation {
    RunEnded,
    ProfileChanged,
    NewerGrade,
    /// A Ready delegation wake whose results an open turn's step already delivered (lane:wakefix).
    DeliveredAtStep,
    /// A Ready delegation wake whose results another turn of the parent already began with.
    DeliveredToTurn,
}

impl Cancellation {
    fn reason(self) -> &'static str {
        match self {
            Self::RunEnded => "run_cancelled",
            Self::ProfileChanged => "profile_superseded",
            Self::NewerGrade => "grade_superseded",
            Self::DeliveredAtStep => "delivered_at_step",
            Self::DeliveredToTurn => "delivered_to_turn",
        }
    }
}

pub(crate) fn cancel_pending(
    tx: &Transaction<'_>,
    run: &str,
    parent: i64,
    cancellation: Cancellation,
) -> Result<()> {
    let reason = cancellation.reason();
    for queue in Queue::ALL {
        let rows = tx
            .prepare(&format!(
                "SELECT id,state,{} FROM {} WHERE run=? AND state IN (?,?,?) ORDER BY rowid",
                queue.source_column(),
                queue.table(),
            ))?
            .query_map(
                params![
                    run,
                    Job::Ready.phase(),
                    Job::Paused.phase(),
                    Wake::Blocked.phase()
                ],
                |r| {
                    Ok((
                        r.get::<_, String>(0)?,
                        r.get::<_, String>(1)?,
                        r.get::<_, i64>(2)?,
                    ))
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        for (id, state, wake) in rows {
            let (completed, pending_wake) =
                cancel(tx, queue, run, &id, parent, &state, cancellation)?;
            super::facts::wake_disposition(
                tx,
                run,
                completed,
                &id,
                pending_wake,
                super::facts::WakeDisposition::Supersede,
                json!({"reason":reason,"scheduled":wake}),
            )?;
        }
    }
    Ok(())
}

pub(crate) fn cancel(
    tx: &Transaction<'_>,
    queue: Queue,
    run: &str,
    id: &str,
    parent: i64,
    state: &str,
    cancellation: Cancellation,
) -> Result<(i64, Wake)> {
    let (job, pending_wake) = match state {
        "ready" => (Job::Ready, super::facts::EVENT_GATED_WAKE),
        "paused" => (Job::Paused, super::facts::EVENT_GATED_WAKE),
        "blocked" => (Job::Paused, Wake::Blocked),
        _ => anyhow::bail!("scheduler_pending_state_unrecognized"),
    };
    let reason = cancellation.reason();
    let failed = job.advance(&JobChange::Cancel)?;
    if matches!(queue, Queue::Advice) {
        super::delivery::cancelled(tx, run, id)?;
    }
    queue.update(tx, run, id, state, failed.phase())?;
    let completed = append_explicit(
        tx,
        run,
        "advice.completed",
        parent,
        json!({"job":id,"role":queue.role(tx, run, id)?,"state":failed.phase(),"reason":reason}),
        FactMetadata {
            actor: match cancellation {
                Cancellation::NewerGrade | Cancellation::DeliveredAtStep | Cancellation::DeliveredToTurn => {
                    ActorRef::Engine
                }
                Cancellation::RunEnded | Cancellation::ProfileChanged => ActorRef::Owner,
            },
            ..job_metadata(id, None, CauseRef::System(reason))
        },
    )?;
    Ok((completed, pending_wake))
}
