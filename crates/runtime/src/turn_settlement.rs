//! Turn streaming updates, live steering, cancellation, settlement, and crash recovery.
use crate::journal_reply::CommandReply;
use crate::turn_actor::{AdapterStarted, ControlBatch, JobPhase};
use crate::turn_facts::PulseUpdate;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::CancelReason;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use serde_json::value::RawValue;

use crate::{
    domain_refusal::DomainRefusalCode,
    fault::{EngineFault, FaultCode, FaultIds, Refusal, RefusalCode, Stage},
    journal::{append_explicit, identifier},
    run_facts::{ActorRef, CauseRef, FactMetadata, PROVIDER_PAUSED, PROVIDER_RESUMED, SubjectId},
    blobs::BlobRef,
    effect_delivery::ProposalReceipt,
    provider_receipt::{ProviderReceipt, canonical},
    turn_facts::{StoredMessage, StoredText, TurnFacts},
    worker::AdapterOutcome,
};

#[derive(Clone, Copy, Eq, PartialEq)]
pub(crate) enum SteeringPhase {
    Pending,
    Claimed,
    Delivered,
    Rejected,
    NotDelivered,
    Unknown,
}

impl SteeringPhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Claimed => "claimed",
            Self::Delivered => "delivered",
            Self::Rejected => "rejected",
            Self::NotDelivered => "not_delivered",
            Self::Unknown => "unknown",
        }
    }
}

/// Owner cancellation receipt: the turn and the phase the request left it in.
#[derive(Serialize)]
pub(crate) struct CancelReceipt {
    id: String,
    outcome: JobPhase,
}

/// Owner provider-resume receipt.
#[derive(Serialize)]
pub(crate) struct ProviderResumed {
    paused: bool,
    provider: String,
}

/// Owner steering receipt: the steering fact cursor and its delivery phase.
#[derive(Serialize)]
pub(crate) struct SteeringReceipt {
    seq: i64,
    outcome: String,
}

#[path = "turn_steering.rs"]
pub(crate) mod steering;

// The process-group marker remains the only signaling authority. This table
// binds the observed PGID to its reservation for durable audit and recovery.
pub const ADAPTER_CUSTODY_SCHEMA: &str = "CREATE TABLE IF NOT EXISTS adapter_groups(
    run TEXT NOT NULL, id TEXT NOT NULL, reservation INTEGER NOT NULL,
    pgid INTEGER NOT NULL CHECK(pgid > 1), PRIMARY KEY(run,id),
    FOREIGN KEY(run,id) REFERENCES jobs(run,id));";

const MAX_GENERATED_FILE_BYTES: usize = 24576;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct GeneratedFile {
    content: String,
}

fn parse_generated_file<'de, D: serde::Deserializer<'de>>(
    result: D,
) -> std::result::Result<String, String> {
    #[derive(Deserialize)]
    struct Receipt<'a> {
        #[serde(borrow)]
        messages: Vec<MessageText<'a>>,
    }

    #[derive(Deserialize)]
    struct MessageText<'a> {
        #[serde(borrow)]
        text: Option<std::borrow::Cow<'a, str>>,
    }

    let receipt =
        Receipt::deserialize(result).map_err(|_| "missing generated file message".to_owned())?;
    let text = receipt
        .messages
        .last()
        .and_then(|message| message.text.as_deref())
        .ok_or_else(|| "missing generated file message".to_owned())?;
    let generated: GeneratedFile =
        serde_json::from_str(text).map_err(|err| format!("invalid generated file JSON: {err}"))?;
    if generated.content.len() > MAX_GENERATED_FILE_BYTES {
        return Err(format!(
            "generated file exceeds {MAX_GENERATED_FILE_BYTES} bytes ({} bytes)",
            generated.content.len()
        ));
    }
    Ok(generated.content)
}

