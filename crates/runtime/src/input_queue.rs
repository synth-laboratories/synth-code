//! Writer-owned input journal and queue projection.

use crate::turn_actor::JobPhase;
use anyhow::{Context, Result, ensure};
use engine_core::input_queue::SteeringPhase;
use engine_core::input_queue::{
    BLOB_BYTES_MAX, Delivery, Entry, Part, QueueError, Steering, Submission,
};
use engine_core::lifecycle::{EntityId, Input, NonDelivery};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use crate::journal::{append_explicit, identifier};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

const STEER_OPERATION_PREFIX: &str = "input:";
const BLOB_UPLOAD_BYTES_MAX: usize = engine_core::limits::BLOB_UPLOAD_BYTES_MAX;
const BLOB_STORE_BYTES_MAX: usize = engine_core::limits::BLOB_STORE_BYTES_MAX;
const BLOB_UPLOADS_MAX: usize = 1_024;
const PENDING_GLOBAL_MAX: usize = engine_core::limits::PENDING_GLOBAL_MAX;

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS input_blob_uploads(
    run TEXT NOT NULL REFERENCES runs,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL CHECK(bytes > 0),
    PRIMARY KEY(run,sha256),
    FOREIGN KEY(run,sha256) REFERENCES run_blobs(run,sha256)
);
CREATE TABLE IF NOT EXISTS input_queue(
    run TEXT NOT NULL REFERENCES runs,
    id TEXT NOT NULL,
    message_seq INTEGER NOT NULL,
    status_seq INTEGER NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK(schema_version=1),
    entry TEXT NOT NULL,
    status TEXT GENERATED ALWAYS AS (json_extract(entry,'$.outcome.status')) VIRTUAL,
    target TEXT GENERATED ALWAYS AS (json_extract(entry,'$.submission.target')) VIRTUAL,
    steer_turn TEXT GENERATED ALWAYS AS (json_extract(entry,'$.steering.turn')) VIRTUAL,
    steer_phase TEXT GENERATED ALWAYS AS (json_extract(entry,'$.steering.phase')) VIRTUAL,
    PRIMARY KEY(run,id),
    FOREIGN KEY(run,message_seq) REFERENCES events(run,seq),
    FOREIGN KEY(run,status_seq) REFERENCES events(run,seq)
);
CREATE INDEX IF NOT EXISTS input_queue_evidence ON input_queue(run,message_seq);
CREATE INDEX IF NOT EXISTS input_queue_steers ON input_queue(run,steer_turn,steer_phase,message_seq)
    WHERE steer_turn IS NOT NULL;
";

pub(crate) fn initialize(tx: &Transaction<'_>) -> Result<()> {
    tx.execute_batch(SCHEMA)?;
    // SQLite disallows bound parameters in partial index definitions.
    let queued = Input::Queued.phase();
    tx.execute_batch(&format!(
        "CREATE INDEX IF NOT EXISTS input_queue_ready ON input_queue(run,target,message_seq)
             WHERE status='{queued}' AND steer_turn IS NULL;
         CREATE INDEX IF NOT EXISTS input_queue_pending ON input_queue(run)
             WHERE status='{queued}';",
    ))?;
    Ok(())
}

struct Stored {
    entry: Entry,
    message_seq: i64,
    status_seq: i64,
}

#[derive(Serialize)]
pub(crate) struct InputReceipt {
    id: EntityId,
    pub(crate) target: EntityId,
    pub(crate) message_seq: i64,
    seq: i64,
    #[serde(flatten)]
    pub(crate) outcome: Input,
    #[serde(skip_serializing_if = "Option::is_none")]
    steering: Option<Steering>,
}

pub fn submit(db: &mut Connection, run: &str, request: Submission) -> Result<InputReceipt> {
    submit_checked(db, run, request, None)
}

