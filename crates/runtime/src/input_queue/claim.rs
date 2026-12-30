//! Give the next queued input to a worker.
use anyhow::Result;
use engine_core::input_queue::Delivery;
use engine_core::lifecycle::{EntityId, Input};
use rusqlite::{Connection, Transaction, params};

use super::{
    PENDING_GLOBAL_MAX, duplicates_direct_request, is_model_dispatch_refusal, notice, pause, persist, persist_status,
    require, resolve_parts,
};
use crate::accounts::StartedBy;
use crate::advice::jobs::Claim;
use crate::fault::Refusal;
use crate::roles::ProviderDispatch;
use crate::set_aside::{self, Row, RowKind};

/// Reserves the first eligible input in each target's FIFO, in the order of the rowid (`give::put_first`
/// moves a message to the front). After a provider pause the owner's messages go before the engine's notices.
/// The same transaction records the turn and marks the input admitted before a worker can see its payload.
pub(crate) fn claim(db: &mut Connection) -> Result<Option<Claim>> {
    let tx = db.transaction()?;
    let limits = crate::capacity::effective_worker_limits(&tx, crate::temper_config::load(&tx)?.limits())?;
    let active_workers: u32 = tx.query_row(
        &format!("SELECT count(*) FROM jobs WHERE phase IN ({})", crate::turn_lifecycle::WORKER_JOB_PHASES_SQL),
        [],
        |row| row.get(0),
    )?;
    if active_workers >= limits.worker_slots {
        return Ok(None);
    }
    let non_core_ceiling = limits.worker_limit_for(crate::temper_config::SlotClass::Monitor);
    let candidates = tx
        .prepare(&format!(
            "SELECT q.run,q.id FROM input_queue q
         WHERE q.status=?3 AND q.steer_turn IS NULL
         AND (?1<?4 OR q.target='core')
         AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=q.run)
         AND NOT EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id)
                        WHERE j.run=q.run AND t.role=q.target AND j.phase IN ({active}))
         ORDER BY CASE WHEN q.target='core' THEN 0 ELSE 1 END, {after_owner}, q.rowid LIMIT ?2",
            active = crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL,
            after_owner = notice::after_owner_sql()
        ))?
        .query_map(
            params![
                active_workers,
                PENDING_GLOBAL_MAX,
                Input::Queued.phase(),
                non_core_ceiling,
            ],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut taken = Attempt::Next;
    let mut at = (String::new(), String::new());
    for (run, id) in candidates {
        // An input that cannot be read or admitted stays queued. The other sessions go on.
        let row = Row::new(RowKind::QueuedInput, &run, &id);
        match set_aside::guard(&tx, row, set_aside::now_ms(), || attempt(&tx, &run, &id))? {
            Some(Attempt::Next) | None => {}
            Some(found) => {
                (taken, at) = (found, (run, id));
                break;
            }
        }
    }
    // Every disposition before the one taken stands, whatever became of it.
    tx.commit()?;
    let (run, id) = at;
    match taken {
        Attempt::Next => Ok(None),
        Attempt::Dispatch { turn, work } => Ok(Some(Claim::Dispatch { run, id: turn.0, work })),
        // The reservation savepoint already rolled back; the input waits for `advice::resume`.
        Attempt::Blocked { wake, reason } => {
            crate::advice::delivery::block(db, &run, &id, wake, &reason)?;
            Ok(Some(Claim::Retry { retry_admission: true }))
        }
    }
}

/// What became of one queued input.
enum Attempt {
    /// It was settled, or it waits. The next one may go.
    Next,
    Dispatch { turn: EntityId, work: Box<ProviderDispatch> },
    Blocked { wake: i64, reason: String },
}

