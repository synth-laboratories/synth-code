//! Native Advisor review outcomes backed by the same transaction as the recipient inbox.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::domain_refusal::DomainRefusalCode;
use crate::effect_refusal::EffectRefusal;
use crate::figures::{Checked, Stated};
use crate::journal::append_explicit;
use crate::review_standing::NEWER_RESULT;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
pub(crate) use crate::surface::paired::ReviewDisposition;
#[path = "review_handoff_verify.rs"]
mod verify;

use crate::surface::paired::PAIRED_EVIDENCE_KIND;
pub(crate) use verify::{is_paired_review_current, newer_result};
#[cfg(test)]
use verify::record_exists;
use verify::{EvidenceOutcome, validate_scope_bindings, verify_evidence_ref, verify_paired_world_ref};
use crate::tool_registry::{
    StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with,
};
use crate::wakes::WAKE_FIRED;

pub(crate) const FINISHED: &str = "advisor.review.finished";
pub(crate) const INCOMPLETE: &str = "advisor.review.incomplete";
const MAX_EVIDENCE: usize = 16;
const MAX_ACTION_BYTES: usize = 1024;
const MAX_MESSAGE_BYTES: usize = 2048;
const MAX_REASON_BYTES: usize = 512;
const MAX_LOCATOR_BYTES: usize = 128;
const STATE_FACT_KIND: &str = "state";

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Outcome {
    Recommend,
    NoChange,
    Abstain,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum DecisionAdvice {
    Advance,
    Hold,
    NeedsEvidence,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct EvidenceRef {
    seq: i64,
    source: String,
    record: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PairedWorldRef {
    source: String,
    seq: i64,
    world: String,
    seed_rollout: String,
    champion_rollout: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ConfidenceIntervalArg {
    low: f64,
    high: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    mean: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pairs: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    method: Option<String>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReviewArgs {
    outcome: Outcome,
    #[serde(default)]
    action: Option<String>,
    #[serde(default)]
    reason: Option<String>,
    evidence: Vec<EvidenceRef>,
    #[serde(default)]
    decision: Option<DecisionAdvice>,
    #[serde(default)]
    disposition: Option<ReviewDisposition>,
    #[serde(default)]
    source_fact_seq: Option<i64>,
    #[serde(default)]
    source_fact_id: Option<String>,
    #[serde(default)]
    criterion_digest: Option<String>,
    #[serde(default)]
    paired_worlds: Vec<PairedWorldRef>,
    #[serde(default)]
    confidence_interval: Option<ConfidenceIntervalArg>,
    /// Left out of the request digest when empty, as it was before this field existed.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    figures: Vec<Stated>,
}

#[derive(Serialize)]
struct NativeGradeScope {
    grade_seq: i64,
    policy_revision: String,
    candidate: Option<String>,
    project: Option<String>,
    decision_id: Option<String>,
}

#[derive(Serialize)]
struct PairedProducerScope {
    signal_seq: i64,
    source: String,
    source_fact_seq: i64,
    source_fact_id: String,
    layout_revision: i64,
    criterion_digest: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    fingerprint: Option<String>,
    baseline_policy: Option<String>,
    candidate_policy: Option<String>,
    signal_disposition: Option<ReviewDisposition>,
    withdrawn: bool,
    project: Option<String>,
}

enum ReviewScope {
    NativeGrade(NativeGradeScope),
    PairedProducer(PairedProducerScope),
}

#[derive(Serialize)]
struct Receipt<'a> {
    review_id: &'a str,
    review_seq: i64,
    outcome: Outcome,
    #[serde(skip_serializing_if = "Option::is_none")]
    disposition: Option<ReviewDisposition>,
    message_seq: Option<i64>,
    #[serde(skip_serializing_if = "<[Checked]>::is_empty")]
    figures: &'a [Checked],
}

struct VerifiedWorld {
    source: String,
    seq: i64,
    world: String,
    seed_rollout: String,
    champion_rollout: String,
    sha256: String,
}

impl VerifiedWorld {
    fn to_evidence_value(&self, record: &str) -> Value {
        json!({
            "source": self.source,
            "seq": self.seq,
            "record": record,
            "world": self.world,
            "seed_rollout": self.seed_rollout,
            "champion_rollout": self.champion_rollout,
            "sha256": self.sha256,
        })
    }

    fn to_binding_value(&self) -> Value {
        json!({
            "source": self.source,
            "seq": self.seq,
            "world": self.world,
            "seed_rollout": self.seed_rollout,
            "champion_rollout": self.champion_rollout,
            "sha256": self.sha256,
        })
    }
}

fn review_refused(code: &str, cause: impl Into<String>) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ToolArgumentsInvalid,
        EffectRefusal {
            code: code.to_owned(),
            stage: "finish_review".to_owned(),
            cause: cause.into(),
        },
    )
}

pub(crate) fn uses_typed_finish(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<bool> {
    let granted = crate::agent_tools::side_tools(tx, run, "advisor")?
        .iter()
        .any(|tool| tool == "finish_review");
    Ok(granted && scope(tx, run, turn)?.is_some())
}

fn scope(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<ReviewScope>> {
    if let Some(grade) = native_grade_scope(tx, run, turn)? {
        return Ok(Some(ReviewScope::NativeGrade(grade)));
    }
    Ok(paired_producer_scope(tx, run, turn)?.map(ReviewScope::PairedProducer))
}

fn native_grade_scope(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<NativeGradeScope>> {
    Ok(tx
        .query_row(
            "SELECT a.grade,a.revision,COALESCE(json_extract(e.payload,'$.pair.candidate_hash'),
           json_extract(e.payload,'$.candidate_hash'),json_extract(e.payload,'$.candidate')),
           (SELECT target FROM binding WHERE id=1),
           (SELECT json_extract(d.payload,'$.binding.decision_id') FROM events d
            WHERE d.run=a.run AND d.kind='advisor.decision.opened'
            AND json_extract(d.payload,'$.binding.grade_seq')=a.grade
            AND json_extract(d.payload,'$.binding.policy_revision')=a.revision)
         FROM advice a JOIN native_domain_events e ON e.run=a.run AND e.seq=a.grade
         WHERE a.run=? AND a.id=?",
            params![run, turn],
            |row| {
                Ok(NativeGradeScope {
                    grade_seq: row.get(0)?,
                    policy_revision: row.get(1)?,
                    candidate: row.get(2)?,
                    project: row.get(3)?,
                    decision_id: row.get(4)?,
                })
            },
        )
        .optional()?)
}

#[derive(Deserialize)]
struct PairedSignalRecord {
    source: String,
    source_fact: i64,
    layout_revision: i64,
    criterion_digest: String,
    #[serde(default)]
    fingerprint: Option<String>,
    #[serde(default)]
    disposition: Option<ReviewDisposition>,
    #[serde(default)]
    withdrawn: bool,
    #[serde(default)]
    measurement: Option<SignalMeasurementPolicies>,
}

#[derive(Deserialize)]
struct SignalMeasurementPolicies {
    #[serde(default)]
    baseline_policy: Option<String>,
    #[serde(default)]
    candidate_policy: Option<String>,
}

fn paired_producer_scope(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
) -> Result<Option<PairedProducerScope>> {
    let row: Option<(i64, String, Option<String>)> = tx
        .query_row(
            "SELECT s.seq, s.payload, (SELECT target FROM binding WHERE id=1)
             FROM turns t
             JOIN events w ON w.run=t.run AND w.seq=t.cause AND w.kind=?3
             JOIN events s ON s.run=t.run AND s.kind=?4
                AND s.seq=json_extract(w.payload,'$.trigger.signal.seq')
             WHERE t.run=?1 AND t.id=?2 AND t.role='advisor'
               AND json_extract(w.payload,'$.role')='advisor'
               AND json_extract(w.payload,'$.trigger.signal.kind')=?4",
            params![run, turn, WAKE_FIRED, PAIRED_EVIDENCE_KIND],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((signal_seq, signal_payload, project)) = row else {
        return Ok(None);
    };
    let Ok(signal) = serde_json::from_str::<PairedSignalRecord>(&signal_payload) else {
        return Ok(None);
    };
    if signal.source_fact <= 0
        || !bounded(&signal.source, MAX_LOCATOR_BYTES)
        || !bounded(&signal.criterion_digest, MAX_LOCATOR_BYTES)
    {
        return Ok(None);
    }
    let fact_id: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.id') FROM events
             WHERE run=?1 AND seq=?2 AND kind='source.fact'
               AND json_extract(payload,'$.source')=?3",
            params![run, signal.source_fact, signal.source],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let Some(source_fact_id) = fact_id else {
        return Ok(None);
    };
    let (baseline_policy, candidate_policy) = match signal.measurement {
        Some(policies) => (policies.baseline_policy, policies.candidate_policy),
        None => (None, None),
    };
    Ok(Some(PairedProducerScope {
        signal_seq,
        source: signal.source,
        source_fact_seq: signal.source_fact,
        source_fact_id,
        layout_revision: signal.layout_revision,
        criterion_digest: signal.criterion_digest,
        fingerprint: signal.fingerprint.filter(|fp| bounded(fp, MAX_LOCATOR_BYTES)),
        baseline_policy,
        candidate_policy,
        signal_disposition: signal.disposition,
        withdrawn: signal.withdrawn,
        project,
    }))
}

fn bounded(text: &str, max: usize) -> bool {
    !text.trim().is_empty() && text.len() <= max && !text.chars().any(char::is_control)
}

/// The evidence as a person reads it. Its sequences go to the recipient beside the message (`review_standing`).
fn format_citations(references: &[Value]) -> String {
    references
        .iter()
        .filter_map(|item| {
            let source = item.get("source")?.as_str()?;
            let record = item.get("record")?.as_str()?;
            match (
                item.get("seed_rollout").and_then(Value::as_str),
                item.get("champion_rollout").and_then(Value::as_str),
            ) {
                (Some(seed), Some(champion)) => {
                    Some(format!("{source} {record} ({seed}, {champion})"))
                }
                _ => Some(format!("{source} {record}")),
            }
        })
        .collect::<Vec<_>>()
        .join(", ")
}

/// The part of a recorded review that answers a repeated call.
#[derive(Deserialize)]
struct RecordedReview {
    request_digest: String,
    message_seq: Option<i64>,
    disposition: Option<ReviewDisposition>,
    #[serde(default)]
    figures: Vec<Checked>,
}

fn old_receipt(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<(i64, RecordedReview)>> {
    let row: Option<(i64, String)> = tx
        .query_row(
            "SELECT seq,payload FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.review_id')=?",
            params![run, FINISHED, turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    row.map(|(seq, payload)| Ok((seq, serde_json::from_str(&payload)?))).transpose()
}

pub(crate) fn finish_review(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    if step.actor != "advisor" {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(args) = serde_json::from_str::<ReviewArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let has_producer =
        args.evidence.iter().any(|reference| reference.source != "tanha") || !args.paired_worlds.is_empty();
    let valid = match args.outcome {
        Outcome::Recommend => {
            args.action.as_deref().is_some_and(|text| bounded(text, MAX_ACTION_BYTES))
                && args.reason.is_none()
                && has_producer
        }
        Outcome::NoChange => args.action.is_none() && args.reason.is_none() && args.decision.is_none(),
        Outcome::Abstain => {
            args.action.is_none()
                && args.decision.is_none()
                && args.reason.as_deref().is_some_and(|text| bounded(text, MAX_REASON_BYTES))
        }
    };
    if !valid || args.evidence.len().saturating_add(args.paired_worlds.len()) > MAX_EVIDENCE {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&args)?));
    if let Some((review_seq, prior)) = old_receipt(tx, step.run, step.turn)? {
        if digest != prior.request_digest {
            return Ok(refused(ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict)));
        }
        return complete(&Receipt {
            review_id: step.turn,
            review_seq,
            outcome: args.outcome,
            disposition: prior.disposition,
            message_seq: prior.message_seq,
            figures: &prior.figures,
        });
    }
    if !crate::agent_tools::side_tools(tx, step.run, step.actor)?
        .iter()
        .any(|tool| tool == "finish_review")
    {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    if was_incomplete(tx, step.run, step.turn)? {
        return Ok(refused(ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict)));
    }
    let Some(scope) = scope(tx, step.run, step.turn)? else {
        return Ok(review_refused(
            "review_scope_missing",
            "This turn is not bound to a native grade or paired producer review scope.",
        ));
    };
    if let Err(rejection) = validate_scope_bindings(tx, step, &scope, &args)? {
        return Ok(rejection);
    }
    let mut references = Vec::with_capacity(args.evidence.len() + args.paired_worlds.len());
    let mut verified_worlds = Vec::new();
    for (index, reference) in args.evidence.iter().enumerate() {
        match verify_evidence_ref(tx, step, &scope, index, reference)? {
            EvidenceOutcome::Verified(item, world) => {
                references.push(item);
                if let Some(world) = world {
                    verified_worlds.push(world);
                }
            }
            EvidenceOutcome::Refused(rejection) => return Ok(rejection),
        }
    }
    for (index, reference) in args.paired_worlds.iter().enumerate() {
        match verify_paired_world_ref(tx, step, &scope, index, reference)? {
            Ok(world) => {
                let already_cited = references.iter().any(|item| {
                    item.get("source").and_then(Value::as_str) == Some(world.source.as_str())
                        && item.get("seq").and_then(Value::as_i64) == Some(world.seq)
                        && item.get("record").and_then(Value::as_str) == Some(world.world.as_str())
                });
                if !already_cited {
                    references.push(world.to_evidence_value(&world.world));
                }
                verified_worlds.push(world);
            }
            Err(rejection) => return Ok(rejection),
        }
    }
    let disposition = args.disposition.or(match &scope {
        ReviewScope::PairedProducer(paired) => paired.signal_disposition,
        ReviewScope::NativeGrade(_) => None,
    });
    let figures = match crate::figures::check(tx, step.run, step.turn, &args.figures) {
        Ok(figures) => figures,
        Err(error) => return error.refusal("finish_review"),
    };
    commit_review(tx, step, &scope, &args, &digest, disposition, references, verified_worlds, &figures)
}

#[allow(clippy::too_many_arguments, reason = "keeps atomic savepoint write cohesive without extra wrapper allocation")]
fn commit_review(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    scope: &ReviewScope,
    args: &ReviewArgs,
    digest: &str,
    disposition: Option<ReviewDisposition>,
    references: Vec<Value>,
    verified_worlds: Vec<VerifiedWorld>,
    figures: &[Checked],
) -> Result<ToolDispatch> {
    tx.execute_batch("SAVEPOINT advisor_review_outcome")?;
    let outcome = (|| -> Result<ToolDispatch> {
        let message_seq = if let Some(action) = args.action.as_deref() {
            if !crate::agent_tools::queue_target_granted(tx, step, "core")? {
                return Ok(refused(ToolRefusalCode::ToolNotGranted));
            }
            let citations = format_citations(&references);
            let figures = crate::figures::summary(figures).map_or_else(String::new, |line| format!(" {line}"));
            let message = format!("{action}{figures} Evidence: {citations}");
            if message.len() > MAX_MESSAGE_BYTES {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            match crate::messaging::queue_to(
                tx, step.run, step.actor, step.cause, step.turn, "core", &message,
            ) {
                Ok(crate::messaging::MessageReceipt::Delivered { message, .. }) => Some(message),
                Err(error) => return Err(error),
            }
        } else {
            None
        };
        let standard_snapshot: Option<(i64, String)> = tx
            .query_row(
                "SELECT e.seq,e.payload FROM events e JOIN fact_metadata f USING(run,seq)
                 WHERE e.run=? AND e.seq<? AND f.turn=? AND e.kind='memory.standard.snapshot'
                 ORDER BY e.seq DESC LIMIT 1",
                params![step.run, step.cause, step.turn],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let standard_snapshot = standard_snapshot
            .map(|(seq, payload)| {
                let value: Value = serde_json::from_str(&payload)?;
                Ok::<_, serde_json::Error>(json!({"seq": seq, "snapshot": value}))
            })
            .transpose()?;
        let paired_bindings: Vec<Value> = verified_worlds.iter().map(VerifiedWorld::to_binding_value).collect();
        let mut payload = build_finished_payload(
            step.turn,
            scope,
            args,
            digest,
            disposition,
            message_seq,
            references,
            paired_bindings,
            standard_snapshot,
            figures,
        );
        if let Some(newer) = newer_result(tx, step.run, step.turn)? {
            payload[NEWER_RESULT] = json!(newer);
        }
        let review_seq = append_explicit(
            tx,
            step.run,
            FINISHED,
            step.cause,
            payload,
            FactMetadata {
                actor: ActorRef::Agent(step.actor),
                cause: CauseRef::Turn(step.turn),
                subject: SubjectId::Turn(step.turn),
                turn: Some(step.turn),
                kind_version: 1,
            },
        )?;
        complete(&Receipt {
            review_id: step.turn,
            review_seq,
            outcome: args.outcome,
            disposition,
            message_seq,
            figures,
        })
    })();
    match outcome {
        Ok(dispatch) => {
            tx.execute_batch("RELEASE advisor_review_outcome")?;
            Ok(dispatch)
        }
        Err(error) => {
            tx.execute_batch("ROLLBACK TO advisor_review_outcome; RELEASE advisor_review_outcome")?;
            Err(error)
        }
    }
}

#[allow(clippy::too_many_arguments, reason = "maps typed scope union directly into the single journal event body")]
fn build_finished_payload(
    turn: &str,
    scope: &ReviewScope,
    args: &ReviewArgs,
    digest: &str,
    disposition: Option<ReviewDisposition>,
    message_seq: Option<i64>,
    references: Vec<Value>,
    paired_worlds: Vec<Value>,
    standard_snapshot: Option<Value>,
    figures: &[Checked],
) -> Value {
    match scope {
        ReviewScope::NativeGrade(grade) => json!({
            "schema_version": 1, "scope_kind": "native_grade",
            "review_id": turn, "advisor_turn": turn, "recipient": "core",
            "outcome": args.outcome, "disposition": disposition, "message_seq": message_seq,
            "action": args.action, "reason": args.reason, "evidence": references,
            "paired_worlds": paired_worlds, "confidence_interval": args.confidence_interval, "figures": figures,
            "decision": args.decision, "decision_id": grade.decision_id,
            "candidate": grade.candidate, "grade_seq": grade.grade_seq,
            "project": grade.project, "policy_revision": grade.policy_revision,
            "request_digest": digest, "standard_snapshot": standard_snapshot,
        }),
        ReviewScope::PairedProducer(paired) => json!({
            "schema_version": 1, "scope_kind": "paired_producer",
            "review_scope": paired, "review_id": turn, "advisor_turn": turn, "recipient": "core",
            "outcome": args.outcome, "disposition": disposition, "message_seq": message_seq,
            "action": args.action, "reason": args.reason, "evidence": references,
            "paired_worlds": paired_worlds, "confidence_interval": args.confidence_interval, "figures": figures,
            "decision": args.decision, "decision_id": Value::Null,
            "candidate": paired.candidate_policy, "baseline_policy": paired.baseline_policy,
            "grade_seq": Value::Null, "project": paired.project, "policy_revision": Value::Null,
            "source": paired.source, "source_fact_seq": paired.source_fact_seq,
            "source_fact_id": paired.source_fact_id, "layout_revision": paired.layout_revision,
            "criterion_digest": paired.criterion_digest,
            "request_digest": digest, "standard_snapshot": standard_snapshot,
        }),
    }
}

fn was_incomplete(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND kind=?
         AND json_extract(payload,'$.review_id')=?)",
        params![run, INCOMPLETE, turn],
        |row| row.get(0),
    )?)
}

/// Fence still-unconsumed Core inbox rows linked to `paired_producer` `advisor.review.finished`
/// events for `source` whose pinned signal, fingerprint, or owner criterion is no longer current.
/// Records `superseding_signal_seq` in `inbox.consumed` so superseded advice is durable across
/// restarts and excluded from both fresh turn reservation and mid-turn step drain without being
/// mistaken for a `turn.reserved` or `step.requested` delivery receipt.
pub(crate) fn supersede_paired_inbox(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    superseding_signal_seq: i64,
) -> Result<usize> {
    let mut statement = tx.prepare(
        "SELECT DISTINCT i.seq, r.seq
         FROM inbox i
         JOIN events r ON r.run=i.run AND r.kind=?3
           AND json_extract(r.payload,'$.scope_kind')='paired_producer'
           AND json_extract(r.payload,'$.source')=?2
           AND (
             (json_extract(r.payload,'$.message_seq')=i.seq
               AND json_extract(r.payload,'$.recipient')=i.recipient)
             OR EXISTS(
               SELECT 1 FROM events e
               WHERE e.run=i.run AND e.seq=i.seq AND e.kind='agent.message'
                 AND json_extract(e.payload,'$.review_seq')=r.seq
             )
           )
         WHERE i.run=?1 AND i.recipient='core' AND i.consumed IS NULL
         ORDER BY i.seq",
    )?;
    let candidates = statement
        .query_map(params![run, source, FINISHED], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut superseded = 0usize;
    for (message_seq, review_seq) in candidates {
        if !is_paired_review_current(tx, run, review_seq)? {
            superseded += tx.execute(
                "UPDATE inbox SET consumed=?1
                 WHERE run=?2 AND seq=?3 AND recipient='core' AND consumed IS NULL",
                params![superseding_signal_seq, run, message_seq],
            )?;
        }
    }
    Ok(superseded)
}

pub(crate) fn mark_incomplete(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    actor: &str,
    cause: i64,
) -> Result<bool> {
    if actor != "advisor"
        || scope(tx, run, turn)?.is_none()
        || old_receipt(tx, run, turn)?.is_some()
    {
        return Ok(false);
    }
    if !was_incomplete(tx, run, turn)? {
        append_explicit(
            tx,
            run,
            INCOMPLETE,
            cause,
            json!({"schema_version": 1, "review_id": turn, "advisor_turn": turn,
                   "reason": "missing_typed_outcome"}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(turn),
                subject: SubjectId::Turn(turn),
                turn: Some(turn),
                kind_version: 1,
            },
        )?;
    }
    Ok(true)
}

#[cfg(test)]
#[path = "review_handoff_tests.rs"]
mod tests;