pub(crate) fn submit_checked(
    db: &mut Connection,
    run: &str,
    request: Submission,
    observed: Option<&crate::core_eligibility::CheckedDenial>,
) -> Result<InputReceipt> {
    let tx = db.transaction()?;
    crate::side_angel::manager::guard_owner_input(&tx, run)?;
    let input_id = request.id.0.clone();
    let existing = lookup(&tx, run, &input_id)?;
    if let Some(prior) = existing {
        Entry::submit(request, Some(&prior.entry), 0, None)
            .map_err(|error| refusal(run, &input_id, error))?;
        return Ok(prior.receipt());
    }
    request
        .validate()
        .map_err(|error| refusal(run, &input_id, error))?;
    ensure!(
        !request.id.0.starts_with("wake-") && !request.id.0.starts_with("machine-"),
        "reserved_turn_identity"
    );
    ensure!(
        !tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM endings WHERE run=?)",
            [run],
            |r| r.get::<_, bool>(0)
        )?,
        "run_ended"
    );

    let id = &request.id.0;
    let target = &request.target.0;
    let explicit_cause = request.cause_seq;
    let (cause, cause_ref) = match explicit_cause {
        Some(seq) => {
            let exists: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND seq=? AND seq>0)",
                params![run, seq],
                |row| row.get(0),
            )?;
            ensure!(
                exists,
                Refusal {
                    code: RefusalCode::InvalidRequest,
                    stage: Stage::Admission,
                    retryable: false,
                    retry_after_ms: None,
                    failed_check: "input_cause_exists",
                    expected: CheckValue::Text("positive sequence committed in this run".into()),
                    actual: CheckValue::Signed(seq),
                    ids: FaultIds::turn(run, id),
                }
            );
            (seq, CauseRef::System("causal_submit_input"))
        }
        None => {
            let seq = tx.query_row("SELECT min(seq) FROM events WHERE run=?", [run], |row| {
                row.get(0)
            })?;
            (seq, CauseRef::System("submit_input"))
        }
    };
    ensure!(
        !tx.query_row(
            "SELECT EXISTS(
                SELECT 1 FROM turns WHERE run=?1 AND id=?2
                UNION ALL SELECT 1 FROM edit_inputs WHERE run=?1 AND id=?2
                UNION ALL SELECT 1 FROM facts WHERE run=?1 AND id=?2
            )",
            params![run, id],
            |r| r.get::<_, bool>(0)
        )?,
        "turn_identity_conflict"
    );
    let (_, profile) = crate::profiles::load_active(&tx, run)?;
    let (provider, _) = profile.assignment(&tx, run, target)?;
    ensure!(
        provider != "synth-swarms",
        "explicit_swarm_request_required"
    );
    if target == "core"
        && (crate::core_eligibility::applies_provider(provider)
            || crate::model_catalog::has_dynamic_catalog(&tx)?)
        && let Some(model) = crate::models::selected(&tx, run, target, provider)?
    {
        crate::core_eligibility::interested(provider, &model);
        if let Some(refusal) = crate::model_catalog::core_refusal(&tx, run, provider, &model)?
            .or_else(|| observed.and_then(|denial| denial.refusal(run, provider, &model)))
        {
            return Err(refusal.into());
        }
    }

    let pending_count = tx.query_row(
        "SELECT count(*) FROM input_queue WHERE run=? AND status=?",
        params![run, Input::Queued.phase()],
        |row| row.get(0),
    )?;
    let pending_global: usize = tx.query_row(
        "SELECT count(*) FROM input_queue WHERE status=?",
        params![Input::Queued.phase()],
        |row| row.get(0),
    )?;
    if pending_global >= PENDING_GLOBAL_MAX {
        return Err(Refusal::limit(
            RefusalCode::InputLimit,
            Stage::Admission,
            "pending_inputs_global_lt",
            PENDING_GLOBAL_MAX as u64,
            pending_global as u64,
            FaultIds::turn(run, &input_id),
        )
        .into());
    }
    let matching_turn = if let Some(expected) = request.expected_turn_id.as_ref() {
        tx.query_row(
            "SELECT j.id FROM jobs j
             JOIN turns t USING(run,id)
             JOIN events e ON e.run=j.run AND e.seq=j.seq
             WHERE j.run=? AND t.role=? AND j.id=? AND j.phase=?
               AND coalesce(json_extract(e.payload,'$.steerable'), 0) = 1",
            params![run, target, expected.0, JobPhase::Running.as_str()],
            |row| row.get::<_, String>(0),
        )
        .optional()?
        .map(EntityId)
    } else {
        None
    };
    let entry = Entry::submit(request, None, pending_count, matching_turn.as_ref())
        .map_err(|error| refusal(run, &input_id, error))?;
    let request = entry.submission();
    // Blob custody is checked before accepting the request, even if it must wait for a turn.
    resolve_parts(&tx, run, &request.parts)?;
    #[derive(Serialize)]
    struct Received<'a> {
        id: &'a EntityId,
        from: &'static str,
        target: &'a EntityId,
        parts: &'a [Part],
        expected_turn_id: Option<&'a EntityId>,
    }

    let received = append_explicit(
        &tx,
        run,
        "input.received",
        cause,
        serde_json::to_value(Received {
            id: &request.id,
            from: "owner",
            target: &request.target,
            parts: &request.parts,
            expected_turn_id: request.expected_turn_id.as_ref(),
        })?,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: cause_ref,
            subject: SubjectId::Input(&request.id.0),
            turn: None,
            kind_version: 1,
        },
    )?;
    let message_seq = received;
    let status_seq = append_status(&tx, run, received, "input.queued", &entry, None, None)?;
    tx.execute(
        "INSERT INTO input_queue(run,id,message_seq,status_seq,entry) VALUES(?,?,?,?,?)",
        params![
            run,
            request.id.0,
            message_seq,
            status_seq,
            serde_json::to_string(&entry)?
        ],
    )?;
    let result = Stored {
        entry,
        message_seq,
        status_seq,
    }
    .receipt();
    tx.commit()?;
    Ok(result)
}

