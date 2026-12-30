//! Turn streaming updates, live steering, cancellation, settlement, and crash recovery.
use crate::input_queue::TurnEnd;
use crate::journal_reply::CommandReply;
use crate::set_aside::{self, Row, RowKind};
use crate::turn_actor::{AdapterStarted, ControlBatch, JobPhase};
use crate::turn_facts::PulseUpdate;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::CancelReason;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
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
    settlement_cause::Left,
    turn_facts::{FailureSettlementFact, StoredMessage, StoredText, TurnFacts},
    worker::AdapterOutcome,
};

#[derive(Clone, Copy, Eq, PartialEq)]
pub(crate) enum SteeringPhase {
    Pending,
    Claimed,
    StepPending,
    StepClaimed,
    Delivered,
    Rejected,
    NotDelivered,
    Withdrawn,
    Unknown,
}

impl SteeringPhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Claimed => "claimed",
            Self::StepPending => "step_pending",
            Self::StepClaimed => "step_claimed",
            Self::Delivered => "delivered",
            Self::Rejected => "rejected",
            Self::NotDelivered => "not_delivered",
            Self::Withdrawn => "withdrawn",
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

const MAX_GENERATED_FILE_BYTES: usize = engine_core::limits::GENERATED_FILE_BYTES_MAX;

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
        let parked_children =
            crate::topology::close_descendants_for_turn(&tx, run, id, cause, "parent turn cancelled")?;
        tx.commit()?;
        settle_stopped_parked(db, run, id)?;
        for child in parked_children {
            settle_stopped_parked(db, run, &child)?;
        }
        return Ok(CancelReceipt { id: id.to_owned(), outcome: JobPhase::Cancelled }.into());
    }
    if phase != JobPhase::Running {
        return Ok(CancelReceipt { id: id.to_owned(), outcome: phase }.into());
    }
    crate::turn_lifecycle::stop(&tx, run, id, cause, cause, CancelReason::User)?;
    let parked_children =
        crate::topology::close_descendants_for_turn(&tx, run, id, cause, "parent turn cancelled")?;
    tx.commit()?;
    for child in parked_children {
        settle_stopped_parked(db, run, &child)?;
    }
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
    sender: steering::Author,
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
        let state = crate::step_steering::readback(&tx, run, id, &state)?;
        tx.commit()?;
        return Ok(SteeringReceipt { seq, outcome: state }.into());
    }
    let target = crate::step_steering::target(&tx, run, id)?;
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
    let control = steering::Steering { run, turn: id, operation };
    let cursor = if target.next_step {
        control.queue_for_step(&tx, target.reservation, &target.role, message, sender)?
    } else {
        control.queue(&tx, target.reservation, &target.role, message, sender)?
    };
    tx.commit()?;
    Ok(SteeringReceipt {
        seq: cursor,
        outcome: SteeringPhase::Pending.as_str().to_owned(),
    }
    .into())
}

/// The start fact must name the same role as reservation and settlement.
fn start_reserved_turn(tx: &Transaction, run: &str, id: &str, reservation: i64) -> Result<String> {
    let (digest, role): (String, String) = tx.query_row(
        "SELECT json_extract(e.payload,'$.context_ref.sha256'),t.role
         FROM events e JOIN turns t ON t.run=e.run AND t.id=?3
         WHERE e.run=?1 AND e.seq=?2",
        params![run, reservation, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    crate::turn_lifecycle::start(run, id, &digest)?;
    Ok(role)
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
        let role = start_reserved_turn(&tx, run, id, reservation)?;
        tx.execute(
            "INSERT INTO adapter_groups(run,id,reservation,pgid) VALUES(?,?,?,?)",
            params![run, id, reservation, pgid],
        )?;
        append_explicit(
            &tx,
            run,
            "turn.started",
            reservation,
            json!({"id":id,"role":role,"pgid":pgid}),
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
    let started = start_step_in(&tx, run, id)?;
    tx.commit()?;
    Ok(started)
}

/// Keep the start fact and the documents it selects in the caller's transaction.
/// A first claim after restart must rebuild from this exact snapshot.
pub(crate) fn start_step_in(tx: &Transaction<'_>, run: &str, id: &str) -> Result<StepTurnStarted> {
    let (phase, reservation): (String, i64) = tx.query_row(
        "SELECT phase,seq FROM jobs WHERE run=? AND id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    if phase == JobPhase::Running {
        let role = start_reserved_turn(tx, run, id, reservation)?;
        // SYN-6422: every stepped turn (core, delegate, side) records its agent-set version.
        crate::wakes::policy::turn_version(tx, run, id)?;
        // SYN-6435/6432: the role doc (and a side agent's playbook) this turn reads, by revision.
        let memory_read = crate::turn_context::docs::record(tx, run, id)?;
        crate::profile_agents::applied::record(tx, run, id)?; // lane:probes
        if let Some(read) = memory_read {
            // SYN-6247: the session-start MEMORY.md read, with its path and memory commit.
            append_explicit(
                tx,
                run,
                crate::turn_context::memory_index::MEMORY_READ_KIND,
                reservation,
                &read,
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Turn(id),
                    subject: SubjectId::Turn(id),
                    turn: Some(id),
                    kind_version: 1,
                },
            )?;
        }
        append_explicit(
            tx,
            run,
            "turn.started",
            reservation,
            json!({"id":id,"role":role,"stepped":true}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(id),
                subject: SubjectId::Turn(id),
                turn: Some(id),
                kind_version: 1,
            },
        )?;
    }
    Ok(StepTurnStarted { phase, reservation })
}

/// A completed stepped turn as stored in `turns.result`: the `steps[]` receipt
/// plus the terminal fact cursor.
#[derive(Serialize)]
struct CompletedStepsTurn<'a> {
    #[serde(flatten)]
    receipt: &'a crate::step_receipt::StepsTurnReceipt,
    /// The final step's Shoal response id and model, read like a single-shot receipt.
    turn: &'a str,
    model: &'a str,
    seq: i64,
    /// A stepped `edit_request` turn proposes its generated file exactly like a single-shot one.
    #[serde(flatten)]
    proposal: TurnProposal,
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
        usage: summed_usage(&receipt.steps)?,
        session_reusable: Wire::Absent,
        extra: std::collections::BTreeMap::from([("steps".to_owned(), steps)]),
    })
}

/// One node of a Responses usage object: token counts add across steps; nested
/// details add per key; a flag or an unreported field keeps the first step's value.
#[derive(Deserialize, Serialize)]
#[serde(untagged)]
enum UsageTally {
    Count(u64),
    Nested(std::collections::BTreeMap<String, UsageTally>),
    Flag(bool),
    /// The provider sent `null`: the field was not reported for this step.
    Unreported,
}

impl UsageTally {
    fn add(self, other: Self) -> Self {
        match (self, other) {
            (Self::Count(a), Self::Count(b)) => Self::Count(a.saturating_add(b)),
            (Self::Nested(mut a), Self::Nested(b)) => {
                for (key, value) in b {
                    let merged = match a.remove(&key) {
                        Some(existing) => existing.add(value),
                        None => value,
                    };
                    a.insert(key, merged);
                }
                Self::Nested(a)
            }
            (first, _) => first,
        }
    }
}

fn summed_usage_iter<'a>(
    usages: impl Iterator<Item = &'a crate::provider_receipt::ProviderUsage>,
) -> Result<(crate::provider_receipt::Wire<crate::provider_receipt::ProviderUsage>, usize)> {
    use crate::provider_receipt::Wire;
    let mut total: Option<UsageTally> = None;
    let mut measured = 0_usize;
    for usage in usages {
        let tally: UsageTally =
            serde_json::from_str(canonical(usage)?.get()).context("step_usage_unsummable")?;
        total = Some(match total {
            Some(sum) => sum.add(tally),
            None => tally,
        });
        measured = measured.saturating_add(1);
    }
    let wire = match total {
        Some(sum) => Wire::Value(serde_json::from_str(canonical(&sum)?.get())?),
        None => Wire::Absent,
    };
    Ok((wire, measured))
}