pub fn cancel(db: &mut Connection, run: &str, id: &str) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let (phase, cause): (String, i64) = tx
        .query_row(
            "SELECT phase,seq FROM jobs WHERE run=? AND id=?",
            params![run, id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::UnknownTurn
                .required(Some(run), "turn_exists")
                .with_turn(id)
        })?;
    let phase = JobPhase::from_storage(&phase)?;
    if phase == JobPhase::AwaitingApproval {
        // No actor holds a parked turn: deny its approvals, then settle it here.
        stop_parked(&tx, run, id, cause, cause, CancelReason::User, id)?;
        tx.commit()?;
        settle_stopped_parked(db, run, id)?;
        return Ok(CancelReceipt { id: id.to_owned(), outcome: JobPhase::Cancelled }.into());
    }
    if phase != JobPhase::Running {
        return Ok(CancelReceipt { id: id.to_owned(), outcome: phase }.into());
    }
    crate::turn_lifecycle::stop(&tx, run, id, cause, cause, CancelReason::User)?;
    tx.commit()?;
    Ok(CancelReceipt {
        id: id.to_owned(),
        outcome: JobPhase::Stopping,
    }
    .into())
}

pub fn resume_provider(
    db: &mut Connection,
    run: &str,
    provider: &str,
) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let seq: Option<i64> = tx
        .query_row(
            "SELECT seq FROM provider_pauses WHERE run=? AND provider=?",
            params![run, provider],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(cause) = seq {
        append_explicit(
            &tx,
            run,
            PROVIDER_RESUMED,
            cause,
            json!({"provider": provider, "reason": "owner_requested"}),
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::System("provider_resume_requested"),
                subject: SubjectId::Provider(provider),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "DELETE FROM provider_pauses WHERE run=? AND provider=?",
            params![run, provider],
        )?;
    }
    tx.commit()?;
    Ok(ProviderResumed {
        paused: false,
        provider: provider.to_owned(),
    }
    .into())
}

pub fn steer(
    db: &mut Connection,
    run: &str,
    id: &str,
    operation: &str,
    message: &str,
) -> Result<CommandReply> {
    ensure!(
        identifier(operation),
        DomainRefusalCode::InvalidSteer
            .required(Some(run), "steering_operation_identifier")
            .with_turn(id)
    );
    DomainRefusalCode::InvalidSteer
        .text(
            Some(run),
            "steering_message_bytes",
            message,
            crate::budgets::LIMITS.steer_bytes,
        )
        .map_err(|refusal| refusal.with_turn(id))?;
    let tx = db.transaction()?;
    if let Some((old, seq, state)) = tx
        .query_row(
            "SELECT message,seq,phase FROM steering WHERE run=? AND id=? AND operation=?",
            params![run, id, operation],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?
    {
        ensure!(
            old == message,
            DomainRefusalCode::SteeringIdentityConflict
                .required(Some(run), "steering_message_matches")
                .with_turn(id)
        );
        return Ok(SteeringReceipt { seq, outcome: state }.into());
    }
    let (seq, role): (i64, String) = tx
        .query_row(
            "SELECT j.seq,t.role FROM jobs j JOIN turns t USING(run,id) \n             WHERE j.run=? AND j.id=? AND j.phase=?",
            params![run, id, JobPhase::Running.as_str()],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::ActiveProviderTurnRequired
                .required(Some(run), "active_turn_exists")
                .with_turn(id)
        })?;
    let used: u64 = tx.query_row(
        "SELECT count(*) FROM steering WHERE run=? AND id=?",
        params![run, id],
        |row| row.get(0),
    )?;
    if used >= crate::protocol::MAX_STEERING_OPERATIONS {
        return Err(Refusal::limit(
            RefusalCode::SteeringBudgetExhausted,
            Stage::Admission,
            "steering_operations_lt",
            crate::protocol::MAX_STEERING_OPERATIONS,
            used,
            FaultIds::turn(run, id),
        )
        .into());
    }
    let cursor = steering::Steering {
        run,
        turn: id,
        operation,
    }
    .queue(&tx, seq, &role, message, steering::Author::Owner)?;
    tx.commit()?;
    Ok(SteeringReceipt {
        seq: cursor,
        outcome: SteeringPhase::Pending.as_str().to_owned(),
    }
    .into())
}