/// Queues an engine-originated input (a fired wake) in the caller's transaction.
/// `message_seq` is the already-journaled fact the input carries, so the input and
/// its cause commit together. Delivery then follows the ordinary claim rules.
pub(crate) fn enqueue_engine(
    tx: &Transaction<'_>,
    run: &str,
    request: Submission,
    message_seq: i64,
) -> Result<()> {
    let input_id = request.id.0.clone();
    let pending_count = tx.query_row(
        "SELECT count(*) FROM input_queue WHERE run=? AND status=?",
        params![run, Input::Queued.phase()],
        |row| row.get(0),
    )?;
    let entry = Entry::submit(request, None, pending_count, None)
        .map_err(|error| refusal(run, &input_id, error))?;
    let status_seq = append_status(tx, run, message_seq, "input.queued", &entry, None, None)?;
    tx.execute(
        "INSERT INTO input_queue(run,id,message_seq,status_seq,entry) VALUES(?,?,?,?,?)",
        params![
            run,
            input_id,
            message_seq,
            status_seq,
            serde_json::to_string(&entry)?
        ],
    )?;
    Ok(())
}

/// Settles `role`'s still-queued inputs for wake `key` as superseded, before a newer monitor or
/// deadline fire of that key is queued (signal fires each name a distinct event and are never
/// superseded). The newer fire carries the current trigger, so an agent that is behind reads
/// one wake per key instead of a backlog. The run's pending limit counts every target,
/// so a chatty monitor on a slow side agent must not fill it: in dspy-live-1209d 128 queued
/// Advisor wakes refused every later enqueue and wedged the ticker, Core's wakes included.
pub(crate) fn supersede_queued_wakes(tx: &Transaction<'_>, run: &str, role: &str, key: &str) -> Result<()> {
    let ids = tx
        .prepare(
            "SELECT q.id FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
               AND json_extract(e.payload,'$.key')=?5",
        )?
        .query_map(
            params![run, role, Input::Queued.phase(), crate::wakes::WAKE_FIRED, key],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for id in ids {
        supersede_input(tx, run, &id)?;
    }
    Ok(())
}

/// Whether `id` is still queued (unclaimed and ready) in `run`.
pub(crate) fn is_queued(tx: &Transaction<'_>, run: &str, id: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue WHERE run=?1 AND id=?2 AND status=?3)",
        params![run, id, Input::Queued.phase()],
        |row| row.get(0),
    )?)
}

/// Settle a single queued input as superseded. Already admitted or settled rows are untouched.
pub(crate) fn supersede_input(tx: &Transaction<'_>, run: &str, id: &str) -> Result<bool> {
    let Some(input) = lookup(tx, run, id)? else {
        return Ok(false);
    };
    if !input.entry.ready() {
        return Ok(false);
    }
    let next = input.entry.evidence(Delivery::Superseded)?;
    persist(tx, run, input, next, "input.not_delivered")?;
    Ok(true)
}

