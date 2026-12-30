use crate::domain_refusal::DomainRefusalCode;
use crate::journal::{append_explicit, identifier};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, RUN_FINISHED, RunOutcome, SubjectId};
use crate::topology::NodePhase;
use crate::turn_actor::JobPhase;
use anyhow::{Result, ensure};
use engine_core::lifecycle::EffectPhase;
use engine_core::lifecycle::Job;
use engine_core::lifecycle::Wake as WakeLifecycle;
use engine_core::lifecycle::{CancelReason, Run, RunChange};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::json;

#[derive(Clone, Copy, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EndingPhase {
    Cancelled,
    Finished,
}

impl EndingPhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Cancelled => "cancelled",
            Self::Finished => "finished",
        }
    }
}

#[derive(Serialize)]
pub(crate) struct EndReceipt {
    phase: EndingPhase,
    seq: i64,
}

pub fn end(db: &mut Connection, run: &str, id: &str, cancel: bool) -> Result<EndReceipt> {
    ensure!(
        identifier(id),
        DomainRefusalCode::InvalidOperation.required(Some(run), "operation_identifier")
    );
    let tx = db.transaction()?;
    let phase = if cancel {
        EndingPhase::Cancelled
    } else {
        EndingPhase::Finished
    };
    if let Some((old, op, seq)) = tx
        .query_row(
            "SELECT phase,operation,seq FROM endings WHERE run=?",
            [run],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            },
        )
        .optional()?
    {
        ensure!(
            old == phase.as_str() && op == id,
            DomainRefusalCode::RunAlreadyEnded.required(Some(run), "ending_matches_previous")
        );
        return Ok(EndReceipt { phase, seq });
    }
    let cause: i64 = tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
            r.get::<_, Option<i64>>(0)
        })?
        .ok_or_else(|| DomainRefusalCode::UnknownRun.required(Some(run), "run_exists"))?;
    let active:u32=tx.query_row(&format!("SELECT (SELECT count(*) FROM jobs WHERE run=?1 AND phase IN({}))+(SELECT count(*) FROM module_jobs WHERE run=?1 AND state IN (?2,?3,?4))+(SELECT count(*) FROM advice WHERE run=?1 AND state IN (?2,?3,?4))+(SELECT count(*) FROM nodes WHERE run=?1 AND state=?5)+(SELECT count(*) FROM effects WHERE run=?1 AND phase IN(?6,?7,?8,?9,?10))+(SELECT count(*) FROM swarm_launches_v2 WHERE run=?1 AND notice_seq IS NULL)", crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL),params![run, Job::Ready.phase(), Job::Paused.phase(), WakeLifecycle::Blocked.phase(), NodePhase::Open.as_str(), EffectPhase::Proposed.as_str(), EffectPhase::Approved.as_str(), EffectPhase::Claimed.as_str(), EffectPhase::Dispatching.as_str(), EffectPhase::InDoubt.as_str()],|r|r.get(0))?;
    ensure!(
        cancel || active == 0,
        DomainRefusalCode::OutstandingWork.limit(
            Some(run),
            "outstanding_work_eq",
            0,
            active.into()
        )
    );
    crate::input_queue::run_finished(&tx, run)?;
    crate::wakes::clear_run(&tx, run)?;
    crate::monitors::store::clear_run_end(&tx, run)?;
    let outcome = if cancel {
        RunOutcome::Cancelled
    } else {
        RunOutcome::Completed
    };
    let seq = append_explicit(
        &tx,
        run,
        RUN_FINISHED,
        cause,
        json!({"operation":id,"outstanding":active,"outcome":outcome}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::Input(id),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    let mut parked = Vec::new();
    let mut swarms_to_cancel: Vec<(String, String)> = Vec::new();
    if cancel {
        swarms_to_cancel = tx
            .prepare("SELECT swarm_id, snapshot_path FROM swarm_launches_v2 WHERE run=?1 AND notice_seq IS NULL")?
            .query_map([run], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        tx.execute("DELETE FROM agent_monitor WHERE run=?", [run])?;
        crate::advice::jobs::cancel_pending(
            &tx,
            run,
            seq,
            crate::advice::jobs::Cancellation::RunEnded,
        )?;
        let turns = tx
            .prepare("SELECT id,seq,phase FROM jobs WHERE run=? AND phase IN (?,?) ORDER BY seq")?
            .query_map(
                params![run, JobPhase::Running.as_str(), JobPhase::AwaitingApproval.as_str()],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, i64>(1)?,
                        row.get::<_, String>(2)?,
                    ))
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        for (turn, reservation, turn_phase) in turns {
            // A parked turn has no actor to observe the stop: settle it after commit.
            if turn_phase == JobPhase::AwaitingApproval.as_str() {
                parked.push(turn.clone());
            }
            crate::turn_lifecycle::stop(
                &tx,
                run,
                &turn,
                reservation,
                seq,
                CancelReason::RunCancel,
            )?;
        }
        let nodes = tx
            .prepare("SELECT id FROM nodes WHERE run=? AND state=? ORDER BY depth DESC,id")?
            .query_map(params![run, NodePhase::Open.as_str()], |r| {
                r.get::<_, String>(0)
            })?
            .collect::<Result<Vec<_>, _>>()?;
        for node in nodes {
            crate::topology::close_fact(
                &tx,
                run,
                &node,
                seq,
                None,
                crate::topology::AgentStatus::Shutdown,
                "run cancelled",
            )?;
        }
        let effects = tx
            .prepare("SELECT id FROM effects WHERE run=? AND phase IN (?,?,?)")?
            .query_map(
                params![
                    run,
                    EffectPhase::Proposed.as_str(),
                    EffectPhase::Approved.as_str(),
                    EffectPhase::Claimed.as_str()
                ],
                |r| r.get::<_, String>(0),
            )?
            .collect::<Result<Vec<_>, _>>()?;
        for effect in effects {
            crate::effect_delivery::deny_for_run_cancel(&tx, run, &effect, seq, id)?;
        }
    }
    tx.execute(
        "INSERT INTO endings VALUES(?,?,?,?)",
        params![run, id, phase.as_str(), seq],
    )?;
    crate::extra_folder::end_with_run(&tx, run, seq)?;
    tx.execute(
        "UPDATE run_state SET phase=? WHERE run=?",
        params![phase.as_str(), run],
    )?;
    tx.commit()?;
    // Its approvals were denied by cancellation in the committed transaction (file
    // untouched); the stopped turn now settles `cancelled`. A crash before this
    // leaves it `stopping`, which restart recovery settles the same way.
    for turn in parked {
        crate::turn_settlement::settle_stopped_parked(db, run, &turn)?;
    }
    for (swarm_id, snapshot_path) in swarms_to_cancel {
        if let Some(dir) = std::path::Path::new(&snapshot_path).parent() {
            let _ = crate::swarms::cancel_in_dir(dir, &swarm_id);
        }
    }
    Ok(EndReceipt { phase, seq })
}

pub(crate) fn scheduler_restart(tx: &Transaction<'_>, run: &str, cause: i64) -> Result<()> {
    let phase: String = tx.query_row("SELECT phase FROM run_state WHERE run=?", [run], |r| {
        r.get(0)
    })?;
    if phase == Run::Paused.phase() {
        return Ok(());
    }
    ensure!(
        phase == Run::Active.phase(),
        "scheduler_restart_requires_active_run"
    );
    let paused = Run::Active.advance(&RunChange::Pause)?;
    tx.execute(
        "UPDATE run_state SET phase=? WHERE run=?",
        params![paused.phase(), run],
    )?;
    append_explicit(
        tx,
        run,
        "run.paused",
        cause,
        json!({"reason":"daemon_restart"}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("daemon_restart"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}

pub(crate) fn scheduler_resume(tx: &Transaction<'_>, run: &str) -> Result<()> {
    let phase: String = tx.query_row("SELECT phase FROM run_state WHERE run=?", [run], |r| {
        r.get(0)
    })?;
    if phase != Run::Paused.phase() {
        return Ok(());
    }
    let active = Run::Paused.advance(&RunChange::Resume)?;
    let cause = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
        r.get(0)
    })?;
    tx.execute(
        "UPDATE run_state SET phase=? WHERE run=?",
        params![active.phase(), run],
    )?;
    append_explicit(
        tx,
        run,
        "run.resumed",
        cause,
        json!({"reason":"scheduler_resume"}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("scheduler_resume"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}