/// The turn's usage: the sum of its steps' usage, so `turn.finished` reports what the
/// whole turn consumed (a one-step turn reports its step's usage unchanged). Absent
/// when no step reported usage.
fn summed_usage(
    steps: &[crate::step_receipt::StepReceipt],
) -> Result<crate::provider_receipt::Wire<crate::provider_receipt::ProviderUsage>> {
    Ok(summed_usage_iter(steps.iter().filter_map(|step| step.usage.as_ref()))?.0)
}

/// Whether the failed attempt itself has a measured receipt in the step aggregate.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum FailedAttemptUsage {
    Unavailable,
    RetainedInCompletedSteps,
}

impl FailedAttemptUsage {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Unavailable => "unavailable",
            Self::RetainedInCompletedSteps => "retained_in_completed_steps",
        }
    }
}

/// Aggregated measured usage and reported charges from stepped-turn steps answered prior to
/// failure. Missing token counts or charges stay `None` (`null`) and are never coerced to zero.
/// An unreceipted failed attempt is excluded and marked explicitly via
/// `unobserved_attempt` and `failed_attempt_usage`.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct CompletedStepUsage {
    pub(crate) step_count: usize,
    pub(crate) steps: Vec<u32>,
    pub(crate) step_sequences: Vec<i64>,
    pub(crate) receipt_ids: Vec<String>,
    pub(crate) response_ids: Vec<String>,
    pub(crate) usage: Option<crate::provider_receipt::ProviderUsage>,
    pub(crate) measured_usage_steps: usize,
    pub(crate) reported_cost_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) reported_cost: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) currency: Option<String>,
    pub(crate) measured_cost_steps: usize,
    pub(crate) unobserved_attempt: bool,
    pub(crate) failed_attempt_usage: FailedAttemptUsage,
}

#[derive(Deserialize)]
struct StoredStepReceipt {
    #[serde(default)]
    shoal_receipt_id: Option<String>,
    #[serde(default)]
    turn: String,
    #[serde(default)]
    usage: Option<crate::provider_receipt::ProviderUsage>,
    #[serde(default)]
    pricing: Option<ReportedPricing>,
    #[serde(default)]
    disposition: Option<crate::step_receipt::StepDisposition>,
}