pub fn adapter_started(
    db: &mut Connection,
    run: &str,
    id: &str,
    pgid: u32,
) -> Result<CommandReply> {
    ensure!(
        pgid > 1 && i32::try_from(pgid).is_ok(),
        "invalid_adapter_pgid"
    );
    let tx = db.transaction()?;
    let (phase, reservation): (String, i64) = tx.query_row(
        "SELECT phase,seq FROM jobs WHERE run=? AND id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    if phase == JobPhase::Running {
        use engine_core::lifecycle::{AdapterId, Turn, TurnChange};
        let registered: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM adapter_groups WHERE run=? AND id=?)",
            params![run, id],
            |row| row.get(0),
        )?;
        if registered {
            let prior = Turn::Running {
                adapter: AdapterId(format!("{run}/{id}")),
            };
            prior.advance(&TurnChange::Start {
                adapter: AdapterId(pgid.to_string()),
            })?;
        }
        let digest: String = tx.query_row(
            "SELECT json_extract(payload,'$.context_ref.sha256') FROM events WHERE run=? AND seq=?",
            params![run, reservation],
            |row| row.get(0),
        )?;
        crate::turn_lifecycle::start(run, id, &digest)?;
        tx.execute(
            "INSERT INTO adapter_groups(run,id,reservation,pgid) VALUES(?,?,?,?)",
            params![run, id, reservation, pgid],
        )?;
        append_explicit(
            &tx,
            run,
            "turn.started",
            reservation,
            json!({"id":id,"pgid":pgid}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(id),
                subject: SubjectId::Turn(id),
                turn: Some(id),
                kind_version: 1,
            },
        )?;
    }
    tx.commit()?;
    Ok(AdapterStarted {
        phase,
        reservation: u64::try_from(reservation)?,
    }
    .into())
}

/// The reservation a step turn starts under: `stream.after`/`live.begin` and the
/// `StepTurn.cause` of every step request.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) struct StepTurnStarted {
    pub(crate) phase: JobPhase,
    pub(crate) reservation: i64,
}

/// Start a stepped turn: `Running` → started under its reservation, like
/// [`adapter_started`] but with no process group (each step's adapter process is
/// held by `AdapterStepTransport`'s own custody) and no `adapter_groups` row.
/// A turn that is no longer `Running` returns its phase and starts nothing.
pub(crate) fn step_turn_started(db: &mut Connection, run: &str, id: &str) -> Result<StepTurnStarted> {
    let tx = db.transaction()?;
    let (phase, reservation): (String, i64) = tx.query_row(
        "SELECT phase,seq FROM jobs WHERE run=? AND id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    if phase == JobPhase::Running {
        let digest: String = tx.query_row(
            "SELECT json_extract(payload,'$.context_ref.sha256') FROM events WHERE run=? AND seq=?",
            params![run, reservation],
            |row| row.get(0),
        )?;
        crate::turn_lifecycle::start(run, id, &digest)?;
        append_explicit(
            &tx,
            run,
            "turn.started",
            reservation,
            json!({"id":id,"stepped":true}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(id),
                subject: SubjectId::Turn(id),
                turn: Some(id),
                kind_version: 1,
            },
        )?;
    }
    tx.commit()?;
    Ok(StepTurnStarted { phase, reservation })
}

/// A completed stepped turn as stored in `turns.result`: the `steps[]` receipt
/// plus the terminal fact cursor.
#[derive(Serialize)]
struct CompletedStepsTurn<'a> {
    #[serde(flatten)]
    receipt: &'a crate::step_receipt::StepsTurnReceipt,
    seq: i64,
}

/// The `turn.finished` receipt of a stepped turn: the final step's model, turn and
/// messages, plus every step receipt under `steps` (contract §4), so the receipt the
/// client reads through `receipt_ref` carries each step's model, Shoal receipt id,
/// usage and accounting.
pub(crate) fn stepped_turn_receipt(
    receipt: &crate::step_receipt::StepsTurnReceipt,
) -> Result<ProviderReceipt> {
    use crate::provider_receipt::Wire;
    let last = receipt.steps.last().context("steps_turn_without_steps")?;
    let steps: crate::adapter_frames::ProviderPayload =
        serde_json::from_str(canonical(&receipt.steps)?.get())?;
    Ok(ProviderReceipt {
        provider: receipt.provider,
        model: Wire::Value(last.model.clone()),
        thread: Wire::Null,
        turn: Wire::Value(last.turn.clone()),
        messages: Wire::Value(receipt.messages.clone()),
        usage: Wire::Absent,
        session_reusable: Wire::Absent,
        extra: std::collections::BTreeMap::from([("steps".to_owned(), steps)]),
    })
}

