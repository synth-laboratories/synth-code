//! Owner controls and exact request custody for stepped turns.
//!
//! Stepped turns have no live steering channel. For a legacy reservation, a steer claimed by the pulse is
//! refused with `active_turn_not_steerable` and the owner's message is kept as
//! input for the next turn of the same node. Queue steers go back to `queued`
//! through `input_queue::acknowledge_steer`; steering-table steers are marked
//! rejected and their message is submitted as a fresh queued input first, so a
//! crash between the two steps keeps the message (the claimed row then settles
//! as delivery-unknown at turn end).

use anyhow::{Result, ensure};
use engine_core::{EntityId, input_queue::{Part, Submission}};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::{
    domain_refusal::DomainRefusalCode as Code,
    fault::FaultCode,
    journal::append_explicit,
    journal_reply::CommandReply,
    input_queue::TurnEnd,
    step_receipt::StepReceipt,
    turn_actor::{JobPhase, Steering},
    turn_settlement::{SteeringPhase, steering},
    turn_steps::{Answered, Requested, StepKey},
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};

use crate::input_queue::STEER_OPERATION_PREFIX as QUEUE_STEER_PREFIX;

/// The refusal fact a refused step steer leaves in the journal.
pub(crate) const STEER_REFUSED: &str = "turn.steer_refused";

#[derive(Serialize)]
struct SteerRefused<'a> {
    turn: &'a str,
    operation: &'a str,
    code: &'static str,
    requeued_as: Option<&'a str>,
}