#[derive(Deserialize)]
struct ReportedPricing {
    #[serde(default)]
    charge: Option<ReportedCharge>,
    #[serde(default)]
    currency: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum ReportedCharge {
    Text(String),
    Number(serde_json::Number),
}

impl ReportedCharge {
    fn parse(&self) -> Option<DecimalAmount> {
        match self {
            Self::Text(text) => DecimalAmount::parse(text),
            Self::Number(number) => DecimalAmount::parse(&number.to_string()),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct DecimalAmount {
    unscaled: u128,
    scale: u32,
}

impl DecimalAmount {
    fn parse(raw: &str) -> Option<Self> {
        let trimmed = raw.trim();
        if trimmed.is_empty() || trimmed.starts_with('-') {
            return None;
        }
        let unsigned = trimmed.strip_prefix('+').unwrap_or(trimmed);
        let (mantissa, exponent) = match unsigned.split_once(['e', 'E']) {
            Some((left, right)) => (left, right.parse::<i32>().ok()?),
            None => (unsigned, 0),
        };
        let (whole, frac) = match mantissa.split_once('.') {
            Some((left, right)) => (left, right),
            None => (mantissa, ""),
        };
        if (whole.is_empty() && frac.is_empty())
            || !whole.bytes().all(|byte| byte.is_ascii_digit())
            || !frac.bytes().all(|byte| byte.is_ascii_digit())
        {
            return None;
        }
        let mut unscaled: u128 = 0;
        for byte in whole.bytes().chain(frac.bytes()) {
            unscaled = unscaled.checked_mul(10)?.checked_add(u128::from(byte - b'0'))?;
        }
        let frac_len = i32::try_from(frac.len()).ok()?;
        let adjusted_scale = frac_len.checked_sub(exponent)?;
        if adjusted_scale >= 0 {
            Some(Self {
                unscaled,
                scale: u32::try_from(adjusted_scale).ok()?,
            })
        } else {
            let shift = u32::try_from(adjusted_scale.checked_neg()?).ok()?;
            let factor = 10_u128.checked_pow(shift)?;
            Some(Self {
                unscaled: unscaled.checked_mul(factor)?,
                scale: 0,
            })
        }
    }

    fn checked_add(self, other: Self) -> Option<Self> {
        if self.scale == other.scale {
            return Some(Self {
                unscaled: self.unscaled.checked_add(other.unscaled)?,
                scale: self.scale,
            });
        }
        let target_scale = self.scale.max(other.scale);
        let left = self.unscaled.checked_mul(10_u128.checked_pow(target_scale - self.scale)?)?;
        let right = other.unscaled.checked_mul(10_u128.checked_pow(target_scale - other.scale)?)?;
        Some(Self {
            unscaled: left.checked_add(right)?,
            scale: target_scale,
        })
    }

    fn format(self) -> String {
        let digits = self.unscaled.to_string();
        if self.scale == 0 {
            return digits;
        }
        let scale = self.scale as usize;
        if digits.len() <= scale {
            format!("0.{}{digits}", "0".repeat(scale - digits.len()))
        } else {
            let split = digits.len() - scale;
            format!("{}.{}", &digits[..split], &digits[split..])
        }
    }
}

enum CurrencyAggregate {
    Unset,
    Single(String),
    Mixed,
}

impl CurrencyAggregate {
    fn observe(&mut self, raw: Option<&str>) {
        let normalized = raw
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(str::to_ascii_uppercase);
        match (&*self, normalized) {
            (Self::Mixed, _) => {}
            (Self::Unset, Some(code)) => *self = Self::Single(code),
            (Self::Unset, None) => *self = Self::Mixed,
            (Self::Single(existing), Some(code)) if *existing == code => {}
            (Self::Single(_), _) => *self = Self::Mixed,
        }
    }
}

fn completed_step_usage(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    observed_failed_response: Option<&str>,
) -> Result<Option<CompletedStepUsage>> {
    use crate::provider_receipt::Wire;
    use crate::turn_steps::StepState;

    let mut statement = tx.prepare(
        "SELECT step, answered_seq, receipt FROM turn_steps
         WHERE run = ?1 AND turn = ?2 AND state IN (?3, ?4) AND receipt IS NOT NULL
         ORDER BY step ASC",
    )?;
    let rows = statement
        .query_map(
            params![run, turn, StepState::Answered.as_str(), StepState::Closed.as_str()],
            |row| Ok((row.get::<_, u32>(0)?, row.get::<_, Option<i64>>(1)?, row.get::<_, String>(2)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if rows.is_empty() {
        ensure!(observed_failed_response.is_none(), "completed_empty_failure_receipt_missing");
        return Ok(None);
    }
    let mut steps = Vec::with_capacity(rows.len());
    let mut step_sequences = Vec::with_capacity(rows.len());
    let mut receipts = Vec::with_capacity(rows.len());
    let mut receipt_ids = Vec::new();
    let mut response_ids = Vec::new();
    let mut cost_total: Option<DecimalAmount> = None;
    let mut cost_invalid = false;
    let mut measured_cost_steps = 0_usize;
    let mut currency = CurrencyAggregate::Unset;
    for (step, answered_seq, raw_receipt) in rows {
        let parsed: StoredStepReceipt =
            serde_json::from_str(&raw_receipt).context("stored_step_receipt_invalid")?;
        steps.push(step);
        if let Some(seq) = answered_seq {
            step_sequences.push(seq);
        }
        if let Some(receipt_id) = parsed.shoal_receipt_id.as_deref().filter(|id| !id.is_empty()) {
            receipt_ids.push(receipt_id.to_owned());
        }
        if !parsed.turn.is_empty() {
            response_ids.push(parsed.turn.clone());
        }
        if let Some(pricing) = parsed.pricing.as_ref()
            && let Some(raw_charge) = pricing.charge.as_ref()
        {
            match raw_charge.parse() {
                Some(amount) => {
                    measured_cost_steps = measured_cost_steps.saturating_add(1);
                    currency.observe(pricing.currency.as_deref());
                    cost_total = match cost_total {
                        Some(existing) => match existing.checked_add(amount) {
                            Some(sum) => Some(sum),
                            None => {
                                cost_invalid = true;
                                None
                            }
                        },
                        None if !cost_invalid => Some(amount),
                        None => None,
                    };
                }
                None => {
                    cost_invalid = true;
                    cost_total = None;
                }
            }
        }
        receipts.push(parsed);
    }
    let (usage_wire, measured_usage_steps) =
        summed_usage_iter(receipts.iter().filter_map(|receipt| receipt.usage.as_ref()))?;
    if let Some(response_id) = observed_failed_response {
        ensure!(
            receipts.last().is_some_and(|receipt| {
                receipt.turn == response_id
                    && receipt.disposition.is_some()
                    && receipt.usage.is_some()
            }),
            "completed_empty_failure_receipt_mismatch"
        );
    }
    let usage = match usage_wire {
        Wire::Value(value) => Some(value),
        Wire::Absent | Wire::Null => None,
    };
    let (reported_cost, reported_cost_usd, currency_code) = match (cost_invalid, cost_total, currency) {
        (false, Some(total), CurrencyAggregate::Single(code)) => {
            let formatted = total.format();
            let usd = if code == "USD" {
                formatted.parse::<f64>().ok().filter(|value| value.is_finite())
            } else {
                None
            };
            (Some(formatted), usd, Some(code))
        }
        _ => (None, None, None),
    };
    Ok(Some(CompletedStepUsage {
        step_count: receipts.len(),
        steps,
        step_sequences,
        receipt_ids,
        response_ids,
        usage,
        measured_usage_steps,
        reported_cost_usd,
        reported_cost,
        currency: currency_code,
        measured_cost_steps,
        unobserved_attempt: observed_failed_response.is_none(),
        failed_attempt_usage: if observed_failed_response.is_some() {
            FailedAttemptUsage::RetainedInCompletedSteps
        } else {
            FailedAttemptUsage::Unavailable
        },
    }))
}

/// Settle a stepped turn that finished: the `Complete` settlement with the
/// `steps[]` receipt as `turns.result`. The final step's messages become the
/// turn's message facts. A turn stopped meanwhile settles as cancelled.
/// The file edit this turn answers (`edit_request` reserved it), with the generated file parsed
/// from the turn's uncompacted receipt. `None` for every turn that is not a selected edit.
fn selected_edit(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    uncompacted: &RawValue,
) -> Result<Option<SelectedEdit>> {
    Ok(tx
        .query_row(
            "SELECT name,digest FROM edit_inputs WHERE run=? AND seq=(SELECT cause FROM turns WHERE run=? AND id=?)",
            params![run, run, id],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        )
        .optional()?
        .map(|(name, before)| SelectedEdit { name, before, generated: parse_generated_file(uncompacted) }))
}

/// A selected edit's target, its prior digest, and the parsed generated file (or why it is invalid).
struct SelectedEdit {
    name: String,
    before: Option<String>,
    generated: std::result::Result<String, String>,
}

fn edit_blob(tx: &Transaction<'_>, run: &str, edit: Option<&SelectedEdit>) -> Result<Option<BlobRef>> {
    match edit {
        Some(SelectedEdit { generated: Ok(content), .. }) => Ok(Some(crate::blobs::put(tx, run, content.as_bytes())?)),
        _ => Ok(None),
    }
}

/// Propose a completed edit turn's generated file, or record why it was refused. Shared by the
/// single-shot and stepped settlements so an `edit_request` behaves the same on either path.
fn propose_selected_edit(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    role: &str,
    terminal: i64,
    edit: Option<SelectedEdit>,
) -> Result<TurnProposal> {
    let Some(SelectedEdit { name, before, generated }) = edit else {
        return Ok(TurnProposal::None);
    };
    // A file that is not there yet has no text of its own.
    let current = crate::extra_folder::read(tx, run, &name).map(|file| file.content).unwrap_or_default();
    let generated = generated.and_then(|content| match crate::hidden_text::in_file(&name, &content, &current) {
        Some(refusal) => Err(refusal.cause),
        None => Ok(content),
    });
    Ok(match generated {
        Ok(content) => {
            let action = if before.is_some() {
                crate::files::Action::Replace
            } else {
                crate::files::Action::Create
            };
            TurnProposal::Proposed(crate::effect_delivery::propose(
                tx,
                run,
                crate::journal::ProposalInput {
                    cause: terminal,
                    origin: crate::effect_delivery::ProposalOrigin::Turn { id, actor: role },
                    action,
                    before,
                    effect: id.to_owned(),
                    name,
                    content,
                },
            )?)
        }
        Err(detail) => {
            crate::file_edit_facts::refuse_generated_file(tx, run, id, terminal, &detail)?;
            TurnProposal::Refused(ProposalRefusal {
                code: ProposalRefusalCode::InvalidGeneratedFile,
                detail,
            })
        }
    })
}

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
    match phase {
        JobPhase::Running => {}
        JobPhase::Stopping => {
            let fault = EngineFault::new(
                "engine",
                Stage::Settlement,
                FaultCode::CancelRequested,
                "operator requested cancellation",
                FaultIds::turn(run, id),
            );
            let (settled, parked_children) = finish_in_tx(
                &tx,
                run,
                id,
                phase,
                seq,
                &provider,
                &role,
                AdapterOutcome::failure(fault),
                StepUsageRead::Required,
            )?;
            tx.commit()?;
            for child in parked_children {
                settle_stopped_parked(db, run, &child)?;
            }
            return Ok(settled);
        }
        JobPhase::AwaitingApproval => {
            anyhow::bail!("turn_parked_awaiting_approval: run={run} turn={id}");
        }
        JobPhase::Complete | JobPhase::Cancelled | JobPhase::Unknown | JobPhase::Refused => {
            let lifecycle = crate::turn_lifecycle::state(&tx, run, id, seq, phase)?;
            lifecycle.advance(&engine_core::lifecycle::TurnChange::Finish {
                outcome: engine_core::lifecycle::TurnOutcome::Completed,
            })?;
            anyhow::bail!("turn_already_settled: run={run} turn={id} phase={}", phase.as_str());
        }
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
    let edit = selected_edit(&tx, run, id, &uncompacted)?;
    let edit_ref = edit_blob(&tx, run, edit.as_ref())?;
    crate::messaging::reject_reply(&tx, run, &role, id, seq, &*uncompacted)?;
    let finished = facts.finish(&lifecycle, Some(&thin), None, false, edit_ref.as_ref(), None)?;
    let terminal = finished.seq;
    let final_text = crate::advice::final_text(&uncompacted);
    let parked_children = crate::topology::turn_settled(&tx, run, &role, id, terminal, crate::topology::AgentStatus::Completed, Left::answer(final_text.as_deref()))?;
    crate::advice::settle(&tx, run, id, terminal, &*uncompacted)?;
    let proposal = propose_selected_edit(&tx, run, id, &role, terminal, edit)?;
    tx.execute(
        "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2",
        params![run, id, JobPhase::Complete.as_str()],
    )?;
    crate::composition::finish_job(&tx, run, id, &role, terminal, &*uncompacted, None)?;
    let last = receipt.steps.last().context("steps_turn_without_steps")?;
    let settled = SettledTurn(canonical(&CompletedStepsTurn {
        receipt,
        turn: &last.turn,
        model: &last.model,
        seq: terminal,
        proposal,
    })?);
    crate::input_queue::turn_finished(&tx, run, id, TurnEnd::Settled)?;
    steering::finish(&tx, run, id, terminal, TurnEnd::Settled)?;
    tx.execute(
        "UPDATE turns SET result=? WHERE run=? AND id=?",
        params![settled.0.get(), run, id],
    )?;
    tx.commit()?;
    for child in parked_children {
        settle_stopped_parked(db, run, &child)?;
    }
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
        // A turn that reads additions at its next step takes the queue's there too.
        let live = !crate::step_steering::admits(&tx, run, id, seq)?;
        if live && let Some(input) = crate::input_queue::claim_steer(&tx, run, id)? {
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

/// Local terminal disposition persisted on settled failure receipts (`turns.result`).
/// Distinct from [`UpstreamAcceptance`], so a terminally failed journal turn never reads `unknown`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum FailedTurnOutcome {
    Cancelled,
    Refused,
    Failed,
}

/// Whether settlement evidence proves the upstream provider accepted the failed attempt.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum UpstreamAcceptance {
    Accepted,
    NotAccepted,
    Unknown,
}

fn classify_upstream_acceptance(fault: &EngineFault, has_partial_receipt: bool) -> UpstreamAcceptance {
    if fault.detail.shoal_response_id.is_some() || has_partial_receipt {
        return UpstreamAcceptance::Accepted;
    }
    if fault.in_doubt {
        return UpstreamAcceptance::Unknown;
    }
    if matches!(fault.detail.stage, Stage::Request | Stage::Admission)
        || fault.detail.code.is_refusal()
        || matches!(
            fault.detail.code,
            FaultCode::AdapterStart
                | FaultCode::AgentToolNotAvailable
                | FaultCode::BadRequest
                | FaultCode::CancelRequested
                | FaultCode::ImageProviderUnsupported
                | FaultCode::ModelNotFound
                | FaultCode::ProviderStartFailed
                | FaultCode::StepBudgetExhausted
        )
        || matches!(
            fault.detail.upstream_status,
            Some(400 | 401 | 402 | 403 | 404 | 409 | 422)
        )
    {
        return UpstreamAcceptance::NotAccepted;
    }
    UpstreamAcceptance::Unknown
}

/// A failed, refused or cancelled turn. `R` is the uncompacted receipt while
/// settlement reads it and the compacted one once it is stored.
#[derive(Serialize)]
pub(crate) struct FailedTurn<'a, R> {
    id: &'a str,
    role: &'a str,
    provider: &'a str,
    outcome: FailedTurnOutcome,
    upstream_acceptance: UpstreamAcceptance,
    reason: FaultCode,
    fault: &'a EngineFault,
    #[serde(flatten)]
    partial_text: PartialText,
    seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    partial_receipt: Option<R>,
    #[serde(skip_serializing_if = "Option::is_none")]
    completed_step_usage: Option<&'a CompletedStepUsage>,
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

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum StepUsageRead {
    /// Fail settlement loudly if `turn_steps` cannot be read.
    Required,
    /// Used solely when restart recovery already recorded `Interrupted::StepCheckFailed`.
    UnavailableIfUnreadable,
}

pub fn finish(
    db: &mut Connection,
    run: &str,
    id: &str,
    outcome: AdapterOutcome,
) -> Result<SettledTurn> {
    finish_inner(db, run, id, outcome, StepUsageRead::Required)
}

fn finish_inner(
    db: &mut Connection,
    run: &str,
    id: &str,
    outcome: AdapterOutcome,
    step_usage_read: StepUsageRead,
) -> Result<SettledTurn> {
    let tx = db.transaction()?;
    let (phase, seq, provider, role): (String, i64, String, String) = tx.query_row(
        "SELECT j.phase,j.seq,j.provider,t.role FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND j.id=?",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    let phase = JobPhase::from_storage(&phase)?;
    ensure!(
        phase != JobPhase::AwaitingApproval,
        "turn_parked_awaiting_approval: run={run} turn={id}"
    );
    let (settled, parked_children) =
        finish_in_tx(&tx, run, id, phase, seq, &provider, &role, outcome, step_usage_read)?;
    tx.commit()?;
    for child in parked_children {
        settle_stopped_parked(db, run, &child)?;
    }
    Ok(settled)
}

#[allow(clippy::too_many_arguments)]
fn finish_in_tx(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    phase: JobPhase,
    seq: i64,
    provider: &str,
    role: &str,
    outcome: AdapterOutcome,
    step_usage_read: StepUsageRead,
) -> Result<(SettledTurn, Vec<String>)> {
    let lifecycle = crate::turn_lifecycle::state(tx, run, id, seq, phase)?;
    crate::provider_approval::close(tx, run, id)?;
    let cancelled = phase == JobPhase::Stopping
        || matches!(&outcome,
        AdapterOutcome::Failed {fault, ..} if matches!(fault.detail.code, FaultCode::Interrupted | FaultCode::CancelRequested | FaultCode::OutputBudgetExceeded | FaultCode::Deadline | FaultCode::DaemonRestarted));
    let facts = TurnFacts {
        tx,
        run,
        turn: id,
        reservation: seq,
        provider,
        role,
    };
    facts.close_open_tools(cancelled)?;

    let (settled, terminal, parked_children) = if phase == JobPhase::Running
        && let AdapterOutcome::Complete(receipt) = outcome
    {
        // Readers below see every message text, so they get the uncompacted receipt.
        let uncompacted = canonical(&receipt)?;
        let edit = selected_edit(tx, run, id, &uncompacted)?;
        let edit_ref = edit_blob(tx, run, edit.as_ref())?;
        crate::messaging::reject_reply(tx, run, role, id, seq, &*uncompacted)?;
        let finished = facts.finish(&lifecycle, Some(&receipt), None, false, edit_ref.as_ref(), None)?;
        let terminal = finished.seq;
        let final_text = crate::advice::final_text(&uncompacted);
        let parked_children = crate::topology::turn_settled(
            tx,
            run,
            role,
            id,
            terminal,
            crate::topology::AgentStatus::Completed,
            Left::answer(final_text.as_deref()),
        )?;
        crate::advice::settle(tx, run, id, terminal, &*uncompacted)?;
        let proposal = propose_selected_edit(tx, run, id, role, terminal, edit)?;
        tx.execute(
            "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2",
            params![run, id, JobPhase::Complete.as_str()],
        )?;
        crate::composition::finish_job(tx, run, id, role, terminal, &*uncompacted, None)?;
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
            parked_children,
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
        let revoked_plugin = if phase != JobPhase::Stopping
            && fault.detail.code == FaultCode::CancelRequested
        {
            crate::plugin_revocation::turn_revoked(tx, run, id)?
        } else {
            None
        };
        if let Some(package) = &revoked_plugin {
            fault.detail.cause = format!("owner revoked access of plugin {package}");
        }
        let code = fault.detail.code;
        let partial_text: String = partial_receipt
            .iter()
            .flat_map(|receipt| receipt.messages())
            .map(|message| message.text.as_str())
            .collect();
        let uncompacted = partial_receipt.as_ref().map(canonical).transpose()?;
        if let Some(receipt) = &uncompacted {
            crate::messaging::reject_reply(tx, run, role, id, seq, &**receipt)?;
        }
        let upstream_acceptance = classify_upstream_acceptance(&fault, partial_receipt.is_some());
        if upstream_acceptance == UpstreamAcceptance::Unknown {
            fault.in_doubt = true;
        }
        let observed_failed_response = if matches!(
            code,
            FaultCode::EmptyStepOutputRecoveryExhausted | FaultCode::OutputLimitReached
        ) {
            Some(fault.detail.shoal_response_id.as_deref().context("completed_empty_failure_identity_missing")?)
        } else {
            None
        };
        let step_usage = match step_usage_read {
            StepUsageRead::Required => completed_step_usage(tx, run, id, observed_failed_response)?,
            StepUsageRead::UnavailableIfUnreadable => match completed_step_usage(tx, run, id, observed_failed_response) {
                Ok(usage) => usage,
                Err(_) => None,
            },
        };
        let finished = facts.finish(
            &lifecycle,
            partial_receipt.as_ref(),
            Some(&fault),
            cancelled,
            None,
            Some(FailureSettlementFact {
                upstream_acceptance,
                completed_step_usage: step_usage.as_ref(),
            }),
        )?;
        let terminal = finished.seq;
        // Retain the existing closed `JobPhase` storage contract while recording the exact
        // local terminal disposition (`failed` vs `refused` vs `cancelled`) on `FailedTurn`.
        let job_phase = if cancelled {
            JobPhase::Cancelled
        } else if code.is_refusal() {
            JobPhase::Refused
        } else {
            JobPhase::Unknown
        };
        let outcome = if cancelled {
            FailedTurnOutcome::Cancelled
        } else if code.is_refusal() {
            FailedTurnOutcome::Refused
        } else {
            FailedTurnOutcome::Failed
        };
        let node_outcome = if cancelled || code == FaultCode::DaemonRestarted {
            crate::topology::AgentStatus::Shutdown
        } else {
            crate::topology::AgentStatus::Errored
        };
        let left = Left::Unfinished { said: &partial_text, fault: Some(&fault) };
        let parked_children = crate::topology::turn_settled(tx, run, role, id, terminal, node_outcome, left)?;
        crate::advice::fail(tx, run, id, terminal, &fault)?;
        if code.pauses_provider() {
            let pause = append_explicit(
                tx,
                run,
                PROVIDER_PAUSED,
                terminal,
                json!({"provider": provider, "reason": code}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Turn(id),
                    subject: SubjectId::Provider(provider),
                    turn: Some(id),
                    kind_version: 1,
                },
            )?;
            tx.execute(
                "INSERT OR REPLACE INTO provider_pauses VALUES(?,?,?)",
                params![run, provider, pause],
            )?;
            crate::input_queue::pause::wait_out(tx, run, id)?;
        }
        tx.execute(
            "UPDATE jobs SET phase=? WHERE run=? AND id=?",
            params![job_phase.as_str(), run, id],
        )?;
        // Deny any still-open step approval cards (`proposed`, `approved`, `claimed`) owned
        // by this turn so cancelled or failed stepped turns never leave live approval cards.
        deny_open_step_approvals(tx, run, id, terminal, id, revoked_plugin.as_deref())?;
        let read = FailedTurn {
            id,
            role,
            provider,
            outcome,
            upstream_acceptance,
            reason: code,
            fault: &fault,
            partial_text: PartialText::Inline(partial_text),
            seq: terminal,
            partial_receipt: uncompacted.as_deref(),
            completed_step_usage: step_usage.as_ref(),
        };
        crate::composition::finish_job(
            tx,
            run,
            id,
            role,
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
            upstream_acceptance: read.upstream_acceptance,
            reason: read.reason,
            fault: read.fault,
            seq: read.seq,
            completed_step_usage: read.completed_step_usage,
        };
        (
            SettledTurn(canonical(&TurnResult::Failed(failed))?),
            terminal,
            parked_children,
        )
    };
    let end = if phase == JobPhase::Stopping {
        TurnEnd::Cancelled
    } else {
        TurnEnd::Settled
    };
    crate::input_queue::turn_finished(tx, run, id, end)?;
    steering::finish(tx, run, id, terminal, end)?;
    tx.execute(
        "UPDATE turns SET result=? WHERE run=? AND id=?",
        params![settled.0.get(), run, id],
    )?;
    Ok((settled, parked_children))
}

/// Deny every still-open approval card (`proposed`, `approved`, `claimed`) owned by
/// `turn` inside `tx`. Sibling effects already `dispatching`/`in_doubt`/settled are left alone.
fn deny_open_step_approvals(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    cause: i64,
    operation: &str,
    revoked_plugin: Option<&str>,
) -> Result<()> {
    let effects = tx
        .prepare(
            "SELECT c.effect_id FROM turn_step_calls c JOIN effects e ON e.run=c.run AND e.id=c.effect_id
             WHERE c.run=?1 AND c.turn=?2 AND c.state=?3 AND c.effect_id IS NOT NULL
               AND e.phase IN (?4,?5,?6) ORDER BY c.step,c.ordinal",
        )?
        .query_map(
            params![
                run,
                turn,
                crate::turn_steps::CallState::AwaitingApproval.as_str(),
                engine_core::lifecycle::EffectPhase::Proposed.as_str(),
                engine_core::lifecycle::EffectPhase::Approved.as_str(),
                engine_core::lifecycle::EffectPhase::Claimed.as_str()
            ],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for effect in effects {
        match revoked_plugin {
            Some(package) => crate::effect_delivery::deny_for_plugin_revoke(
                tx, run, &effect, cause, operation, package,
            )?,
            None => crate::effect_delivery::deny_for_run_cancel(
                tx, run, &effect, cause, operation,
            )?,
        }
    }
    Ok(())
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
    deny_open_step_approvals(tx, run, turn, cancellation, operation, None)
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

/// What restart recovery does with one interrupted turn.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Interrupted {
    /// A running Inkling turn the step loop owns, or a reserved and claimed one
    /// killed before its first step was saved, whose input rebuilds: park it for
    /// the node waker, which resumes it from the journal (TEMPER_TOOL_LOOP.md §1).
    Resume,
    /// A stop committed before the restart, a non-Inkling provider, an
    /// adapter-stream (not stepped) turn, or a never-stepped turn whose input no
    /// longer rebuilds: settle it `cancelled / daemon_restarted`.
    Cancel,
    /// A stepped turn whose input no longer rebuilds: settle it with a typed
    /// fault naming the rebuild refusal.
    InputGone(String),
    /// The query that decides whether the turn ever stepped failed: settle it
    /// with a fault naming that failure, not a rebuild refusal.
    StepCheckFailed(String),
}

/// Whether an interrupted Inkling turn ever reached the step loop or an adapter.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StepHistory {
    /// It started stepped (`turn.started` with `stepped:true`) or journaled a step.
    Stepped,
    /// An adapter process group started it (`adapter_groups` row): adapter-stream.
    AdapterStream,
    /// Reserved and claimed, then killed before its first step was saved.
    NeverStarted,
}

fn classify_interrupted(db: &Connection, run: &str, id: &str, phase: &str, provider: &str) -> Interrupted {
    let is_stepped = crate::roles::DispatchProvider::from_assignment(provider)
        .is_ok_and(crate::roles::DispatchProvider::is_stepped);
    if phase != JobPhase::Running.as_str() || !is_stepped {
        return Interrupted::Cancel;
    }
    let history = match step_history(db, run, id) {
        Ok(history) => history,
        Err(error) => return Interrupted::StepCheckFailed(format!("{error:#}")),
    };
    if history == StepHistory::AdapterStream {
        return Interrupted::Cancel;
    }
    match (crate::step_surface::rebuild_step_turn(db, run, id), history) {
        (Ok(_), _) => Interrupted::Resume,
        // A turn that never stepped keeps today's plain restart cancel.
        (Err(_), StepHistory::NeverStarted) => Interrupted::Cancel,
        (Err(error), _) => Interrupted::InputGone(format!("{error:#}")),
    }
}

/// How far an interrupted turn got: stepped, adapter-stream, or never started.
fn step_history(db: &Connection, run: &str, id: &str) -> Result<StepHistory> {
    let (stepped, adapter): (bool, bool) = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=?1 AND turn=?2)
             OR EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind='turn.started'
                       AND json_extract(payload,'$.id')=?2 AND json_extract(payload,'$.stepped')=1),
                EXISTS(SELECT 1 FROM adapter_groups WHERE run=?1 AND id=?2)",
        params![run, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    Ok(match (stepped, adapter) {
        (true, _) => StepHistory::Stepped,
        (false, true) => StepHistory::AdapterStream,
        (false, false) => StepHistory::NeverStarted,
    })
}

/// A saved step also proves the turn started. Attaching new documents to
/// a journal with steps but no start marker would change its request prefix.
pub(crate) fn needs_step_start(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(step_history(db, run, id)? == StepHistory::NeverStarted)
}

/// Settle every turn a restart interrupted, except running Inkling turns that
/// stepped or never started (reserved and claimed, killed before their first
/// step was saved) and whose input rebuilds: those are parked (`awaiting_approval`, compare-and-set on `running`)
/// so [`sweep_settled_parked_turns`] wakes them and `step_settle::resume_step_turn`
/// re-sends an unanswered step under its journaled idempotency key and settles
/// answered calls without re-requesting them. A connected tool that was at its host is settled as in
/// doubt first (`mcp_bridge::lost`), so the resume does not run it twice. A step turn already parked on
/// approval is not interrupted: it stays parked for its wake.
pub fn recover(db: &mut Connection) -> Result<()> {
    let jobs = db
        .prepare("SELECT run,id,phase,provider FROM jobs WHERE phase IN (?1,?2)")?
        .query_map(
            params![JobPhase::Running.as_str(), JobPhase::Stopping.as_str()],
            |row| Ok([row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?]),
        )?
        .collect::<Result<Vec<[String; 4]>, _>>()?;
    for [run, id, phase, provider] in jobs {
        let row = Row::new(RowKind::InterruptedTurn, &run, &id);
        set_aside::guard_startup(db, row, |db| settle_interrupted(db, &run, &id, &phase, &provider))?;
    }
    Ok(())
}

fn settle_interrupted(db: &mut Connection, run: &str, id: &str, phase: &str, provider: &str) -> Result<()> {
    let (code, cause, step_usage_read) = match classify_interrupted(db, run, id, phase, provider) {
        Interrupted::Resume => {
            let tx = db.transaction()?;
            crate::mcp_bridge::lost::settle_interrupted(&tx, run, id)?;
            tx.execute(
                "UPDATE jobs SET phase=?3 WHERE run=?1 AND id=?2 AND phase=?4",
                params![run, id, JobPhase::AwaitingApproval.as_str(), JobPhase::Running.as_str()],
            )?;
            tx.commit()?;
            return Ok(());
        }
        Interrupted::Cancel => (
            FaultCode::DaemonRestarted,
            "daemon restarted before adapter settlement".to_owned(),
            StepUsageRead::Required,
        ),
        Interrupted::InputGone(refusal) => (
            FaultCode::DaemonRestarted,
            format!("daemon restarted and the stepped turn's input no longer rebuilds: {refusal}"),
            StepUsageRead::Required,
        ),
        Interrupted::StepCheckFailed(failure) => (
            FaultCode::DaemonRestarted,
            format!("daemon restarted and whether the turn ever stepped could not be read: {failure}"),
            StepUsageRead::UnavailableIfUnreadable,
        ),
    };
    let fault = EngineFault::new("engine", Stage::Settlement, code, cause, FaultIds::turn(run, id));
    finish_inner(db, run, id, AdapterOutcome::failure(fault), step_usage_read).map(|_| ())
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

#[cfg(test)]
mod stepped_usage_tests {
    use super::*;
    use crate::step_receipt::{StepReceipt, tests::wire};

    #[derive(Deserialize)]
    struct Usage {
        input_tokens: u64,
        output_tokens: u64,
        total_tokens: u64,
    }

    #[test]
    fn a_stepped_turn_reports_the_sum_of_its_steps_usage() -> Result<()> {
        let steps: Vec<StepReceipt> = (0..3)
            .map(|step| serde_json::from_str(&wire(step, "", "ok")))
            .collect::<serde_json::Result<_>>()?;
        let crate::provider_receipt::Wire::Value(usage) = summed_usage(&steps)? else {
            anyhow::bail!("usage absent");
        };
        let usage: Usage = serde_json::from_str(canonical(&usage)?.get())?;
        assert_eq!((usage.input_tokens, usage.output_tokens, usage.total_tokens), (60, 15, 75));
        assert!(matches!(summed_usage(&steps[..0])?, crate::provider_receipt::Wire::Absent));
        Ok(())
    }

    #[derive(Deserialize)]
    struct SettledFaultWire {
        in_doubt: bool,
    }

    #[derive(Deserialize)]
    struct CompletedStepUsageWire {
        step_count: usize,
        steps: Vec<u32>,
        step_sequences: Vec<i64>,
        receipt_ids: Vec<String>,
        response_ids: Vec<String>,
        usage: Option<Usage>,
        measured_usage_steps: usize,
        reported_cost_usd: Option<f64>,
        reported_cost: Option<String>,
        currency: Option<String>,
        measured_cost_steps: usize,
        unobserved_attempt: bool,
        failed_attempt_usage: FailedAttemptUsage,
    }

    #[derive(Deserialize)]
    struct FailedResultWire {
        outcome: FailedTurnOutcome,
        upstream_acceptance: UpstreamAcceptance,
        fault: SettledFaultWire,
        completed_step_usage: Option<CompletedStepUsageWire>,
    }

    #[derive(Deserialize)]
    struct TurnFinishedOutcomeWire {
        kind: String,
    }

    #[derive(Deserialize)]
    struct TurnFinishedWire {
        outcome: TurnFinishedOutcomeWire,
        upstream_acceptance: UpstreamAcceptance,
        fault: SettledFaultWire,
        completed_step_usage: Option<CompletedStepUsageWire>,
    }

    fn open_turn_fixture(run: &str, turn: &str) -> Result<(Connection, std::path::PathBuf)> {
        let dir = std::env::temp_dir().join(format!(
            "turn-settlement-r3-{}-{}-{}",
            turn,
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
        db.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,1,'input.received',0,'{}')",
            [run],
        )?;
        db.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,2,'turn.reserved',1,'{\"context_ref\":{\"sha256\":\"abc\"}}')",
            [run],
        )?;
        db.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?1,?2,2,'rev','inkling-2-mini',?3)",
            params![run, turn, JobPhase::Running.as_str()],
        )?;
        db.execute(
            "INSERT INTO turns(run,id,role,cause,result) VALUES(?1,?2,'core',1,NULL)",
            params![run, turn],
        )?;
        Ok((db, dir))
    }

    fn insert_closed_step(
        db: &Connection,
        run: &str,
        turn: &str,
        step: u32,
        answered_seq: i64,
        receipt: &str,
    ) -> Result<()> {
        db.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq,receipt,messages)
             VALUES(?1,?2,?3,'dig',?4,?5,?6,?7,?8,'[]')",
            params![
                run,
                turn,
                step,
                format!("key-{step}"),
                crate::turn_steps::StepState::Closed.as_str(),
                answered_seq - 1,
                answered_seq,
                receipt,
            ],
        )?;
        Ok(())
    }

    fn read_settled(db: &Connection, run: &str, turn: &str) -> Result<(FailedResultWire, TurnFinishedWire)> {
        let result_raw: String = db.query_row(
            "SELECT result FROM turns WHERE run=?1 AND id=?2",
            params![run, turn],
            |row| row.get(0),
        )?;
        let finished_raw: String = db.query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='turn.finished' ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )?;
        Ok((serde_json::from_str(&result_raw)?, serde_json::from_str(&finished_raw)?))
    }