fn attempt(tx: &Transaction<'_>, run: &str, id: &str) -> Result<Attempt> {
    use crate::advice::delivery::Gate;
    let input = require(tx, run, id)?;
    // Older journals can already hold the duplicate wake. Settle it before
    // provider admission, including while the provider remains paused.
    if duplicates_direct_request(tx, run, &input)? {
        let next = input.entry.evidence(Delivery::Superseded)?;
        persist(tx, run, input, next, "input.not_delivered")?;
        return Ok(Attempt::Next);
    }
    let message_seq = input.message_seq;
    let target = &input.entry.submission().target.0;
    if crate::command_wake::already_consumed(tx, run, target, message_seq)?
        || notice::outdated(tx, run, id, target, message_seq)?
    {
        notice::drop_outdated(tx, run, id)?;
        return Ok(Attempt::Next);
    }
    match crate::advice::delivery::gate(tx, run, id)? {
        Gate::Ordinary => (),
        Gate::Hold => return Ok(Attempt::Next),
        Gate::Settle => {
            let next = input.entry.evidence(Delivery::TargetUnavailable)?;
            persist(tx, run, input, next, "input.not_delivered")?;
            return Ok(Attempt::Next);
        }
        Gate::Deliver { wake, superseded } => {
            // A wake whose account is signed out keeps its place, and the sign-in starts it.
            if !superseded && crate::accounts::waits(tx, run, target, StartedBy::Fact(message_seq))? {
                return Ok(Attempt::Next);
            }
            // Today's advice outcomes: profile_superseded blocks before reserve.
            let reserved = if superseded {
                Err(anyhow::anyhow!("profile_superseded"))
            } else {
                tx.execute("SAVEPOINT advice_reservation", [])?;
                let reservation = crate::roles::reserve(
                    tx, run, id, &input.entry.submission().target.0, wake, None,
                );
                if !matches!(&reservation, Ok(crate::roles::TurnReservation::Dispatch(_))) {
                    tx.execute("ROLLBACK TO advice_reservation", [])?;
                }
                tx.execute("RELEASE advice_reservation", [])?;
                reservation
            };
            let reason = match reserved {
                Err(error) if crate::journal_contention(&error) => return Err(error),
                Err(error)
                    if error
                        .downcast_ref::<crate::fault::Refusal>()
                        .is_some_and(|refusal| {
                            refusal.code == crate::fault::RefusalCode::WorkerCapacity
                        }) =>
                {
                    // Leave this worker input queued; a later Core or monitor input may still fit its reserved slot.
                    return Ok(Attempt::Next);
                }
                Ok(crate::roles::TurnReservation::Dispatch(work)) => {
                    let turn = EntityId(id.to_owned());
                    let next = input.entry.evidence(Delivery::Admit { turn: &turn })?;
                    persist(tx, run, input, next, "input.admitted")?;
                    return Ok(Attempt::Dispatch { turn, work });
                }
                Ok(_) => "reservation_exists".to_owned(),
                Err(error) => error.to_string(),
            };
            return Ok(Attempt::Blocked { wake, reason });
        }
    }
    let request = input.entry.submission();
    let role = request.target.0.as_str();
    let (_, profile) = crate::profiles::load_active(tx, run)?;
    let provider = match profile.assignment(tx, run, role) {
        Ok((provider, _)) => provider,
        Err(error) if error.to_string() == "open_delegated_node_required" => {
            if let Some(storage) = error.downcast_ref::<rusqlite::Error>()
                && !matches!(storage, rusqlite::Error::QueryReturnedNoRows)
            {
                return Err(error);
            }
            let next = input.entry.evidence(Delivery::TargetUnavailable)?;
            persist(tx, run, input, next, "input.not_delivered")?;
            return Ok(Attempt::Next);
        }
        Err(error) => return Err(error),
    };
    if crate::accounts::holds(tx, run, role, provider, StartedBy::Fact(message_seq))? {
        return Ok(Attempt::Next);
    }

    let id = request.id.clone();
    let turn = pause::next_turn(tx, run, &input)?;
    let text = resolve_parts(tx, run, &request.parts)?;
    // The route can change while queued, including at compaction. A denial
    // must unwind any reservation writes and let unrelated inputs proceed.
    let guarded = role == "core" && crate::model_catalog::table_exists(tx, "model_catalog_dynamic")?;
    if guarded {
        tx.execute("SAVEPOINT core_route", [])?;
    }
    let reservation = crate::roles::reserve(tx, run, &turn.0, role, message_seq, Some(&text));
    if guarded {
        if let Some(refusal) = reservation.as_ref().err()
            .and_then(|error| error.downcast_ref::<Refusal>())
            .filter(|refusal| is_model_dispatch_refusal(refusal))
        {
            tx.execute("ROLLBACK TO core_route", [])?;
            tx.execute("RELEASE core_route", [])?;
            let next = input.entry.evidence(Delivery::TargetUnavailable)?;
            persist_status(tx, run, input, next, "input.not_delivered", Some(refusal))?;
            return Ok(Attempt::Next);
        }
        tx.execute("RELEASE core_route", [])?;
    }
    let reserved = match reservation {
        Err(error) if crate::journal_contention(&error) => return Err(error),
        Err(error)
            if error
                .downcast_ref::<crate::fault::Refusal>()
                .is_some_and(|refusal| refusal.code == crate::fault::RefusalCode::WorkerCapacity) =>
        {
            return Ok(Attempt::Next);
        }
        other => other?,
    };
    let crate::roles::TurnReservation::Dispatch(work) = reserved else {
        anyhow::bail!("input_reservation_missing_dispatch");
    };
    let next = input.entry.evidence(Delivery::Admit { turn: &turn })?;
    persist(tx, run, input, next, "input.admitted")?;
    crate::monitors::store::mark_occurrence_admitted(tx, run, &id.0)?;
    Ok(Attempt::Dispatch { turn, work })
}