/// Settle a stepped turn that finished: the `Complete` settlement with the
/// `steps[]` receipt as `turns.result`. The final step's messages become the
/// turn's message facts. A turn stopped meanwhile settles as cancelled.
pub(crate) fn finish_steps(
    db: &mut Connection,
    run: &str,
    id: &str,
    receipt: &crate::step_receipt::StepsTurnReceipt,
) -> Result<SettledTurn> {
    let tx = db.transaction()?;
    let (phase, seq, provider, role): (String, i64, String, String) = tx.query_row(
        "SELECT j.phase,j.seq,j.provider,t.role FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND j.id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    if phase != JobPhase::Running {
        drop(tx);
        let fault = EngineFault::new(
            "engine",
            Stage::Settlement,
            FaultCode::CancelRequested,
            "operator requested cancellation",
            FaultIds::turn(run, id),
        );
        return finish(db, run, id, AdapterOutcome::failure(fault));
    }
    let thin = stepped_turn_receipt(receipt)?;
    let lifecycle = crate::turn_lifecycle::state(&tx, run, id, seq, phase)?;
    crate::provider_approval::close(&tx, run, id)?;
    let facts = TurnFacts {
        tx: &tx,
        run,
        turn: id,
        reservation: seq,
        provider: &provider,
        role: &role,
    };
    facts.close_open_tools(false)?;
    let uncompacted = canonical(&thin)?;
    crate::messaging::reject_reply(&tx, run, &role, id, seq, &*uncompacted)?;
    let finished = facts.finish(&lifecycle, Some(&thin), None, false, None)?;
    let terminal = finished.seq;
    crate::topology::turn_settled(&tx, run, &role, id, terminal, crate::topology::AgentStatus::Completed)?;
    crate::advice::settle(&tx, run, id, terminal, &*uncompacted)?;
    tx.execute(
        "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2",
        params![run, id, JobPhase::Complete.as_str()],
    )?;
    crate::composition::finish_job(&tx, run, id, &role, terminal, &*uncompacted, None)?;
    let settled = SettledTurn(canonical(&CompletedStepsTurn { receipt, seq: terminal })?);
    crate::input_queue::turn_finished(&tx, run, id)?;
    steering::finish(&tx, run, id, terminal)?;
    tx.execute(
        "UPDATE turns SET result=? WHERE run=? AND id=?",
        params![settled.0.get(), run, id],
    )?;
    tx.commit()?;
    Ok(settled)
}

pub fn update(
    db: &mut Connection,
    run: &str,
    id: &str,
    update: Option<PulseUpdate>,
) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let (phase, seq, provider, role): (String, i64, String, String) = tx.query_row(
        "SELECT j.phase,j.seq,j.provider,t.role FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND j.id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    let accepts_provider_updates = matches!(phase, JobPhase::Running | JobPhase::Stopping);
    let claim = phase == JobPhase::Running && update.is_none();
    match update {
        Some(PulseUpdate::Steering(ack)) => {
            if !crate::input_queue::acknowledge_steer(&tx, run, id, &ack.operation, ack.accepted)? {
                steering::acknowledge(&tx, run, id, &ack.operation, ack.accepted)?;
            }
        }
        Some(PulseUpdate::Approval(pulse)) if accepts_provider_updates => {
            let encoded = serde_json::to_vec(&pulse.approval)?;
            let request =
                serde_json::from_slice(&encoded).context("invalid_provider_approval")?;
            crate::provider_approval::record(&tx, run, id, &provider, seq, request)?;
        }
        Some(PulseUpdate::Fact(fact)) if accepts_provider_updates => {
            TurnFacts {
                tx: &tx,
                run,
                turn: id,
                reservation: seq,
                provider: &provider,
                role: &role,
            }
            .adapter_update(fact)?;
        }
        _ => (),
    }
    let steering = if claim {
        if let Some(input) = crate::input_queue::claim_steer(&tx, run, id)? {
            Some(input)
        } else {
            steering::claim(&tx, run, id)?
        }
    } else {
        None
    };
    let approvals = if claim {
        crate::provider_approval::claim(&tx, run, id)?
    } else {
        Vec::new()
    };
    let cursor = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| {
        row.get(0)
    })?;
    tx.commit()?;
    Ok(ControlBatch {
        phase,
        steering,
        approvals,
        cursor,
    }
    .into())
}

