//! Project durable turn state into the same typestate used by engine-core.
use crate::lifecycle::EndingPhase;
use crate::turn_actor::JobPhase;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{
    AdapterId, CancelReason, EntityId, Timestamp, Turn, TurnChange, TurnOutcome,
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Deserializer};
use serde_json::json;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::{
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

pub const CANCEL_GRACE: Duration = Duration::from_secs(2);

/// Job phases that hold their role and keep the run live, as a SQL list for
/// `phase IN (...)`: executing, stopping, or parked on owner approval (no worker
/// attached, but not finished).
pub(crate) const ACTIVE_JOB_PHASES_SQL: &str = "'running','awaiting_approval','stopping'";

/// Job phases a worker process occupies (capacity counts): a parked turn holds
/// its role but no worker.
pub(crate) const WORKER_JOB_PHASES_SQL: &str = "'running','stopping'";

/// Phases a stop applies to: a running turn, or a parked one (whose canceller
/// then settles it, since no actor holds it).
const STOPPABLE_JOB_PHASES_SQL: &str = "'running','awaiting_approval'";

pub fn start(run: &str, turn: &str, digest: &str) -> Result<Turn> {
    let adapter = adapter(run, turn);
    Ok(Turn::Reserved {
        context: EntityId(digest.to_owned()),
    }
    .advance(&TurnChange::Start { adapter })?)
}

pub(crate) fn state(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    reservation: i64,
    phase: JobPhase,
) -> Result<Turn> {
    let adapter = adapter(run, turn);
    match phase {
        JobPhase::Running => Ok(Turn::Running { adapter }),
        JobPhase::AwaitingApproval => {
            anyhow::bail!("turn_parked_awaiting_approval: run={run} turn={turn}");
        }
        JobPhase::Stopping => {
            let (deadline, reason) = stop_details(tx, run, turn, reservation)?;
            Ok(Turn::Stopping {
                adapter,
                deadline,
                reason,
            })
        }
        JobPhase::Complete => Ok(Turn::Finished {
            outcome: TurnOutcome::Completed,
        }),
        JobPhase::Unknown | JobPhase::Refused => Ok(Turn::Finished {
            outcome: TurnOutcome::Failed,
        }),
        JobPhase::Cancelled => {
            let (_, reason) = stop_details(tx, run, turn, reservation)?;
            Ok(Turn::Finished {
                outcome: TurnOutcome::Cancelled { reason },
            })
        }
    }
}

pub fn stop(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    reservation: i64,
    cause: i64,
    reason: CancelReason,
) -> Result<()> {
    let now = SystemTime::now().duration_since(UNIX_EPOCH)?;
    let deadline = Timestamp(u64::try_from((now + CANCEL_GRACE).as_millis())?);
    let next = Turn::Running {
        adapter: adapter(run, turn),
    }
    .advance(&TurnChange::Stop { deadline, reason })?;
    ensure!(
        tx.execute(
            &format!(
                "UPDATE jobs SET phase=? WHERE run=? AND id=? AND seq=? AND phase IN ({STOPPABLE_JOB_PHASES_SQL})"
            ),
            params![next.phase(), run, turn, reservation],
        )? == 1,
        "turn_stop_without_running_reservation"
    );
    append_explicit(
        tx,
        run,
        "turn.cancel_requested",
        cause,
        json!({"id":turn,"by":ActorRef::Owner,"deadline_ms":deadline,"reason":reason}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::Turn(turn),
            subject: SubjectId::Turn(turn),
            turn: Some(turn),
            kind_version: 1,
        },
    )?;
    Ok(())
}

#[cfg(test)]
mod active_phase_tests {
    use super::*;

    #[test]
    fn step_active_phase_sql_matches_typed_list() {
        let active = [JobPhase::Running, JobPhase::AwaitingApproval, JobPhase::Stopping];
        let typed: Vec<String> = active.iter().map(|phase| format!("'{}'", phase.as_str())).collect();
        assert_eq!(typed.join(","), ACTIVE_JOB_PHASES_SQL);
        let worker = format!("'{}','{}'", JobPhase::Running.as_str(), JobPhase::Stopping.as_str());
        assert_eq!(worker, WORKER_JOB_PHASES_SQL);
        let stoppable = format!("'{}','{}'", JobPhase::Running.as_str(), JobPhase::AwaitingApproval.as_str());
        assert_eq!(stoppable, STOPPABLE_JOB_PHASES_SQL);
    }
}

fn adapter(run: &str, turn: &str) -> AdapterId {
    AdapterId(format!("{run}/{turn}"))
}

#[derive(Deserialize)]
struct StopReceipt {
    #[serde(default, deserialize_with = "present_deadline")]
    deadline_ms: Option<Timestamp>,
    reason: Option<CancelReason>,
}

fn present_deadline<'de, D: Deserializer<'de>>(
    value: D,
) -> std::result::Result<Option<Timestamp>, D::Error> {
    Timestamp::deserialize(value).map(Some)
}

fn stop_details(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    reservation: i64,
) -> Result<(Timestamp, CancelReason)> {
    let details: Option<String> = tx
        .query_row(
            "SELECT e.payload FROM events e JOIN fact_metadata f USING(run,seq)
         WHERE e.run=? AND f.turn=? AND e.kind='turn.cancel_requested'
         ORDER BY e.seq DESC LIMIT 1",
            params![run, turn],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(details) = details {
        let details: StopReceipt = serde_json::from_str(&details)?;
        if let Some(deadline) = details.deadline_ms {
            let reason = details.reason.context("turn_stop_reason_required")?;
            return Ok((deadline, reason));
        }
    }
    // In-flight rows created before the stop receipt carried a deadline are
    // eligible for receipt settlement only. Their committed age is reconstructed
    // from the durable reservation when the prior grace cannot be replayed.
    let (at, run_cancelled): (u64, bool) = tx.query_row(
        "SELECT CAST(unixepoch(at)*1000 AS INTEGER),
         EXISTS(SELECT 1 FROM endings WHERE run=?1 AND phase=?3)
         FROM event_time WHERE run=?1 AND seq=?2",
        params![run, reservation, EndingPhase::Cancelled.as_str()],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    Ok((
        Timestamp(at + u64::try_from(CANCEL_GRACE.as_millis())?),
        if run_cancelled {
            CancelReason::RunCancel
        } else {
            CancelReason::User
        },
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use engine_core::lifecycle::{EntityKind, LifecycleError};

    #[test]
    fn stored_stop_deadline_does_not_treat_explicit_null_as_legacy_absence() -> Result<()> {
        let legacy: StopReceipt = serde_json::from_str(r#"{"id":"turn"}"#)?;
        assert!(legacy.deadline_ms.is_none());
        assert!(serde_json::from_str::<StopReceipt>(r#"{"deadline_ms":null}"#).is_err());
        let committed: StopReceipt =
            serde_json::from_str(r#"{"deadline_ms":9000,"reason":"user"}"#)?;
        assert_eq!(committed.deadline_ms, Some(Timestamp(9000)));
        assert_eq!(committed.reason, Some(CancelReason::User));
        Ok(())
    }

    #[test]
    fn native_admission_identity_uses_pure_turn_transitions() -> Result<()> {
        let running = start("run", "turn", "context")?;
        assert_eq!(running.phase(), "running");
        let finished = running.advance(&TurnChange::Finish {
            outcome: TurnOutcome::Completed,
        })?;
        assert!(matches!(
            finished.advance(&TurnChange::Finish { outcome: TurnOutcome::Completed }),
            Err(LifecycleError::Transition(error)) if error.entity == EntityKind::Turn && error.from == "finished"
        ));
        Ok(())
    }

    #[test]
    fn state_rejects_parked_awaiting_approval_job() -> Result<()> {
        let mut db = rusqlite::Connection::open_in_memory()?;
        let tx = db.transaction()?;
        let err = state(&tx, "run", "turn", 1, JobPhase::AwaitingApproval)
            .err()
            .context("AwaitingApproval must not coerce to Turn::Running")?;
        assert!(format!("{err:#}").contains("turn_parked_awaiting_approval"), "{err:#}");
        Ok(())
    }
}