    #[test]
    fn http_502_and_truncated_sse_settle_as_failed_with_separate_upstream_acceptance() -> Result<()> {
        let (mut db, dir) = open_turn_fixture("r-502", "t-502")?;
        let mut fault_502 = EngineFault::new(
            "inkling-2-mini",
            Stage::Provider,
            FaultCode::HttpConnectionFailed,
            "step_fault: upstream_timeout",
            FaultIds::turn("r-502", "t-502"),
        );
        fault_502.detail.upstream_status = Some(502);
        finish(&mut db, "r-502", "t-502", AdapterOutcome::failure(fault_502))?;
        let (result, finished) = read_settled(&db, "r-502", "t-502")?;
        assert_eq!(finished.outcome.kind, "failed");
        assert_eq!(result.outcome, FailedTurnOutcome::Failed);
        assert_eq!(result.upstream_acceptance, UpstreamAcceptance::Unknown);
        assert_eq!(finished.upstream_acceptance, UpstreamAcceptance::Unknown);
        assert!(result.fault.in_doubt && finished.fault.in_doubt);
        assert!(result.completed_step_usage.is_none() && finished.completed_step_usage.is_none());
        drop(db);
        std::fs::remove_dir_all(dir)?;

        let (mut db, dir) = open_turn_fixture("r-sse-id", "t-sse-id")?;
        let mut fault_accepted = EngineFault::new(
            "inkling-2-mini",
            Stage::Provider,
            FaultCode::Incomplete,
            "step_fault: incomplete_stream",
            FaultIds::turn("r-sse-id", "t-sse-id"),
        );
        fault_accepted.detail.shoal_response_id = Some("resp_trunc".to_owned());
        finish(&mut db, "r-sse-id", "t-sse-id", AdapterOutcome::failure(fault_accepted))?;
        let (result, finished) = read_settled(&db, "r-sse-id", "t-sse-id")?;
        assert_eq!(result.outcome, FailedTurnOutcome::Failed);
        assert_eq!(result.upstream_acceptance, UpstreamAcceptance::Accepted);
        assert_eq!(finished.upstream_acceptance, UpstreamAcceptance::Accepted);
        assert!(!result.fault.in_doubt);
        drop(db);
        std::fs::remove_dir_all(dir)?;

        let (mut db, dir) = open_turn_fixture("r-sse-no-id", "t-sse-no-id")?;
        let fault_unknown = EngineFault::new(
            "inkling-2-mini",
            Stage::Provider,
            FaultCode::Incomplete,
            "step_fault: incomplete_stream",
            FaultIds::turn("r-sse-no-id", "t-sse-no-id"),
        );
        finish(&mut db, "r-sse-no-id", "t-sse-no-id", AdapterOutcome::failure(fault_unknown))?;
        let (result, _) = read_settled(&db, "r-sse-no-id", "t-sse-no-id")?;
        assert_eq!(result.outcome, FailedTurnOutcome::Failed);
        assert_eq!(result.upstream_acceptance, UpstreamAcceptance::Unknown);
        assert!(result.fault.in_doubt);
        drop(db);
        std::fs::remove_dir_all(dir)?;

        let (mut db, dir) = open_turn_fixture("r-quota", "t-quota")?;
        let mut fault_refusal = EngineFault::new(
            "inkling-2-mini",
            Stage::Provider,
            FaultCode::Quota,
            "step_fault: shoal_allowance_exhausted",
            FaultIds::turn("r-quota", "t-quota"),
        );
        fault_refusal.detail.upstream_status = Some(402);
        finish(&mut db, "r-quota", "t-quota", AdapterOutcome::failure(fault_refusal))?;
        let (result, _) = read_settled(&db, "r-quota", "t-quota")?;
        assert_eq!(result.outcome, FailedTurnOutcome::Refused);
        assert_eq!(result.upstream_acceptance, UpstreamAcceptance::NotAccepted);
        assert!(!result.fault.in_doubt);
        drop(db);
        std::fs::remove_dir_all(dir)?;
        Ok(())
    }