/// A completed turn as stored in `turns.result` and returned as the reply:
/// the receipt compacted once by `TurnFacts::finish` plus settlement facts.
#[derive(Serialize)]
pub(crate) struct CompletedTurn {
    #[serde(flatten)]
    receipt: ProviderReceipt<StoredMessage>,
    seq: i64,
    #[serde(flatten)]
    proposal: TurnProposal,
}

/// What a completed turn's generated file became. Encodes as no key, a
/// `proposal` receipt, or a `proposal_error` string `"<code>: <detail>"`.
pub(crate) enum TurnProposal {
    None,
    Proposed(ProposalReceipt),
    Refused(ProposalRefusal),
}

/// Why a completed turn's generated file was not proposed.
pub(crate) struct ProposalRefusal {
    code: ProposalRefusalCode,
    detail: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ProposalRefusalCode {
    InvalidGeneratedFile,
}

impl ProposalRefusalCode {
    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::InvalidGeneratedFile => "invalid_generated_file",
        }
    }
}

impl std::fmt::Display for ProposalRefusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code.name(), self.detail)
    }
}

impl Serialize for TurnProposal {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeMap;
        let mut map = serializer.serialize_map(None)?;
        match self {
            Self::None => {}
            Self::Proposed(receipt) => map.serialize_entry("proposal", receipt)?,
            Self::Refused(refusal) => {
                map.serialize_entry("proposal_error", &refusal.to_string())?;
            }
        }
        map.end()
    }
}

/// Partial text of a failed turn: inline, or moved to a blob past the inline limit.
#[derive(Serialize)]
enum PartialText {
    #[serde(rename = "partial_text")]
    Inline(String),
    #[serde(rename = "partial_text_ref")]
    Stored(BlobRef),
}

impl From<StoredText> for PartialText {
    fn from(text: StoredText) -> Self {
        match text {
            StoredText::Inline(text) => Self::Inline(text),
            StoredText::Stored(blob) => Self::Stored(blob),
        }
    }
}

/// A failed, refused or cancelled turn. `R` is the uncompacted receipt while
/// settlement reads it and the compacted one once it is stored.
#[derive(Serialize)]
pub(crate) struct FailedTurn<'a, R> {
    id: &'a str,
    role: &'a str,
    provider: &'a str,
    outcome: &'static str,
    reason: FaultCode,
    fault: &'a EngineFault,
    #[serde(flatten)]
    partial_text: PartialText,
    seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    partial_receipt: Option<R>,
}

/// The single stored and replied shape of a settled turn.
#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum TurnResult<'a> {
    Completed(CompletedTurn),
    Failed(FailedTurn<'a, ProviderReceipt<StoredMessage>>),
}

/// A settled turn, canonically encoded once: the `turns.result` bytes and the reply.
pub(crate) struct SettledTurn(Box<RawValue>);

impl SettledTurn {
    pub(crate) fn into_raw(self) -> Box<RawValue> {
        self.0
    }
}