/// Refuse one claimed steer of step turn `turn` and keep its message as input.
pub(crate) fn refuse(
    db: &mut Connection,
    run: &str,
    turn: &str,
    operation: &str,
    message: &str,
) -> Result<CommandReply> {
    let queue_steer = operation.starts_with(QUEUE_STEER_PREFIX);
    let requeued = if queue_steer { None } else { requeue(db, run, turn, operation, message)? };
    let tx = db.transaction()?;
    let reservation: i64 =
        tx.query_row("SELECT seq FROM jobs WHERE run=? AND id=?", params![run, turn], |row| row.get(0))?;
    if !crate::input_queue::acknowledge_steer(&tx, run, turn, operation, false)? {
        crate::turn_settlement::steering::acknowledge(&tx, run, turn, operation, false)?;
    }
    append_explicit(
        &tx,
        run,
        STEER_REFUSED,
        reservation,
        SteerRefused {
            turn,
            operation,
            code: FaultCode::ActiveTurnNotSteerable.name(),
            requeued_as: requeued.as_deref(),
        },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(turn),
            subject: SubjectId::Turn(turn),
            turn: Some(turn),
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(CommandReply::Empty(()))
}

/// Submit a steering-table message as a queued input for the turn's node.
/// The id is derived from (turn, operation), so a retried refusal dedupes. `None` for a delegated
/// subagent: its node closes with this turn, so no later turn exists to read the message.
fn requeue(db: &mut Connection, run: &str, turn: &str, operation: &str, message: &str) -> Result<Option<String>> {
    let target: String = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", params![run, turn], |row| row.get(0))?;
    if crate::delegation::is_delegated(db, run, &target)? {
        return Ok(None);
    }
    let digest = Sha256::digest(format!("{turn}/{operation}").as_bytes());
    let id = format!("steer-refused-{}", &format!("{digest:x}")[..32]);
    crate::input_queue::submit(
        db,
        run,
        Submission {
            id: EntityId(id.clone()),
            target: EntityId(target),
            parts: vec![Part::Text { text: message.to_owned() }],
            expected_turn_id: None,
            cause_seq: None,
        },
    )?;
    Ok(Some(id))
}


/// A new public capability. Never map it to the legacy live/threaded steer flag.
pub(crate) const CAPABILITY: &str = "next_provider_step";

/// Install the steering table. SQLite cannot bind parameters in DDL, so the index renders the
/// typed phases.
pub(crate) fn initialize(tx: &Transaction<'_>) -> Result<()> {
    let unresolved = unresolved_phases_sql();
    Ok(tx.execute_batch(&format!("
CREATE TABLE IF NOT EXISTS step_owner_steering(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    reservation INTEGER NOT NULL,
    step INTEGER NOT NULL CHECK(step > 0),
    operation TEXT NOT NULL,
    PRIMARY KEY(run, turn, step),
    UNIQUE(run, turn, operation),
    FOREIGN KEY(run, turn, operation) REFERENCES steering(run,id,operation)
);
CREATE INDEX IF NOT EXISTS step_owner_steering_recent
    ON events(run,seq DESC) WHERE kind='input.received'
    AND json_extract(payload,'$.owner_steering')='next_provider_step';
CREATE INDEX IF NOT EXISTS step_owner_steering_pending
    ON steering(run,seq DESC) WHERE phase IN ({unresolved});"))?)
}

/// Rendered, not bound: SQLite uses the partial index above only for the same constants.
fn unresolved_phases_sql() -> String {
    format!("'{}','{}'", SteeringPhase::StepPending.as_str(), SteeringPhase::StepClaimed.as_str())
}

/// Who a turn's owner messages reach.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Reader {
    Core,
    /// A node `delegate_subagents` opened, at any depth. Its only turn is the one that runs.
    Subagent,
    /// A side agent or an owner-spawned node: an owner input becomes its next turn.
    NextTurn,
}

impl Reader {
    pub(crate) fn of(db: &Connection, run: &str, role: &str) -> Result<Self> {
        Ok(if role == "core" {
            Self::Core
        } else if crate::delegation::is_delegated(db, run, role)? {
            Self::Subagent
        } else {
            Self::NextTurn
        })
    }
}

pub(crate) fn supported(reader: Reader, provider: &str) -> bool {
    let reads_steps = match reader {
        Reader::Core => crate::edition::EDITION == crate::edition::Edition::Public,
        Reader::Subagent => true,
        Reader::NextTurn => false,
    };
    reads_steps && crate::model_routes::provider(provider).is_some()
}

/// The live turn an owner message is bound to.
pub(crate) struct Target {
    pub(crate) reservation: i64,
    pub(crate) role: String,
    /// The turn reads the message at its next step; otherwise its adapter is offered it live.
    pub(crate) next_step: bool,
}

/// Resolve the turn an owner message names, or refuse with what stands in the way.
pub(crate) fn target(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Target> {
    let no_active_turn = || {
        Code::ActiveProviderTurnRequired.required(Some(run), "active_turn_exists").with_turn(turn)
    };
    let (reservation, role, phase): (i64, String, String) = tx
        .query_row(
            "SELECT j.seq,t.role,j.phase FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND j.id=?",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?
        .ok_or_else(no_active_turn)?;
    let next_step = admits(tx, run, turn, reservation)?;
    if !next_step {
        let phase = JobPhase::from_storage(&phase)?;
        crate::delegation::refuse_finished(tx, run, &role, turn, phase)?;
        ensure!(phase == JobPhase::Running, no_active_turn());
        crate::delegation::refuse_owner_input(tx, run, &role, turn)?;
    }
    Ok(Target { reservation, role, next_step })
}

/// Authorize from the exact live reservation, never from a request or its display label.
/// A turn parked on an approval still owes a step, so it takes a message too.
pub(crate) fn admits(tx: &Transaction<'_>, run: &str, turn: &str, reservation: i64)
    -> Result<bool> {
    let scope = tx.query_row(
        "SELECT j.provider,t.role,json_extract(e.payload,'$.provider') FROM jobs j JOIN turns t USING(run,id)
         JOIN events e ON e.run=j.run AND e.seq=j.seq
         WHERE j.run=?1 AND j.id=?2 AND j.seq=?3 AND j.phase IN (?5,?6)
           AND e.kind='turn.reserved' AND json_extract(e.payload,'$.id')=j.id
           AND json_extract(e.payload,'$.capabilities.owner_steering')=?4",
        params![
            run, turn, reservation, CAPABILITY,
            JobPhase::Running.as_str(), JobPhase::AwaitingApproval.as_str(),
        ],
        |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?)),
    ).optional()?;
    let Some((provider, role, reserved_provider)) = scope else { return Ok(false) };
    ensure!(
        provider == reserved_provider && supported(Reader::of(tx, run, &role)?, &provider),
        "owner_step_steering_reservation_changed"
    );
    Ok(true)
}

/// Snapshot at most one authenticated operation for a naturally required fresh step.
pub(crate) fn prepare(tx: &Transaction<'_>, key: &StepKey<'_>, reservation: i64, provider: &str) -> Result<()> {
    let stale: bool = tx.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM step_owner_steering a
           LEFT JOIN jobs j ON j.run=a.run AND j.id=a.turn
           WHERE a.run=?1 AND a.turn=?2 AND a.step<=?3
             AND (a.reservation<>?4 OR j.seq IS NULL OR j.seq<>?4
                  OR j.provider<>?5 OR j.phase<>?6)
         )",
        params![key.run, key.turn, key.step, reservation, provider, JobPhase::Running.as_str()],
        |row| row.get(0),
    )?;
    ensure!(!stale, "owner_step_steering_reservation_changed");
    if key.step == 0 || !admits(tx, key.run, key.turn, reservation)? {
        return Ok(());
    }
    let bound_provider: String = tx.query_row(
        "SELECT provider FROM jobs WHERE run=? AND id=? AND seq=?",
        params![key.run, key.turn, reservation],
        |row| row.get(0),
    )?;
    ensure!(bound_provider == provider, "owner_step_steering_provider_changed");
    let requested: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=? AND turn=? AND step=?)",
        params![key.run, key.turn, key.step],
        |row| row.get(0),
    )?;
    if !requested && let Some(owner) = next_addition(tx, key, reservation)? {
        tx.execute(
            "INSERT INTO step_owner_steering(run,turn,reservation,step,operation) VALUES(?,?,?,?,?)",
            params![key.run, key.turn, reservation, key.step, owner.operation],
        )?;
    }
    Ok(())
}