/// Settle `role`'s still-queued wakes for monitor `key` bound to the same serialized `source`
/// object, leaving any in-flight wake emitted for a different producer source isolated.
pub(crate) fn supersede_queued_monitor_wakes(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    source_json: &str,
) -> Result<Vec<String>> {
    let target_source: serde_json::Value = serde_json::from_str(source_json)?;
    let rows = tx
        .prepare(
            "SELECT q.id, json_extract(e.payload,'$.trigger.monitor.monitor.source')
             FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
               AND json_extract(e.payload,'$.key')=?5",
        )?
        .query_map(
            params![run, role, Input::Queued.phase(), crate::wakes::WAKE_FIRED, key],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut superseded = Vec::new();
    for (id, raw_source) in rows {
        let same_source = match raw_source.as_deref().map(serde_json::from_str::<serde_json::Value>) {
            Some(Ok(source)) => source == target_source,
            Some(Err(_)) | None => true,
        };
        if same_source && supersede_input(tx, run, &id)? {
            superseded.push(id);
        }
    }
    Ok(superseded)
}

/// Settle any still-queued `in_doubt` Hillclimb monitor wakes for `(run, role, source_run)` when
/// a confirmed `failed` wake is queued for that exact same producer.
pub(crate) fn supersede_queued_in_doubt_monitor_wakes(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    source_run: &str,
) -> Result<Vec<String>> {
    let ids = tx
        .prepare(
            "SELECT q.id
             FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
               AND json_extract(e.payload,'$.trigger.monitor.monitor.source.type')='hillclimb'
               AND json_extract(e.payload,'$.trigger.monitor.monitor.source.run')=?5
               AND json_extract(e.payload,'$.trigger.monitor.snapshot.producer_disposition')=?6",
        )?
        .query_map(
            params![
                run,
                role,
                Input::Queued.phase(),
                crate::wakes::WAKE_FIRED,
                source_run,
                crate::monitors::model::OutcomeKind::InDoubt.as_str(),
            ],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut superseded = Vec::new();
    for id in ids {
        if supersede_input(tx, run, &id)? {
            superseded.push(id);
        }
    }
    Ok(superseded)
}

/// Settles an engine input whose advice or wake no longer applies. A missing
/// or already admitted input is left alone.
pub(crate) fn settle_engine(tx: &Transaction<'_>, run: &str, id: &str) -> Result<()> {
    let Some(input) = lookup(tx, run, id)? else {
        return Ok(());
    };
    if !input.entry.ready() {
        return Ok(());
    }
    let next = input.entry.evidence(Delivery::TargetUnavailable)?;
    persist(tx, run, input, next, "input.not_delivered")?;
    Ok(())
}

pub fn get(db: &Connection, run: &str, id: &str) -> Result<InputReceipt> {
    Ok(require(db, run, id)?.receipt())
}

/// Whether the queued input `id` was submitted by the owner (`input.received`), not
/// queued by the engine (a fired wake, a campaign notice, an advice turn).
pub(crate) fn owner_submitted(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
                       WHERE q.run=?1 AND q.id=?2 AND e.kind='input.received')",
        params![run, id],
        |row| row.get(0),
    )?)
}

/// The owner's text for the turn `turn`, when that turn was admitted from this queue
/// (an admitted input's turn takes the input's id); `None` for any other turn.
pub(crate) fn admitted_text(db: &Connection, run: &str, turn: &str) -> Result<Option<String>> {
    // An advice turn's input carries its wake, not owner text.
    if crate::advice::delivery::is_advice(db, run, turn)? {
        return Ok(None);
    }
    let Some(input) = lookup(db, run, turn)? else {
        return Ok(None);
    };
    resolve_parts(db, run, &input.entry.submission().parts).map(Some)
}

pub fn withdraw(db: &mut Connection, run: &str, id: &str) -> Result<InputReceipt> {
    let tx = db.transaction()?;
    let input = require(&tx, run, id)?;
    let next = input
        .entry
        .evidence(Delivery::Withdraw)
        .map_err(|error| refusal(run, id, error))?;
    let result = persist(&tx, run, input, next, "input.withdrawn")?.receipt();
    tx.commit()?;
    Ok(result)
}

/// Owner submission and its queue entry are committed together. The direct
/// route keeps custody even when the owner withdraws the input.
pub(crate) fn is_direct_request(db: &Connection, run: &str, role: &str, seq: i64) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue WHERE run=? AND target=? AND message_seq=?)",
        params![run, role, seq],
        |row| row.get(0),
    )?)
}

fn duplicates_direct_request(tx: &Transaction<'_>, run: &str, input: &Stored) -> Result<bool> {
    let cause = tx.query_row(
        "SELECT cause FROM events WHERE run=? AND seq=? AND kind='wake.fired'
         AND json_extract(payload, '$.trigger.signal.kind')='input.received'",
        params![run, input.message_seq],
        |row| row.get(0),
    ).optional()?;
    let Some(cause) = cause else { return Ok(false) };
    is_direct_request(tx, run, &input.entry.submission().target.0, cause)
}