    #[test]
    fn completed_empty_exhaustion_settles_failed_with_both_measured_receipts() -> Result<()> {
        let run = "completed-empty-accounting";
        let turn = "turn-completed-empty";
        let (mut db, dir) = open_turn_fixture(run, turn)?;
        for (step, id) in [(0, "resp_first"), (1, "resp_second")] {
            let receipt = format!(
                r#"{{"turn":"{id}","shoal_receipt_id":"rcpt_{step}","disposition":"completed_empty","usage":{{"input_tokens":20,"output_tokens":1,"total_tokens":21,"output_tokens_details":{{"reasoning_tokens":1}}}},"pricing":{{"charge":"0.25","currency":"USD"}}}}"#
            );
            insert_closed_step(&db, run, turn, step, 11 + i64::from(step) * 2, &receipt)?;
        }
        let mut fault = EngineFault::new(
            "temper", Stage::Provider, FaultCode::EmptyStepOutputRecoveryExhausted,
            "completed empty again", FaultIds::turn(run, turn),
        );
        fault.detail.shoal_response_id = Some("resp_second".to_owned());
        finish(&mut db, run, turn, AdapterOutcome::failure(fault))?;
        let (result, finished) = read_settled(&db, run, turn)?;
        ensure!(result.outcome == FailedTurnOutcome::Failed && finished.outcome.kind == "failed");
        ensure!(result.upstream_acceptance == UpstreamAcceptance::Accepted);
        ensure!(finished.upstream_acceptance == UpstreamAcceptance::Accepted);
        ensure!(!result.fault.in_doubt);
        for summary in [result.completed_step_usage, finished.completed_step_usage] {
            let summary = summary.context("completed_empty_usage_missing")?;
            ensure!(summary.step_count == 2 && summary.measured_usage_steps == 2);
            ensure!(summary.response_ids == ["resp_first", "resp_second"]);
            ensure!(summary.usage.context("usage_missing")?.total_tokens == 42);
            ensure!(summary.measured_cost_steps == 2 && summary.reported_cost.as_deref() == Some("0.50"));
            ensure!(!summary.unobserved_attempt && summary.failed_attempt_usage == FailedAttemptUsage::RetainedInCompletedSteps);
        }
        drop(db);
        std::fs::remove_dir_all(dir)?;
        Ok(())
    }

