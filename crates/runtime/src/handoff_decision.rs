//! Fence the native advance decision against the owner-configured review binding.
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    agent_tools::LaneTool,
    domain_refusal::DomainRefusalCode,
    handoff_disposition::RESOLVED,
    journal::append_explicit,
    review_handoff::FINISHED,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
};

const OPENED: &str = "advisor.decision.opened";
const ADVANCED_EVENT: &str = "advisor.decision.advanced";
const BLOCKED_EVENT: &str = "advisor.decision.blocked";
const MAX_DEPENDENCIES: usize = 16;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct FactHead {
    pub(crate) source: String,
    pub(crate) kind: String,
    pub(crate) seq: i64,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DecisionBinding {
    pub(crate) decision_id: String,
    pub(crate) candidate: String,
    pub(crate) grade_seq: i64,
    pub(crate) policy_revision: String,
    pub(crate) deadline_unix_ms: u64,
    pub(crate) dependencies: Vec<FactHead>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Bound {
    schema_version: u8,
    binding: DecisionBinding,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AdvanceArgs {
    decision_id: String,
    review_id: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Advanced {
    schema_version: u8,
    decision_id: String,
    review_id: String,
    binding_seq: i64,
    review_seq: i64,
    disposition_seq: Option<i64>,
}

#[derive(Serialize)]
struct AdvanceReceipt {
    receipt_seq: i64,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Blocked {
    DecisionMissing,
    ReviewPending,
    EvidenceStale,
    DeadlineExpired,
    AdvisorAbstained,
    AdvisorDoesNotSupportAdvance,
    DispositionPending,
    DispositionDoesNotSupportAdvance,
}

#[derive(Serialize)]
struct BlockedReceipt {
    advance: Blocked,
}

fn now_unix_ms() -> Result<u64> {
    Ok(u64::try_from(
        SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis(),
    )?)
}

fn fact_current(tx: &Transaction, run: &str, head: &FactHead) -> Result<bool> {
    let current: Option<i64> = tx.query_row(
        "SELECT MAX(seq) FROM events WHERE run=?1 AND kind='source.fact'
         AND json_extract(payload,'$.source')=?2 AND json_extract(payload,'$.kind')=?3",
        params![run, head.source, head.kind],
        |row| row.get(0),
    )?;
    Ok(current == Some(head.seq))
}

fn binding(tx: &Transaction, run: &str, decision: &str) -> Result<Option<(i64, Bound)>> {
    let row = tx
        .query_row(
            "SELECT seq,payload FROM events WHERE run=?1 AND kind=?2
         AND json_extract(payload,'$.binding.decision_id')=?3",
            params![run, OPENED, decision],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    Ok(row
        .map(|(seq, json)| serde_json::from_str(&json).map(|bound| (seq, bound)))
        .transpose()?)
}

fn valid_identifier(text: &str) -> bool {
    !text.is_empty() && text.len() <= 128 && !text.chars().any(char::is_control)
}

/// Owner/workflow admission must authorize the binding before calling this function.
pub(crate) fn bind(
    tx: &Transaction,
    run: &str,
    cause: i64,
    config: &DecisionBinding,
) -> Result<i64> {
    if let Some((seq, prior)) = binding(tx, run, &config.decision_id)? {
        ensure!(
            prior.binding == *config,
            DomainRefusalCode::IdentityConflict.required(Some(run), "review_decision_binding")
        );
        return Ok(seq);
    }
    ensure!(
        valid_identifier(&config.decision_id)
            && valid_identifier(&config.candidate)
            && valid_identifier(&config.policy_revision)
            && config.dependencies.len() <= MAX_DEPENDENCIES
            && config.grade_seq > 0
            && config.grade_seq <= cause
            && config.deadline_unix_ms > now_unix_ms()?,
        DomainRefusalCode::InvalidMessageTarget.required(Some(run), "review_decision_binding")
    );
    let matching_grade = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM native_domain_events WHERE run=?1 AND seq=?2
         AND kind IN ('experiment.paired_grade.recorded','hillclimb.grade.recorded')
         AND COALESCE(json_extract(payload,'$.pair.candidate_hash'),
                      json_extract(payload,'$.candidate_hash'),json_extract(payload,'$.candidate'))=?3)",
        params![run, config.grade_seq, config.candidate], |row| row.get::<_, bool>(0),
    )?;
    ensure!(
        matching_grade,
        DomainRefusalCode::InvalidMessageTarget.required(Some(run), "review_decision_grade")
    );
    let bound_grade: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM advice WHERE run=?1 AND grade=?2 AND revision=?3)",
        params![run, config.grade_seq, config.policy_revision],
        |row| row.get(0),
    )?;
    ensure!(
        bound_grade,
        DomainRefusalCode::SourceRevisionStale.required(Some(run), "review_decision_grade_policy")
    );
    let already_bound: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind=?2
           AND json_extract(payload,'$.binding.grade_seq')=?3)",
        params![run, OPENED, config.grade_seq],
        |row| row.get(0),
    )?;
    ensure!(
        !already_bound,
        DomainRefusalCode::IdentityConflict.required(Some(run), "review_decision_grade_binding")
    );
    for head in &config.dependencies {
        ensure!(
            head.seq > 0
                && head.seq <= cause
                && valid_identifier(&head.source)
                && valid_identifier(&head.kind)
                && fact_current(tx, run, head)?,
            DomainRefusalCode::SourceRevisionStale
                .required(Some(run), "review_decision_dependency")
        );
    }
    append_explicit(
        tx,
        run,
        OPENED,
        cause,
        Bound {
            schema_version: 1,
            binding: config.clone(),
        },
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("review.decision.open"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )
}

#[derive(Deserialize)]
struct Review {
    schema_version: u8,
    recipient: String,
    outcome: ReviewOutcome,
    message_seq: Option<i64>,
    candidate: Option<String>,
    grade_seq: i64,
    policy_revision: String,
    decision_id: Option<String>,
    decision: Option<DecisionAdvice>,
    evidence: Vec<ReviewEvidence>,
    standard_snapshot: Option<RecordedStandards>,
}

#[derive(Deserialize)]
struct ReviewEvidence {
    seq: i64,
    source: String,
    record: String,
    sha256: String,
    scope: Option<String>,
}

#[derive(Deserialize)]
struct RecordedStandards {
    snapshot: StandardSnapshot,
}

#[derive(Deserialize)]
struct StandardSnapshot {
    schema_version: u8,
    entries_digest: String,
    empty: bool,
    truncated: bool,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum ReviewOutcome {
    Recommend,
    NoChange,
    Abstain,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum DecisionAdvice {
    Advance,
    Hold,
    NeedsEvidence,
}

fn review_is_current(tx: &Transaction, run: &str, review: &Review) -> Result<bool> {
    if let Some(recorded) = &review.standard_snapshot {
        let snapshot = &recorded.snapshot;
        // With no attributed standard, the consulted set is the only evidence of scope.
        let has_named_standard = review.evidence.iter().any(|item| item.source == "tanha");
        if snapshot.schema_version != 1
            || snapshot.truncated
            || ((snapshot.empty || !has_named_standard)
                && !crate::agent_tools::memory::standard_snapshot_current(
                    tx,
                    run,
                    &snapshot.entries_digest,
                )?)
        {
            return Ok(false);
        }
    }
    for reference in &review.evidence {
        if reference.source == "tanha" {
            let Some(scope) = reference.scope.as_deref() else {
                return Ok(false);
            };
            if !crate::agent_tools::memory::standard_dependency_current(
                tx,
                run,
                scope,
                &reference.record,
                &reference.sha256,
            )? {
                return Ok(false);
            }
            continue;
        }
        let kind: Option<String> = tx
            .query_row(
                "SELECT json_extract(payload,'$.kind') FROM events WHERE run=?1 AND seq=?2
             AND kind='source.fact' AND json_extract(payload,'$.source')=?3",
                params![run, reference.seq, reference.source],
                |row| row.get(0),
            )
            .optional()?
            .flatten();
        let Some(kind) = kind else { return Ok(false) };
        let head = FactHead {
            source: reference.source.clone(),
            kind,
            seq: reference.seq,
        };
        if !fact_current(tx, run, &head)? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn block(
    tx: &Transaction,
    step: &StepContext<'_>,
    input: &AdvanceArgs,
    reason: Blocked,
) -> Result<ToolDispatch> {
    append_explicit(
        tx,
        step.run,
        BLOCKED_EVENT,
        step.cause,
        serde_json::json!({"schema_version": 1, "decision_id": input.decision_id,
            "review_id": input.review_id, "reason": reason}),
        FactMetadata {
            actor: ActorRef::Agent(step.actor),
            cause: CauseRef::Turn(step.turn),
            subject: SubjectId::Turn(step.turn),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    complete(&BlockedReceipt { advance: reason })
}

pub(crate) fn advance_review(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(input) = serde_json::from_str::<AdvanceArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !valid_identifier(&input.decision_id) || !valid_identifier(&input.review_id) {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let block = |reason| block(tx, step, &input, reason);
    let previous = tx
        .query_row(
            "SELECT seq,json_extract(payload,'$.review_id') FROM events WHERE run=?1 AND kind=?2
         AND json_extract(payload,'$.decision_id')=?3",
            params![step.run, ADVANCED_EVENT, input.decision_id],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    if let Some((receipt_seq, prior_review)) = previous {
        if prior_review != input.review_id {
            return Ok(refused(ToolRefusalCode::Domain(
                DomainRefusalCode::IdentityConflict,
            )));
        }
        return complete(&AdvanceReceipt { receipt_seq });
    }
    let Some((binding_seq, bound)) = binding(tx, step.run, &input.decision_id)? else {
        return block(Blocked::DecisionMissing);
    };
    if now_unix_ms()? >= bound.binding.deadline_unix_ms {
        return block(Blocked::DeadlineExpired);
    }
    for head in &bound.binding.dependencies {
        if !fact_current(tx, step.run, head)? {
            return block(Blocked::EvidenceStale);
        }
    }
    let row = tx
        .query_row(
            "SELECT seq,payload FROM events WHERE run=?1 AND kind=?2
         AND json_extract(payload,'$.review_id')=?3 AND seq<?4",
            params![step.run, FINISHED, input.review_id, step.cause],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    let Some((review_seq, raw)) = row else {
        return block(Blocked::ReviewPending);
    };
    let review: Review = serde_json::from_str(&raw)?;
    if review_seq <= binding_seq
        || review.schema_version != 1
        || bound.schema_version != 1
        || review.recipient != "core"
        || review.candidate.as_deref() != Some(bound.binding.candidate.as_str())
        || review.grade_seq != bound.binding.grade_seq
        || review.policy_revision != bound.binding.policy_revision
        || review.decision_id.as_deref() != Some(input.decision_id.as_str())
        || !review_is_current(tx, step.run, &review)?
    {
        return block(Blocked::EvidenceStale);
    }
    let disposition_seq = match review.outcome {
        ReviewOutcome::Abstain => return block(Blocked::AdvisorAbstained),
        ReviewOutcome::NoChange => None,
        ReviewOutcome::Recommend => {
            if !matches!(review.decision, Some(DecisionAdvice::Advance)) {
                return block(Blocked::AdvisorDoesNotSupportAdvance);
            }
            let Some(message_seq) = review.message_seq else {
                return block(Blocked::EvidenceStale);
            };
            let row = tx.query_row(
                "SELECT seq,json_extract(payload,'$.disposition') FROM events WHERE run=?1 AND kind=?2
                 AND json_extract(payload,'$.review_id')=?3 AND json_extract(payload,'$.message_seq')=?4
                 AND json_extract(payload,'$.recipient')='core' AND seq<?5",
                params![step.run, RESOLVED, input.review_id, message_seq, step.cause],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
            ).optional()?;
            let Some((seq, disposition)) = row else {
                return block(Blocked::DispositionPending);
            };
            if !matches!(disposition.as_str(), "accepted" | "already_in_progress") {
                return block(Blocked::DispositionDoesNotSupportAdvance);
            }
            Some(seq)
        }
    };
    let receipt = Advanced {
        schema_version: 1,
        decision_id: input.decision_id,
        review_id: input.review_id,
        binding_seq,
        review_seq,
        disposition_seq,
    };
    let receipt_seq = append_explicit(
        tx,
        step.run,
        ADVANCED_EVENT,
        step.cause,
        &receipt,
        FactMetadata {
            actor: ActorRef::Agent(step.actor),
            cause: CauseRef::Turn(step.turn),
            subject: SubjectId::Turn(step.turn),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    complete(&AdvanceReceipt { receipt_seq })
}

pub(crate) const ADVANCE: LaneTool = LaneTool {
    name: "advance_review",
    description: "Record a Core advance decision for an owner-configured review when its Advisor evidence is current. This does not launch an effect.",
    parameters: r#"{"type":"object","properties":{"decision_id":{"type":"string"},"review_id":{"type":"string"}},"required":["decision_id","review_id"],"additionalProperties":false}"#,
    handler: advance_review,
};

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    #[test]
    fn a_dependency_changes_only_when_its_scoped_head_changes() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        tx.execute_batch(
            r#"
            CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
            INSERT INTO events VALUES
              ('r',2,'source.fact','{"source":"project-tanha","kind":"criterion"}'),
              ('r',3,'source.fact','{"source":"other-tanha","kind":"criterion"}'),
              ('r',4,'source.fact','{"source":"project-tanha","kind":"other-criterion"}');
        "#,
        )?;
        let pinned = FactHead {
            source: "project-tanha".into(),
            kind: "criterion".into(),
            seq: 2,
        };
        assert!(fact_current(&tx, "r", &pinned)?);
        tx.execute_batch(r#"INSERT INTO events VALUES
          ('r',5,'source.fact','{"source":"project-tanha","kind":"criterion","payload":{"withdrawn":true}}');"#)?;
        assert!(!fact_current(&tx, "r", &pinned)?);
        Ok(())
    }
}