/// Reserves the first eligible input in each target's FIFO. The same transaction
/// records the turn and marks the input admitted before a worker can see its payload.
pub(crate) fn claim(db: &mut Connection) -> Result<Option<crate::advice::jobs::Claim>> {
    use crate::advice::delivery::Gate;
    let tx = db.transaction()?;
    let limits = crate::temper_config::load(&tx)?.limits();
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
         ORDER BY CASE WHEN q.target='core' THEN 0 ELSE 1 END, q.rowid LIMIT ?2",
            active = crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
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
    let mut blocked = None;
    for (run, id) in candidates {
        let input = require(&tx, &run, &id)?;
        // Older journals can already hold the duplicate wake. Settle it before
        // provider admission, including while the provider remains paused.
        if duplicates_direct_request(&tx, &run, &input)? {
            let next = input.entry.evidence(Delivery::Superseded)?;
            persist(&tx, &run, input, next, "input.not_delivered")?;
            continue;
        }
        let message_seq = input.message_seq;
        match crate::advice::delivery::gate(&tx, &run, &id)? {
            Gate::Ordinary => (),
            Gate::Hold => continue,
            Gate::Settle => {
                let next = input.entry.evidence(Delivery::TargetUnavailable)?;
                persist(&tx, &run, input, next, "input.not_delivered")?;
                continue;
            }
            Gate::Deliver { wake, superseded } => {
                // Today's advice outcomes: profile_superseded blocks before reserve.
                let reserved = if superseded {
                    Err(anyhow::anyhow!("profile_superseded"))
                } else {
                    tx.execute_batch("SAVEPOINT advice_reservation")?;
                    let reservation = crate::roles::reserve(
                        &tx, &run, &id, &input.entry.submission().target.0, wake, None,
                    );
                    if !matches!(&reservation, Ok(crate::roles::TurnReservation::Dispatch(_))) {
                        tx.execute_batch("ROLLBACK TO advice_reservation")?;
                    }
                    tx.execute_batch("RELEASE advice_reservation")?;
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
                        continue;
                    }
                    Ok(crate::roles::TurnReservation::Dispatch(work)) => {
                        let turn = EntityId(id.clone());
                        let next = input.entry.evidence(Delivery::Admit { turn: &turn })?;
                        persist(&tx, &run, input, next, "input.admitted")?;
                        tx.commit()?;
                        return Ok(Some(crate::advice::jobs::Claim::Dispatch { run, id, work }));
                    }
                    Ok(_) => "reservation_exists".to_owned(),
                    Err(error) => error.to_string(),
                };
                blocked = Some((run, id, wake, reason));
                break;
            }
        }
        let request = input.entry.submission();
        let role = request.target.0.as_str();
        let (_, profile) = crate::profiles::load_active(&tx, &run)?;
        let provider = match profile.assignment(&tx, &run, role) {
            Ok((provider, _)) => provider,
            Err(error) if error.to_string() == "open_delegated_node_required" => {
                if let Some(storage) = error.downcast_ref::<rusqlite::Error>()
                    && !matches!(storage, rusqlite::Error::QueryReturnedNoRows)
                {
                    return Err(error);
                }
                let next = input.entry.evidence(Delivery::TargetUnavailable)?;
                persist(&tx, &run, input, next, "input.not_delivered")?;
                continue;
            }
            Err(error) => return Err(error),
        };
        if tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM provider_pauses WHERE run=? AND provider=?)",
            params![run, provider],
            |row| row.get::<_, bool>(0),
        )? {
            continue;
        }

        let id = request.id.clone();
        let text = resolve_parts(&tx, &run, &request.parts)?;
        // The route can change while queued, including at compaction. A denial
        // must unwind any reservation writes and let unrelated inputs proceed.
        let guarded = role == "core" && crate::model_catalog::has_dynamic_catalog(&tx)?;
        if guarded {
            tx.execute_batch("SAVEPOINT core_route")?;
        }
        let reservation = crate::roles::reserve(&tx, &run, &id.0, role, message_seq, Some(&text));
        if guarded {
            if let Some(refusal) = reservation.as_ref().err()
                .and_then(|error| error.downcast_ref::<Refusal>())
                .filter(|refusal| is_model_dispatch_refusal(refusal))
            {
                tx.execute_batch("ROLLBACK TO core_route; RELEASE core_route")?;
                let next = input.entry.evidence(Delivery::TargetUnavailable)?;
                persist_status(&tx, &run, input, next, "input.not_delivered", Some(refusal))?;
                continue;
            }
            tx.execute_batch("RELEASE core_route")?;
        }
        let reserved = match reservation {
            Err(error) if crate::journal_contention(&error) => return Err(error),
            Err(error)
                if error
                    .downcast_ref::<crate::fault::Refusal>()
                    .is_some_and(|refusal| refusal.code == crate::fault::RefusalCode::WorkerCapacity) =>
            {
                continue;
            }
            other => other?,
        };
        let crate::roles::TurnReservation::Dispatch(work) = reserved else {
            anyhow::bail!("input_reservation_missing_dispatch");
        };
        let next = input.entry.evidence(Delivery::Admit { turn: &id })?;
        persist(&tx, &run, input, next, "input.admitted")?;
        crate::monitors::store::mark_occurrence_admitted(&tx, &run, &id.0)?;
        tx.commit()?;
        return Ok(Some(crate::advice::jobs::Claim::Dispatch {
            run,
            id: id.0,
            work,
        }));
    }
    if let Some((run, id, wake, reason)) = blocked {
        // The reservation savepoint already rolled back. Keep previous candidates'
        // dispositions before blocking this input for `advice::resume`.
        tx.commit()?;
        crate::advice::delivery::block(db, &run, &id, wake, &reason)?;
        return Ok(Some(crate::advice::jobs::Claim::Retry {
            retry_admission: true,
        }));
    }
    tx.commit()?;
    Ok(None)
}