    #[test]
    fn failed_turn_carries_completed_step_usage_distinguishing_charge_zero_and_absent() -> Result<()> {
        let cases: [(&str, &str, &str, Option<u64>, Option<f64>, Option<&str>, usize); 5] = [
            (
                "measured",
                r#"{"input_tokens":120,"output_tokens":7,"total_tokens":127}"#,
                r#"{"charge":"0.000012","currency":"USD","status":"final"}"#,
                Some(127),
                Some(0.000012),
                Some("0.000012"),
                1,
            ),
            (
                "explicit-zero",
                r#"{"input_tokens":40,"output_tokens":0,"total_tokens":40}"#,
                r#"{"charge":"0.0","currency":"USD","status":"final"}"#,
                Some(40),
                Some(0.0),
                Some("0.0"),
                1,
            ),
            (
                "explicit-zero-int-str",
                r#"{"input_tokens":40,"output_tokens":0,"total_tokens":40}"#,
                r#"{"charge":"0","currency":"USD","status":"final"}"#,
                Some(40),
                Some(0.0),
                Some("0"),
                1,
            ),
            (
                "explicit-zero-num",
                r#"{"input_tokens":40,"output_tokens":0,"total_tokens":40}"#,
                r#"{"charge":0.0,"currency":"USD","status":"final"}"#,
                Some(40),
                Some(0.0),
                Some("0.0"),
                1,
            ),
            (
                "absent",
                "null",
                "null",
                None,
                None,
                None,
                0,
            ),
        ];
        for (name, usage_json, pricing_json, expected_tokens, expected_usd, expected_exact, expected_cost_steps) in cases {
            let run = format!("r-{name}");
            let turn = format!("t-{name}");
            let (mut db, dir) = open_turn_fixture(&run, &turn)?;
            let receipt = format!(
                r#"{{"shoal_receipt_id":"rcpt_{name}_0","turn":"resp_{name}_0","usage":{usage_json},"pricing":{pricing_json}}}"#
            );
            insert_closed_step(&db, &run, &turn, 0, 11, &receipt)?;
            db.execute(
                "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                 VALUES(?1,?2,1,'dig-1','key-1',?3,12)",
                params![run, turn, crate::turn_steps::StepState::Requested.as_str()],
            )?;
            db.execute("INSERT INTO step_sends VALUES(?1,'key-1',3,0)", [&run])?;
            let mut fault = EngineFault::new(
                "inkling-2-mini",
                Stage::Provider,
                FaultCode::HttpConnectionFailed,
                "step_fault: upstream_timeout",
                FaultIds::turn(&run, &turn),
            );
            fault.detail.upstream_status = Some(502);
            finish(&mut db, &run, &turn, AdapterOutcome::failure(fault))?;
            let repeated: Option<i64> = db.query_row(
                "SELECT json_extract(payload,'$.repeated_calls') FROM events WHERE run=?1 AND kind='turn.finished'",
                [&run], |row| row.get(0),
            )?;
            assert_eq!(repeated, Some(2), "{name}");
            let (result, finished) = read_settled(&db, &run, &turn)?;
            for summary in [
                result.completed_step_usage.as_ref().context("missing result completed_step_usage")?,
                finished.completed_step_usage.as_ref().context("missing turn.finished completed_step_usage")?,
            ] {
                assert_eq!(summary.step_count, 1, "{name}");
                assert_eq!(summary.steps, vec![0], "{name}");
                assert_eq!(summary.step_sequences, vec![11], "{name}");
                assert_eq!(summary.receipt_ids, vec![format!("rcpt_{name}_0")], "{name}");
                assert_eq!(summary.response_ids, vec![format!("resp_{name}_0")], "{name}");
                assert_eq!(summary.usage.as_ref().map(|u| u.total_tokens), expected_tokens, "{name}");
                assert_eq!(summary.measured_usage_steps, usize::from(expected_tokens.is_some()), "{name}");
                assert_eq!(summary.reported_cost_usd, expected_usd, "{name}");
                assert_eq!(summary.reported_cost.as_deref(), expected_exact, "{name}");
                assert_eq!(summary.currency.as_deref(), expected_usd.map(|_| "USD"), "{name}");
        assert_eq!(summary.measured_cost_steps, expected_cost_steps, "{name}");
                assert!(summary.unobserved_attempt, "{name}");
                assert_eq!(summary.failed_attempt_usage, FailedAttemptUsage::Unavailable, "{name}");
            }
            drop(db);
            std::fs::remove_dir_all(dir)?;
        }
        Ok(())
    }