/// The oldest of what the owner added to this turn: a steer they typed, or a waiting message they gave to it.
fn next_addition(tx: &Transaction<'_>, key: &StepKey<'_>, reservation: i64) -> Result<Option<Steering>> {
    let typed: Option<i64> = tx.query_row(
        "SELECT min(seq) FROM steering WHERE run=? AND id=? AND phase=?",
        params![key.run, key.turn, SteeringPhase::StepPending.as_str()],
        |row| row.get(0),
    )?;
    match crate::input_queue::given_at(tx, key.run, key.turn)? {
        Some(given) if typed.is_none_or(|typed| given < typed) => {
            crate::input_queue::claim_for_step(tx, key.run, key.turn)
        }
        _ => steering::claim_for_step(tx, key.run, key.turn, reservation),
    }
}

pub(crate) fn journaled(
    tx: &Transaction<'_>, key: &StepKey<'_>,
) -> Result<Vec<(u32, String)>> {
    let mut query = tx.prepare(
        "SELECT a.step,s.message FROM step_owner_steering a
         JOIN steering s ON s.run=a.run AND s.id=a.turn AND s.operation=a.operation
         WHERE a.run=? AND a.turn=? AND a.step<=? ORDER BY a.step",
    )?;
    Ok(query.query_map(params![key.run, key.turn, key.step], |row| {
        Ok((row.get(0)?, row.get(1)?))
    })?.collect::<rusqlite::Result<_>>()?)
}

pub(crate) fn new_bytes(tx: &Connection, key: &StepKey<'_>) -> Result<u64> {
    Ok(tx.query_row(
        "SELECT length(CAST(s.message AS BLOB)) FROM step_owner_steering a
         JOIN steering s ON s.run=a.run AND s.id=a.turn AND s.operation=a.operation
         WHERE a.run=? AND a.turn=? AND a.step=?",
        params![key.run, key.turn, key.step],
        |row| row.get(0),
    ).optional()?.unwrap_or(0))
}

fn operation(tx: &Transaction<'_>, key: &StepKey<'_>) -> Result<Option<(String, i64)>> {
    Ok(tx.query_row(
        "SELECT operation,reservation FROM step_owner_steering WHERE run=? AND turn=? AND step=?",
        params![key.run, key.turn, key.step],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?)
}

pub(crate) fn record_included(
    tx: &Transaction<'_>, key: &StepKey<'_>, request: &Requested,
) -> Result<()> {
    let Some((operation, _)) = operation(tx, key)? else { return Ok(()) };
    // A message of the queue already has its own `input.steer_claimed`.
    if request.replayed || operation.starts_with(QUEUE_STEER_PREFIX) {
        return Ok(());
    }
    let input = format!("steer:{}/{}", key.turn, operation);
    append_explicit(
        tx, key.run, "input.steer_step_included", request.seq,
        json!({
            "id":input, "operation":operation, "turn":key.turn, "step":key.step,
            "requested_seq":request.seq, "request_digest":request.request_digest,
            "delivery":"turn_only",
        }),
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn(key.turn),
            subject: SubjectId::Input(&input), turn: Some(key.turn), kind_version: 1,
        },
    )?;
    Ok(())
}

/// The caller admits the provider receipt and journals it in this transaction.
pub(crate) fn acknowledge(
    tx: &Transaction<'_>, key: &StepKey<'_>, request: &Requested, answer: &Answered,
    receipt: &StepReceipt,
) -> Result<()> {
    let Some((operation, reservation)) = operation(tx, key)? else { return Ok(()) };
    if answer.replayed || receipt.fixture {
        return Ok(());
    }
    let bound: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps s JOIN jobs j ON j.run=s.run AND j.id=s.turn
         JOIN events e ON e.run=s.run AND e.seq=s.answered_seq
         WHERE s.run=?1 AND s.turn=?2 AND s.step=?3 AND s.requested_seq=?4
           AND s.request_digest=?5 AND s.idempotency_key=?6 AND s.answered_seq=?7
           AND e.kind='step.answered' AND e.cause=s.requested_seq AND j.seq=?8 AND j.provider=?9
           AND json_extract(s.receipt,'$.request_idempotency_key')=s.idempotency_key
           AND json_extract(s.receipt,'$.provider')=j.provider
           AND json_extract(s.receipt,'$.step')=s.step
           AND json_extract(s.receipt,'$.fixture')=0)",
        params![
            key.run, key.turn, key.step, request.seq, request.request_digest,
            request.idempotency_key, answer.cause, reservation, receipt.provider.id(),
        ],
        |row| row.get(0),
    )?;
    ensure!(
        bound && receipt.step == key.step
            && receipt.request_idempotency_key == request.idempotency_key,
        "owner_step_steering_receipt_scope_mismatch"
    );
    steering::acknowledge_step(tx, key.run, key.turn, &operation, answer.cause)
}