pub fn claim_steer(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
) -> Result<Option<crate::turn_actor::Steering>> {
    let Some(input) = tx.query_row(
        "SELECT entry,message_seq,status_seq FROM input_queue q
         WHERE q.run=?1 AND q.steer_turn=?2 AND q.steer_phase=?3
         AND NOT EXISTS(SELECT 1 FROM input_queue active WHERE active.run=?1 AND active.steer_turn=?2 AND active.steer_phase=?4)
         ORDER BY q.message_seq LIMIT 1",
        params![run,turn, SteeringPhase::Pending.as_str(), SteeringPhase::Claimed.as_str()], stored_row,
    ).optional()?.map(decode_row).transpose()? else {
        return Ok(None);
    };
    let request = input.entry.submission();
    let operation = format!("{STEER_OPERATION_PREFIX}{}", request.id.0);
    let message = resolve_parts(tx, run, &request.parts)?;
    let next = input.entry.evidence(Delivery::ClaimSteer {
        turn: &EntityId(turn.into()),
    })?;
    persist(tx, run, input, next, "input.steer_claimed")?;
    Ok(Some(crate::turn_actor::Steering { operation, message }))
}

pub fn acknowledge_steer(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    operation: &str,
    accepted: bool,
) -> Result<bool> {
    let Some(id) = operation.strip_prefix(STEER_OPERATION_PREFIX) else {
        return Ok(false);
    };
    let input = require(tx, run, id)?;
    let turn = EntityId(turn.into());
    let next = input.entry.evidence(Delivery::SteerAcknowledged {
        turn: &turn,
        accepted,
    })?;
    persist(
        tx,
        run,
        input,
        next,
        if accepted {
            "input.steered"
        } else {
            "input.queued"
        },
    )?;
    Ok(true)
}

/// How a turn holding pending steers ended. Settlement re-queues an unclaimed
/// steer as the next message; an owner stop withdraws it so cancel never starts
/// a fresh turn.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TurnEnd {
    Settled,
    Cancelled,
}

pub fn turn_finished(tx: &Transaction<'_>, run: &str, turn: &str, end: TurnEnd) -> Result<()> {
    let outstanding = tx.prepare(
        "SELECT entry,message_seq,status_seq FROM input_queue WHERE run=? AND steer_turn=? ORDER BY message_seq",
    )?.query_map(params![run,turn], stored_row)?.collect::<rusqlite::Result<Vec<_>>>()?;
    let turn = EntityId(turn.into());
    for row in outstanding {
        let input = decode_row(row)?;
        let next = input.entry.evidence(match end {
            TurnEnd::Settled => Delivery::TurnFinished { turn: &turn },
            TurnEnd::Cancelled => Delivery::TurnCancelled { turn: &turn },
        })?;
        let event = match next.outcome() {
            _ if next.ready() => "input.queued",
            Input::Withdrawn => "input.withdrawn",
            _ => "input.quarantined",
        };
        persist(tx, run, input, next, event)?;
    }
    Ok(())
}

pub fn run_finished(tx: &Transaction<'_>, run: &str) -> Result<()> {
    let outstanding = tx.prepare(
        "SELECT entry,message_seq,status_seq FROM input_queue WHERE run=? AND status=? ORDER BY message_seq",
    )?.query_map(params![run, Input::Queued.phase()], stored_row)?.collect::<rusqlite::Result<Vec<_>>>()?;
    for row in outstanding {
        let input = decode_row(row)?;
        let next = input.entry.evidence(Delivery::RunFinished)?;
        let event = match next.outcome() {
            Input::NotDelivered {
                reason: NonDelivery::RunEnded,
            } => "input.not_delivered",
            Input::Quarantined { .. } => "input.quarantined",
            _ => anyhow::bail!("input_run_finish_requires_terminal_outcome"),
        };
        persist(tx, run, input, next, event)?;
    }
    Ok(())
}