    #[test]
    fn failed_stepped_turn_denies_open_approvals_and_leaves_dispatching_alone() -> Result<()> {
        let run = "r-fail-deny";
        let turn = "t-fail-deny";
        let (mut db, dir) = open_turn_fixture(run, turn)?;
        db.execute("INSERT OR IGNORE INTO run_state(run,phase) VALUES(?1,'active')", [run])?;
        {
            let tx = db.transaction()?;
            for (effect, name) in [("eff-open", "notes/open.txt"), ("eff-disp", "notes/disp.txt")] {
                crate::effect_delivery::propose(
                    &tx,
                    run,
                    crate::journal::ProposalInput {
                        cause: 2,
                        origin: crate::effect_delivery::ProposalOrigin::Turn { id: turn, actor: "core" },
                        action: crate::files::Action::Create,
                        before: None,
                        effect: effect.to_owned(),
                        name: name.to_owned(),
                        content: "hello".to_owned(),
                    },
                )?;
            }
            tx.execute(
                "UPDATE effects SET phase=?1 WHERE run=?2 AND id='eff-disp'",
                params![engine_core::lifecycle::EffectPhase::Dispatching.as_str(), run],
            )?;
            tx.execute(
                "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq,receipt,messages)
                 VALUES(?1,?2,0,'dig','key-0',?3,2,3,NULL,'[]')",
                params![run, turn, crate::turn_steps::StepState::Answered.as_str()],
            )?;
            for (ordinal, call_id, effect) in [(0, "c-open", "eff-open"), (1, "c-disp", "eff-disp")] {
                tx.execute(
                    "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id,output)
                     VALUES(?1,?2,0,?3,?4,'create_file','{}',?5,?6,NULL)",
                    params![run, turn, ordinal, call_id, crate::turn_steps::CallState::AwaitingApproval.as_str(), effect],
                )?;
            }
            tx.commit()?;
        }
        let fault = EngineFault::new(
            "inkling-2-mini",
            Stage::Provider,
            FaultCode::HttpConnectionFailed,
            "step_fault: upstream_timeout",
            FaultIds::turn(run, turn),
        );
        finish(&mut db, run, turn, AdapterOutcome::failure(fault))?;
        let phase_of = |effect: &str| -> Result<String> {
            Ok(db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", params![run, effect], |r| r.get(0))?)
        };
        assert_eq!(phase_of("eff-open")?, engine_core::lifecycle::EffectPhase::Denied.as_str());
        assert_eq!(phase_of("eff-disp")?, engine_core::lifecycle::EffectPhase::Dispatching.as_str());
        let open_state: String = db.query_row(
            "SELECT state FROM turn_step_calls WHERE run=?1 AND turn=?2 AND effect_id='eff-open'",
            params![run, turn],
            |r| r.get(0),
        )?;
        assert_eq!(open_state, crate::turn_steps::CallState::Settled.as_str());
        drop(db);
        std::fs::remove_dir_all(dir)?;
        Ok(())
    }

    #[test]
    fn direct_settlement_rejects_awaiting_approval_and_finish_steps_handles_stopping() -> Result<()> {
        let run = "r-temper-004";
        let turn = "t-parked";
        let (mut db, dir) = open_turn_fixture(run, turn)?;
        db.execute(
            "UPDATE jobs SET phase=?1 WHERE run=?2 AND id=?3",
            params![JobPhase::AwaitingApproval.as_str(), run, turn],
        )?;
        let step: StepReceipt = serde_json::from_str(&wire(0, "", "done"))?;
        let steps_receipt = crate::step_receipt::StepsTurnReceipt {
            provider: crate::roles::DispatchProvider::Inkling,
            thread: None,
            steps: vec![step],
            messages: vec![],
        };
        let fault = EngineFault::new(
            "engine",
            Stage::Settlement,
            FaultCode::AdapterTransport,
            "unexpected direct settlement",
            FaultIds::turn(run, turn),
        );
        let finish_err = finish(&mut db, run, turn, AdapterOutcome::failure(fault))
            .err()
            .context("finish must reject AwaitingApproval")?;
        assert!(format!("{finish_err:#}").contains("turn_parked_awaiting_approval"), "{finish_err:#}");

        let steps_err = finish_steps(&mut db, run, turn, &steps_receipt)
            .err()
            .context("finish_steps must reject AwaitingApproval")?;
        assert!(format!("{steps_err:#}").contains("turn_parked_awaiting_approval"), "{steps_err:#}");

        let (stored_phase, stored_result): (String, Option<String>) = db.query_row(
            "SELECT j.phase, t.result FROM jobs j JOIN turns t USING(run,id) WHERE j.run=?1 AND j.id=?2",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        assert_eq!(stored_phase, JobPhase::AwaitingApproval.as_str());
        assert!(stored_result.is_none());

        // Transitioning via `turn_lifecycle::stop` -> `Stopping` lets `finish_steps` settle cleanly as Cancelled.
        {
            let tx = db.transaction()?;
            crate::turn_lifecycle::stop(&tx, run, turn, 2, 2, CancelReason::User)?;
            tx.commit()?;
        }
        finish_steps(&mut db, run, turn, &steps_receipt)?;
        let (final_phase,): (String,) = db.query_row(
            "SELECT phase FROM jobs WHERE run=?1 AND id=?2",
            params![run, turn],
            |row| Ok((row.get(0)?,)),
        )?;
        assert_eq!(final_phase, JobPhase::Cancelled.as_str());
        let (result, finished) = read_settled(&db, run, turn)?;
        assert_eq!(result.outcome, FailedTurnOutcome::Cancelled);
        assert_eq!(finished.outcome.kind, "cancelled");

        drop(db);
        std::fs::remove_dir_all(dir)?;
        Ok(())
    }
}