/// Internal phases remain invisible to clients that only understand legacy outcomes.
pub(crate) fn readback(
    tx: &Transaction<'_>, run: &str, turn: &str, state: &str,
) -> Result<String> {
    let pending = state == SteeringPhase::StepPending.as_str();
    if !pending && state != SteeringPhase::StepClaimed.as_str() {
        return Ok(state.to_owned());
    }
    // A pre-feature writer cannot claim either isolated phase. If it closed the turn,
    // recover that terminal disposition without treating the queued text as delivered.
    let terminal = closed_turn(tx, run, turn)?;
    let phase = match terminal {
        Some((seq, stopped)) => {
            let end = if stopped { TurnEnd::Cancelled } else { TurnEnd::Settled };
            steering::finish(tx, run, turn, seq, end)?;
            if !pending { SteeringPhase::Unknown }
            else if stopped { SteeringPhase::Withdrawn }
            else { SteeringPhase::NotDelivered }
        }
        None if pending => SteeringPhase::Pending,
        None => SteeringPhase::Claimed,
    };
    Ok(phase.as_str().to_owned())
}

fn closed_turn(db: &Connection, run: &str, turn: &str) -> Result<Option<(i64, bool)>> {
    Ok(db.query_row(
        "SELECT e.seq, EXISTS(
            SELECT 1 FROM events c JOIN fact_metadata cm USING(run,seq)
            WHERE c.run=e.run AND cm.turn=m.turn AND c.kind='turn.cancel_requested'
         ) FROM events e JOIN fact_metadata m USING(run,seq) JOIN turns t ON t.run=e.run AND t.id=m.turn
         WHERE e.run=? AND m.turn=? AND e.kind='turn.finished' AND t.result IS NOT NULL
         ORDER BY e.seq DESC LIMIT 1",
        params![run, turn],
        |row| Ok((row.get::<_, i64>(0)?, row.get::<_, bool>(1)?)),
    ).optional()?)
}

#[derive(Serialize)]
pub(crate) struct Status {
    turn: String,
    operation: String,
    status: String,
}

/// Owner-only head projection. Pending operations get their own bounded index
/// traversal so a burst of settled controls cannot evict unresolved controls.
pub(crate) fn snapshot(db: &Connection, run: &str) -> Result<Vec<Status>> {
    const RECENT_MAX: i64 = 64;
    const UNRESOLVED_MAX: i64 = 64;
    let unresolved = unresolved_phases_sql();
    let mut query = db.prepare(&format!(
        "WITH recent(turn,operation,seq) AS (
           SELECT json_extract(payload,'$.expected_turn_id'),json_extract(payload,'$.operation'),seq
           FROM events WHERE run=?1 AND kind='input.received'
             AND json_extract(payload,'$.owner_steering')='next_provider_step'
           ORDER BY seq DESC LIMIT ?2
         ), unresolved(turn,operation,seq) AS (
           SELECT id,operation,seq FROM steering WHERE run=?1
             AND phase IN ({unresolved}) AND operation NOT GLOB '{QUEUE_STEER_PREFIX}*'
           ORDER BY seq DESC LIMIT ?3
         ), candidates AS (SELECT * FROM recent UNION SELECT * FROM unresolved)
         SELECT c.turn,c.operation,s.phase FROM candidates c
         JOIN steering s ON s.run=?1 AND s.id=c.turn AND s.operation=c.operation AND s.seq=c.seq
         ORDER BY c.seq DESC",
    ))?;
    let rows = query.query_map(params![run, RECENT_MAX, UNRESOLVED_MAX], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))
    })?.collect::<rusqlite::Result<Vec<_>>>()?;
    rows.into_iter().map(|(turn, operation, mut status)| {
        let pending = status == SteeringPhase::StepPending.as_str();
        if pending || status == SteeringPhase::StepClaimed.as_str() {
            let phase = match closed_turn(db, run, &turn)? {
                Some(_) if !pending => SteeringPhase::Unknown,
                Some((_, true)) => SteeringPhase::Withdrawn,
                Some((_, false)) => SteeringPhase::NotDelivered,
                None if pending => SteeringPhase::Pending,
                None => SteeringPhase::Claimed,
            };
            status = phase.as_str().to_owned();
        }
        Ok(Status { turn, operation, status })
    }).collect()
}