pub fn put_blob(db: &mut Connection, run: &str, text: &str) -> Result<Part> {
    let bytes = text.len();
    let ids = || FaultIds {
        run: Some(run.to_owned()),
        turn: None,
    };
    if !(1..=BLOB_UPLOAD_BYTES_MAX).contains(&bytes) {
        return Err(Refusal::limit(
            RefusalCode::InputLimit,
            Stage::Request,
            "input_blob_upload_bytes",
            BLOB_UPLOAD_BYTES_MAX as u64,
            bytes as u64,
            ids(),
        )
        .into());
    }
    let tx = db.transaction()?;
    let sha256 = format!("{:x}", Sha256::digest(text.as_bytes()));
    if !tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_blob_uploads WHERE run=? AND sha256=?)",
        params![run, sha256],
        |row| row.get::<_, bool>(0),
    )? {
        let (count, used): (usize, usize) = tx.query_row(
            "SELECT count(*),coalesce(sum(bytes),0) FROM input_blob_uploads WHERE run=?",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        if count >= BLOB_UPLOADS_MAX {
            return Err(Refusal::limit(
                RefusalCode::InputLimit,
                Stage::Admission,
                "input_blob_upload_count_lt",
                BLOB_UPLOADS_MAX as u64,
                count as u64,
                ids(),
            )
            .into());
        }
        if used + bytes > BLOB_STORE_BYTES_MAX {
            return Err(Refusal::limit(
                RefusalCode::InputLimit,
                Stage::Admission,
                "input_blob_store_bytes_lte",
                BLOB_STORE_BYTES_MAX as u64,
                (used + bytes) as u64,
                ids(),
            )
            .into());
        }
        let blob = crate::blobs::put(&tx, run, text.as_bytes())?;
        tx.execute(
            "INSERT INTO input_blob_uploads VALUES(?,?,?)",
            params![run, blob.sha256, blob.bytes],
        )?;
    }
    tx.commit()?;
    Ok(Part::Blob {
        sha256,
        bytes: u64::try_from(bytes)?,
    })
}

/// Legacy turn commands cannot consume the queue's identity or journal evidence.
pub fn owns_turn(tx: &Transaction<'_>, run: &str, id: &str, cause: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue WHERE run=? AND (id=? OR message_seq=?))",
        params![run, id, cause],
        |row| row.get(0),
    )?)
}

pub fn owns_id(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue WHERE run=? AND id=?)",
        params![run, id],
        |row| row.get(0),
    )?)
}

fn lookup(db: &Connection, run: &str, id: &str) -> Result<Option<Stored>> {
    db.query_row(
        "SELECT entry,message_seq,status_seq FROM input_queue WHERE run=? AND id=?",
        params![run, id],
        stored_row,
    )
    .optional()?
    .map(decode_row)
    .transpose()
}

fn require(db: &Connection, run: &str, id: &str) -> Result<Stored> {
    ensure!(identifier(id), "invalid_input_id");
    lookup(db, run, id)?.context("unknown_input")
}

fn stored_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<(String, i64, i64)> {
    Ok((row.get(0)?, row.get(1)?, row.get(2)?))
}

fn decode_row((raw, message_seq, status_seq): (String, i64, i64)) -> Result<Stored> {
    Stored::decode(raw, message_seq, status_seq)
}

impl Stored {
    fn decode(raw: String, message_seq: i64, status_seq: i64) -> Result<Self> {
        Ok(Self {
            entry: serde_json::from_str(&raw).context("invalid_stored_input")?,
            message_seq,
            status_seq,
        })
    }

    fn receipt(&self) -> InputReceipt {
        InputReceipt {
            id: self.entry.submission().id.clone(),
            target: self.entry.submission().target.clone(),
            message_seq: self.message_seq,
            seq: self.status_seq,
            outcome: self.entry.outcome().clone(),
            steering: self.entry.steering().cloned(),
        }
    }
}

pub(crate) fn is_model_dispatch_refusal(refusal: &Refusal) -> bool {
    refusal.code == RefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::InvalidProviderModel)
        && matches!(refusal.failed_check, "model_dispatch_authorized" | "model_not_shut_down")
}

fn persist(
    tx: &Transaction<'_>,
    run: &str,
    previous: Stored,
    entry: Entry,
    event: &str,
) -> Result<Stored> {
    persist_status(tx, run, previous, entry, event, None)
}

fn persist_status(
    tx: &Transaction<'_>,
    run: &str,
    previous: Stored,
    entry: Entry,
    event: &str,
    refusal: Option<&Refusal>,
) -> Result<Stored> {
    if previous.entry == entry {
        return Ok(previous);
    }
    let status_seq = append_status(
        tx,
        run,
        previous.status_seq,
        event,
        &entry,
        Some(&previous.entry),
        refusal,
    )?;
    let updated = tx.execute(
        "UPDATE input_queue SET entry=?,status_seq=? WHERE run=? AND id=? AND status_seq=?",
        params![
            serde_json::to_string(&entry)?,
            status_seq,
            run,
            entry.submission().id.0,
            previous.status_seq
        ],
    )?;
    ensure!(updated == 1, "input_status_conflict");
    Ok(Stored {
        entry,
        message_seq: previous.message_seq,
        status_seq,
    })
}