pub fn finish(
    db: &mut Connection,
    run: &str,
    id: &str,
    outcome: AdapterOutcome,
) -> Result<SettledTurn> {
    let tx = db.transaction()?;
    let (phase, seq, provider, role): (String, i64, String, String) = tx.query_row(
        "SELECT j.phase,j.seq,j.provider,t.role FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND j.id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    let lifecycle = crate::turn_lifecycle::state(&tx, run, id, seq, phase)?;
    crate::provider_approval::close(&tx, run, id)?;
    let cancelled = phase == JobPhase::Stopping
        || matches!(&outcome,
        AdapterOutcome::Failed {fault, ..} if matches!(fault.detail.code, FaultCode::Interrupted | FaultCode::CancelRequested | FaultCode::OutputBudgetExceeded | FaultCode::Deadline | FaultCode::DaemonRestarted));
    let facts = TurnFacts {
        tx: &tx,
        run,
        turn: id,
        reservation: seq,
        provider: &provider,
        role: &role,
    };
    facts.close_open_tools(cancelled)?;

    let (settled, terminal) = if phase == JobPhase::Running
        && let AdapterOutcome::Complete(receipt) = outcome
    {
        // Readers below see every message text, so they get the uncompacted receipt.
        let uncompacted = canonical(&receipt)?;
        let edit = tx
            .query_row(
                "SELECT name,digest FROM edit_inputs WHERE run=? AND seq=(SELECT cause FROM turns WHERE run=? AND id=?)",
                params![run, run, id],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
            )
            .optional()?
            .map(|(name, before)| (name, before, parse_generated_file(&*uncompacted)));
        let edit_ref = match &edit {
            Some((_, _, Ok(content))) => Some(crate::blobs::put(&tx, run, content.as_bytes())?),
            _ => None,
        };
        crate::messaging::reject_reply(&tx, run, &role, id, seq, &*uncompacted)?;
        let finished = facts.finish(&lifecycle, Some(&receipt), None, false, edit_ref.as_ref())?;
        let terminal = finished.seq;
        crate::topology::turn_settled(
            &tx,
            run,
            &role,
            id,
            terminal,
            crate::topology::AgentStatus::Completed,
        )?;
        crate::advice::settle(&tx, run, id, terminal, &*uncompacted)?;
        let mut proposal = TurnProposal::None;
        if let Some((name, before, edit)) = edit {
            match edit {
                Ok(content) => {
                    let action = if before.is_some() {
                        crate::files::Action::Replace
                    } else {
                        crate::files::Action::Create
                    };
                    proposal = TurnProposal::Proposed(crate::effect_delivery::propose(
                        &tx,
                        run,
                        crate::journal::ProposalInput {
                            cause: terminal,
                            origin: crate::effect_delivery::ProposalOrigin::Turn {
                                id,
                                actor: &role,
                            },
                            action,
                            before,
                            effect: id.to_owned(),
                            name,
                            content,
                        },
                    )?);
                }
                Err(detail) => {
                    crate::file_edit_facts::refuse_generated_file(&tx, run, id, terminal, &detail)?;
                    proposal = TurnProposal::Refused(ProposalRefusal {
                        code: ProposalRefusalCode::InvalidGeneratedFile,
                        detail,
                    });
                }
            }
        }
        tx.execute(
            "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2",
            params![run, id, JobPhase::Complete.as_str()],
        )?;
        crate::composition::finish_job(&tx, run, id, &role, terminal, &*uncompacted, None)?;
        let completed = CompletedTurn {
            receipt: finished
                .receipt
                .context("finished_turn_without_receipt")?,
            seq: terminal,
            proposal,
        };
        (
            SettledTurn(canonical(&TurnResult::Completed(completed))?),
            terminal,
        )
    } else {
        let (mut fault, partial_receipt) = match outcome {
            AdapterOutcome::Complete(receipt) => (
                EngineFault::new(
                    "engine",
                    Stage::Settlement,
                    FaultCode::CancelRequested,
                    "operator requested cancellation",
                    FaultIds::turn(run, id),
                ),
                Some(receipt),
            ),
            AdapterOutcome::Failed { fault, partial } => (fault, partial),
        };
        if phase == JobPhase::Stopping
            && !matches!(
                fault.detail.code,
                FaultCode::CancelRequested | FaultCode::DaemonRestarted
            )
        {
            let mut cancellation = EngineFault::new(
                "engine",
                Stage::Settlement,
                FaultCode::CancelRequested,
                "operator requested cancellation",
                FaultIds::turn(run, id),
            );
            cancellation.stderr_log = fault.stderr_log;
            fault = cancellation;
        }
        let code = fault.detail.code;
        let partial_text: String = partial_receipt
            .iter()
            .flat_map(|receipt| receipt.messages())
            .map(|message| message.text.as_str())
            .collect();
        let uncompacted = partial_receipt.as_ref().map(canonical).transpose()?;
        if let Some(receipt) = &uncompacted {
            crate::messaging::reject_reply(&tx, run, &role, id, seq, &**receipt)?;
        }
        let finished = facts.finish(
            &lifecycle,
            partial_receipt.as_ref(),
            Some(&fault),
            cancelled,
            None,
        )?;
        let terminal = finished.seq;
        let outcome = if cancelled {
            JobPhase::Cancelled
        } else if code.is_refusal() {
            JobPhase::Refused
        } else {
            JobPhase::Unknown
        }
        .as_str();
        let node_outcome = if cancelled || code == FaultCode::DaemonRestarted {
            crate::topology::AgentStatus::Shutdown
        } else {
            crate::topology::AgentStatus::Errored
        };
        crate::topology::turn_settled(&tx, run, &role, id, terminal, node_outcome)?;
        crate::advice::fail(&tx, run, id, terminal, &fault)?;
        if code.pauses_provider() {
            let pause = append_explicit(
                &tx,
                run,
                PROVIDER_PAUSED,
                terminal,
                json!({"provider": provider, "reason": code}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Turn(id),
                    subject: SubjectId::Provider(&provider),
                    turn: Some(id),
                    kind_version: 1,
                },
            )?;
            tx.execute(
                "INSERT OR REPLACE INTO provider_pauses VALUES(?,?,?)",
                params![run, provider, pause],
            )?;
        }
        tx.execute(
            "UPDATE jobs SET phase=? WHERE run=? AND id=?",
            params![outcome, run, id],
        )?;
        let read = FailedTurn {
            id,
            role: &role,
            provider: &provider,
            outcome,
            reason: code,
            fault: &fault,
            partial_text: PartialText::Inline(partial_text),
            seq: terminal,
            partial_receipt: uncompacted.as_deref(),
        };
        crate::composition::finish_job(
            &tx,
            run,
            id,
            &role,
            terminal,
            &*canonical(&read)?,
            Some(&fault),
        )?;
        let PartialText::Inline(partial_text) = read.partial_text else {
            anyhow::bail!("partial_text_already_stored");
        };
        let failed = FailedTurn {
            partial_text: facts.inline_or_store(partial_text)?.into(),
            partial_receipt: finished.receipt,
            id: read.id,
            role: read.role,
            provider: read.provider,
            outcome: read.outcome,
            reason: read.reason,
            fault: read.fault,
            seq: read.seq,
        };
        (
            SettledTurn(canonical(&TurnResult::Failed(failed))?),
            terminal,
        )
    };
    crate::input_queue::turn_finished(&tx, run, id)?;
    steering::finish(&tx, run, id, terminal)?;
    tx.execute(
        "UPDATE turns SET result=? WHERE run=? AND id=?",
        params![settled.0.get(), run, id],
    )?;
    tx.commit()?;
    Ok(settled)
}

/// Stop a parked step turn inside `tx` and deny each of its still-pending
/// approvals as cancelled (files untouched). The caller commits, then calls
/// [`settle_stopped_parked`]; a crash between leaves it `stopping` for recovery.
pub(crate) fn stop_parked(
    tx: &rusqlite::Transaction<'_>,
    run: &str,
    turn: &str,
    reservation: i64,
    cause: i64,
    reason: CancelReason,
    operation: &str,
) -> Result<()> {
    crate::turn_lifecycle::stop(tx, run, turn, reservation, cause, reason)?;
    let cancellation: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get(0))?;
    let effects = tx
        .prepare(
            "SELECT c.effect_id FROM turn_step_calls c JOIN effects e ON e.run=c.run AND e.id=c.effect_id
             WHERE c.run=?1 AND c.turn=?2 AND e.phase IN (?3,?4,?5) ORDER BY c.step,c.ordinal",
        )?
        .query_map(
            params![
                run,
                turn,
                engine_core::lifecycle::EffectPhase::Proposed.as_str(),
                engine_core::lifecycle::EffectPhase::Approved.as_str(),
                engine_core::lifecycle::EffectPhase::Claimed.as_str()
            ],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for effect in effects {
        crate::effect_delivery::deny_for_run_cancel(tx, run, &effect, cancellation, operation)?;
    }
    Ok(())
}

/// Settle a parked step turn whose stop just committed (a turn, node or run
/// cancel): no actor holds it, so the canceller settles it `cancelled`. A
/// no-op once settled.
pub(crate) fn settle_stopped_parked(db: &mut Connection, run: &str, id: &str) -> Result<()> {
    let phase: Option<String> = db
        .query_row("SELECT phase FROM jobs WHERE run=? AND id=?", params![run, id], |row| row.get(0))
        .optional()?;
    if phase.as_deref() != Some(JobPhase::Stopping.as_str()) {
        return Ok(());
    }
    let fault = EngineFault::new(
        "engine",
        Stage::Settlement,
        FaultCode::CancelRequested,
        "cancelled while the turn awaited owner approval",
        FaultIds::turn(run, id),
    );
    finish(db, run, id, AdapterOutcome::failure(fault)).map(drop)
}

/// Parked step turns whose approvals all settled before a restart, so no wake
/// is pending: call after [`recover`] and wake each after node start installs
/// the waker. A turn with any call still `awaiting_approval` stays parked.
pub(crate) fn sweep_settled_parked_turns(db: &Connection) -> Result<Vec<crate::step_wake::WakeTurn>> {
    let mut statement = db.prepare(
        "SELECT j.run,j.id FROM jobs j WHERE j.phase=?1 AND NOT EXISTS(
             SELECT 1 FROM turn_step_calls c
             WHERE c.run=j.run AND c.turn=j.id AND c.state=?2)
         ORDER BY j.run,j.seq",
    )?;
    let wakes = statement
        .query_map(params![JobPhase::AwaitingApproval.as_str(), "awaiting_approval"], |row| {
            Ok(crate::step_wake::WakeTurn { run: row.get(0)?, turn: row.get(1)? })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(wakes)
}

/// Settle every turn a restart interrupted. A step turn parked on approval
/// (`awaiting_approval`) is not interrupted: it stays parked for its wake.
pub fn recover(db: &mut Connection) -> Result<()> {
    let jobs = db
        .prepare("SELECT run,id FROM jobs WHERE phase IN (?1,?2)")?
        .query_map(
            params![JobPhase::Running.as_str(), JobPhase::Stopping.as_str()],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )?
        .collect::<Result<Vec<_>, _>>()?;
    for (run, id) in jobs {
        let fault = EngineFault::new(
            "engine",
            Stage::Settlement,
            FaultCode::DaemonRestarted,
            "daemon restarted before adapter settlement",
            FaultIds::turn(&run, &id),
        );
        finish(db, &run, &id, AdapterOutcome::failure(fault))?;
    }
    Ok(())
}

#[cfg(test)]
mod parked_sweep_tests {
    use super::*;

    #[test]
    fn step_sweep_wakes_only_parked_turns_with_no_open_approval() -> Result<()> {
        let dir = std::env::temp_dir().join(format!(
            "parked-sweep-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        db.execute_batch("PRAGMA foreign_keys=OFF")?;
        db.execute("INSERT INTO runs VALUES('r')", [])?;
        for (turn, seq, phase) in [
            ("settled", 1, JobPhase::AwaitingApproval),
            ("waiting", 2, JobPhase::AwaitingApproval),
            ("live", 3, JobPhase::Running),
        ] {
            db.execute(
                "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES('r',?,?,'r','inkling-2-mini',?)",
                params![turn, seq, phase.as_str()],
            )?;
        }
        for (turn, state) in [("settled", "settled"), ("waiting", "settled"), ("waiting", "awaiting_approval")] {
            db.execute(
                "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state)
                 VALUES('r',?1,0,(SELECT count(*) FROM turn_step_calls WHERE turn=?1),?2,'edit','{}',?3)",
                params![turn, format!("{turn}-{state}"), state],
            )?;
        }
        let wakes = sweep_settled_parked_turns(&db)?;
        assert_eq!(
            wakes,
            vec![crate::step_wake::WakeTurn { run: "r".to_owned(), turn: "settled".to_owned() }]
        );
        drop(db);
        std::fs::remove_dir_all(dir)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generated_file_parser_preserves_parse_errors() -> Result<()> {
        let valid = json!({"messages": [{"text": "{\"content\":\"ok\\n\"}"}]});
        let content = parse_generated_file(&valid).map_err(anyhow::Error::msg)?;
        ensure!(content == "ok\n");

        let invalid_json = json!({"messages": [{"text": "{broken"}]});
        let err = parse_generated_file(&invalid_json)
            .err()
            .context("malformed JSON must fail")?;
        ensure!(err.contains("invalid generated file JSON"), "got: {err}");

        let unknown_field = json!({"messages": [{"text": "{\"content\":\"ok\",\"extra\":1}"}]});
        let err = parse_generated_file(&unknown_field)
            .err()
            .context("unknown field must fail")?;
        ensure!(err.contains("unknown field"), "got: {err}");
        Ok(())
    }
}