#[cfg(test)]
mod tests {
    use super::*;
    use engine_core::input_queue::{Part, Submission};
    use engine_core::lifecycle::Job as JobLifecycle;

    #[test]
    fn advice_deliver_propagates_accounts_waits_error() -> Result<()> {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "sc-input-queue-claim-waits-{}-{nonce}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "claim-waits-err";
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
        tx.execute("INSERT INTO run_state(run,phase) VALUES(?1,'active')", [run])?;
        tx.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,1,'run.started',0,'{}')",
            [run],
        )?;
        tx.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,2,'wake.fired',1,'{}')",
            [run],
        )?;
        tx.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,3,'provider.paused',2,?2)",
            params![
                run,
                serde_json::json!({
                    "provider": "inkling-2-mini",
                    "reason": crate::accounts::SIGN_IN_REQUIRED,
                })
                .to_string(),
            ],
        )?;
        tx.execute(
            "INSERT INTO provider_pauses(run,provider,seq) VALUES(?1,'inkling-2-mini',3)",
            [run],
        )?;
        // Matching revision (`superseded = false`), but corrupt profile JSON so
        // `accounts::waits` fails instead of returning `Ok(false)`.
        tx.execute(
            "INSERT INTO profiles(run,seq,rev,config) VALUES(?1,1,'rev1','{corrupt')",
            [run],
        )?;
        tx.execute(
            "INSERT INTO advice(run,grade,wake,revision,id,state) VALUES(?1,1,2,'rev1','wake-1',?2)",
            params![run, JobLifecycle::Ready.phase()],
        )?;
        crate::input_queue::enqueue_engine(
            &tx,
            run,
            Submission {
                id: EntityId("wake-1".to_owned()),
                target: EntityId("side".to_owned()),
                parts: vec![Part::Text { text: "{}".to_owned() }],
                expected_turn_id: None,
                cause_seq: Some(2),
            },
            2,
        )?;
        let result = attempt(&tx, run, "wake-1");
        assert!(
            result.is_err(),
            "accounts::waits error must propagate instead of being swallowed by unwrap_or(false)"
        );
        drop(tx);
        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