fn append_status(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    event: &str,
    entry: &Entry,
    previous: Option<&Entry>,
    refusal: Option<&Refusal>,
) -> Result<i64> {
    #[derive(Serialize)]
    struct Status<'a> {
        id: &'a EntityId,
        target: &'a EntityId,
        #[serde(flatten)]
        outcome: &'a Input,
        steering: Option<&'a Steering>,
        #[serde(skip_serializing_if = "Option::is_none")]
        refusal: Option<&'a Refusal>,
    }

    let payload = Status {
        id: &entry.submission().id,
        target: &entry.submission().target,
        outcome: entry.outcome(),
        steering: entry.steering(),
        refusal,
    };
    let id = &entry.submission().id.0;
    let turn = input_turn(entry).or_else(|| previous.and_then(input_turn));
    let actor = match event {
        "input.withdrawn" => ActorRef::Owner,
        _ => ActorRef::Engine,
    };
    let source = if previous.is_some() {
        turn.map_or(CauseRef::Input(id), |bound| CauseRef::Turn(&bound.0))
    } else {
        CauseRef::Input(id)
    };
    append_explicit(
        tx,
        run,
        event,
        cause,
        serde_json::to_value(payload)?,
        FactMetadata {
            actor,
            cause: source,
            subject: SubjectId::Input(id),
            turn: turn.map(|bound| bound.0.as_str()),
            kind_version: 1,
        },
    )
}

fn input_turn(entry: &Entry) -> Option<&EntityId> {
    match (entry.outcome(), entry.steering()) {
        (Input::Admitted { turn } | Input::Steered { turn }, _)
        | (_, Some(Steering::Pending { turn } | Steering::Claimed { turn })) => Some(turn),
        _ => None,
    }
}

fn resolve_parts(db: &Connection, run: &str, parts: &[Part]) -> Result<String> {
    let mut content = String::new();
    for (index, part) in parts.iter().enumerate() {
        if index > 0 {
            content.push('\n');
        }
        match part {
            Part::Text { text } => content.push_str(text),
            Part::Blob { sha256, bytes } => {
                let blob = crate::blobs::text(db, run, sha256, *bytes, BLOB_BYTES_MAX)?;
                ensure!(
                    format!("{:x}", Sha256::digest(blob.as_bytes())) == *sha256,
                    "input_blob_integrity"
                );
                content.push_str(&blob);
            }
        }
    }
    Ok(content)
}

fn refusal(run: &str, id: &str, error: QueueError) -> Refusal {
    let ids = FaultIds::turn(run, id);
    let (check, expected, actual) = match &error {
        QueueError::PartsLimit { actual, maximum } => {
            ("parts_count", *maximum as u64, *actual as u64)
        }
        QueueError::InlineLimit { actual, maximum } => {
            ("inline_bytes_max", *maximum as u64, *actual as u64)
        }
        QueueError::BlobLimit { actual, maximum } => ("blob_bytes", *maximum, *actual),
        QueueError::QueueLimit { actual, maximum } => {
            ("pending_inputs_per_run_lt", *maximum as u64, *actual as u64)
        }
        QueueError::InvalidId { field, max_bytes } => {
            return Refusal {
                code: RefusalCode::InvalidRequest,
                stage: Stage::Admission,
                retryable: false,
                retry_after_ms: None,
                failed_check: field,
                expected: CheckValue::Text(format!("1 to {max_bytes} identifier bytes")),
                actual: CheckValue::Text("invalid identifier".into()),
                ids,
            };
        }
        _ => {
            let (code, check, expectation) = match &error {
                QueueError::IdentityConflict { .. } => (
                    RefusalCode::InputConflict,
                    "submission_identity",
                    "original submission",
                ),
                QueueError::DeliveryConflict { .. } | QueueError::Lifecycle(_) => (
                    RefusalCode::InputConflict,
                    "input_transition",
                    "withdrawable input",
                ),
                QueueError::EmptyPart { .. } => (
                    RefusalCode::InvalidRequest,
                    "input_text_nonempty",
                    "nonblank text",
                ),
                QueueError::BlobDigest { .. } => (
                    RefusalCode::InvalidRequest,
                    "blob_digest",
                    "lowercase SHA-256 digest",
                ),
                _ => unreachable!("numeric and identifier checks are handled above"),
            };
            return Refusal {
                code,
                stage: Stage::Admission,
                retryable: false,
                retry_after_ms: None,
                failed_check: check,
                expected: CheckValue::Text(expectation.into()),
                actual: CheckValue::Text(error.to_string()),
                ids,
            };
        }
    };
    Refusal::limit(
        RefusalCode::InputLimit,
        Stage::Admission,
        check,
        expected,
        actual,
        ids,
    )
}
