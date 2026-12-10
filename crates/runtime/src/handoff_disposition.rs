//! Native receipt for Core's handling of a captured Advisor recommendation.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    agent_tools::LaneTool,
    domain_refusal::DomainRefusalCode,
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
};

pub(crate) const RESOLVED: &str = "advisor.handoff_resolved";

pub(crate) fn has_unresolved_forward(tx: &Transaction, run: &str, turn: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM fact_metadata m JOIN events f USING(run,seq)
           WHERE m.run=?1 AND m.turn=?2 AND f.kind='agent.message'
             AND json_extract(f.payload,'$.from')='core'
             AND json_type(f.payload,'$.review_seq')='integer'
             AND NOT EXISTS (
               SELECT 1 FROM events d WHERE d.run=f.run AND d.kind=?3
                 AND json_extract(d.payload,'$.message_seq')=json_extract(f.payload,'$.forward_message_seq')
             ))",
        params![run, turn, RESOLVED],
        |row| row.get(0),
    )?)
}

/// Project a committed inbox capture for both a turn reservation and a fresh step.
pub(crate) fn record_included(
    tx: &Transaction,
    run: &str,
    recipient: &str,
    message_seq: i64,
    request_seq: i64,
) -> Result<()> {
    let review_id: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.review_id') FROM events WHERE run=?1 AND kind=?2
         AND json_extract(payload,'$.message_seq')=?3 AND json_extract(payload,'$.recipient')=?4",
            params![run, crate::review_handoff::FINISHED, message_seq, recipient],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(review_id) = review_id {
        append_explicit(
            tx,
            run,
            "advisor.handoff_included",
            request_seq,
            serde_json::json!({"schema_version":1,"review_id":review_id,"recipient":recipient,
                "message_seq":message_seq,"request_seq":request_seq}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("inbox_capture"),
                subject: SubjectId::Node(recipient),
                turn: None,
                kind_version: 1,
            },
        )?;
    }
    Ok(())
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Disposition {
    Accepted,
    AlreadyInProgress,
    Declined,
    NeedsEvidence,
}

#[derive(Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
struct Resolution {
    message_seq: i64,
    request_seq: Option<i64>,
    disposition: Disposition,
    reason: String,
    effect_seq: Option<i64>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Receipt {
    schema_version: u8,
    review_id: String,
    recipient: String,
    core_turn: String,
    message_seq: i64,
    request_seq: i64,
    disposition: Disposition,
    reason: String,
    effect_seq: Option<i64>,
}

#[derive(Serialize)]
struct ResultReceipt {
    receipt_seq: i64,
    review_id: String,
    message_seq: i64,
    request_seq: i64,
    disposition: Disposition,
}

pub(crate) fn resolve_handoff(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(input) = serde_json::from_str::<Resolution>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if input.reason.trim().is_empty()
        || input.reason.len() > 512
        || input.reason.chars().any(char::is_control)
        || input.message_seq <= 0
    {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }

    let capture = captured_review(
        tx,
        step.run,
        step.actor,
        input.message_seq,
        input.request_seq,
    )?;
    let Some((review_id, request_seq)) = capture else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if request_seq <= input.message_seq || request_seq >= step.cause {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let previous = tx
        .query_row(
            "SELECT seq,payload FROM events WHERE run=?1 AND kind=?2
         AND json_extract(payload,'$.message_seq')=?3",
            params![step.run, RESOLVED, input.message_seq],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    if let Some((receipt_seq, payload)) = previous {
        let previous: Receipt = serde_json::from_str(&payload)?;
        if previous.message_seq != input.message_seq
            || previous.request_seq != request_seq
            || previous.disposition != input.disposition
            || previous.reason != input.reason
            || previous.effect_seq != input.effect_seq
        {
            return Ok(refused(ToolRefusalCode::Domain(
                DomainRefusalCode::IdentityConflict,
            )));
        }
        return complete(&result(receipt_seq, &previous));
    }

    if let Some(effect_seq) = input.effect_seq {
        let proper_effect = input.disposition == Disposition::Accepted
            && effect_seq > request_seq
            && effect_seq < step.cause
            && effect_matches(tx, step.run, effect_seq, &review_id, input.message_seq)?;
        if !proper_effect {
            return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
        }
    }

    let receipt = Receipt {
        schema_version: 1,
        review_id,
        recipient: step.actor.to_owned(),
        core_turn: step.turn.to_owned(),
        message_seq: input.message_seq,
        request_seq,
        disposition: input.disposition,
        reason: input.reason,
        effect_seq: input.effect_seq,
    };
    let seq = append_explicit(
        tx,
        step.run,
        RESOLVED,
        step.cause,
        &receipt,
        FactMetadata {
            actor: ActorRef::Agent(step.actor),
            cause: CauseRef::Turn(step.turn),
            subject: SubjectId::Node(step.actor),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    complete(&result(seq, &receipt))
}

// A tool's success or a nearby mount does not identify the handoff it executed.
fn effect_matches(
    tx: &Transaction,
    run: &str,
    effect_seq: i64,
    review_id: &str,
    message_seq: i64,
) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events e JOIN fact_metadata f USING(run,seq)
         WHERE e.run=?1 AND e.seq=?2
           AND json_extract(e.payload,'$.handoff.review_id')=?3
           AND json_extract(e.payload,'$.handoff.message_seq')=?4
           AND (e.kind IN ('view.mounted','effect.succeeded')
             OR (e.kind='panel.updated' AND json_extract(e.payload,'$.op') IN ('mounted','revised'))
             OR (e.kind='effect.reconciled' AND json_extract(e.payload,'$.result')='succeeded')
             OR (e.kind='tool.finished' AND json_extract(e.payload,'$.outcome')='completed')))",
        params![run, effect_seq, review_id, message_seq],
        |row| row.get(0),
    )?)
}

fn result(seq: i64, receipt: &Receipt) -> ResultReceipt {
    ResultReceipt {
        receipt_seq: seq,
        review_id: receipt.review_id.clone(),
        message_seq: receipt.message_seq,
        request_seq: receipt.request_seq,
        disposition: receipt.disposition,
    }
}

fn captured_review(
    tx: &Transaction,
    run: &str,
    recipient: &str,
    message: i64,
    request: Option<i64>,
) -> Result<Option<(String, i64)>> {
    Ok(tx
        .query_row(
            "SELECT json_extract(r.payload,'$.review_id'),i.consumed
         FROM inbox i
         JOIN events e ON e.run=i.run AND e.seq=i.seq AND e.kind='agent.message'
         JOIN events c ON c.run=i.run AND c.seq=i.consumed
         JOIN events r ON r.run=i.run AND r.kind='advisor.review.finished'
           AND json_extract(r.payload,'$.schema_version')=1
           AND json_extract(r.payload,'$.outcome')='recommend'
           AND json_extract(r.payload,'$.message_seq')=i.seq
           AND json_extract(r.payload,'$.recipient')=i.recipient
         WHERE i.run=?1 AND i.recipient=?2 AND i.seq=?3 AND (?4 IS NULL OR i.consumed=?4)
           AND json_extract(e.payload,'$.from')='advisor'
           AND json_extract(e.payload,'$.to')=i.recipient
           AND ((c.kind='turn.reserved' AND json_extract(c.payload,'$.role')='core')
             OR (c.kind='step.requested' AND EXISTS(
               SELECT 1 FROM turn_steps s JOIN turn_step_inbox b USING(run,turn,step)
                 JOIN json_each(b.events) mail
               WHERE s.run=c.run AND s.requested_seq=c.seq AND mail.value=i.seq)))",
            params![run, recipient, message, request],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?)
}

pub(crate) const RESOLVE: LaneTool = LaneTool {
    name: "resolve_handoff",
    description: "Record Core's disposition with the delivered Advisor message sequence, disposition and reason. The runtime derives the frozen request, so leave request_seq omitted for a fresh disposition. Attach an effect sequence only for a completed effect already bound to this handoff.",
    parameters: r#"{"type":"object","properties":{"message_seq":{"type":"integer","minimum":1,"description":"The event number of the delivered Advisor message."},"request_seq":{"type":"integer","minimum":1,"description":"Optional assertion from a known native inclusion receipt. Omit for a fresh disposition and use the runtime's captured request."},"disposition":{"enum":["accepted","already_in_progress","declined","needs_evidence"]},"reason":{"type":"string","maxLength":512},"effect_seq":{"type":"integer","minimum":1,"description":"Optional completed effect already bound to this exact handoff."}},"required":["message_seq","disposition","reason"],"additionalProperties":false}"#,
    handler: resolve_handoff,
};

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    #[test]
    fn effect_requires_exact_native_handoff_binding() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        tx.execute_batch(r#"
            CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
            CREATE TABLE fact_metadata(run TEXT,seq INTEGER);
            INSERT INTO fact_metadata VALUES ('r',1),('r',2),('r',3);
            INSERT INTO events VALUES
                ('r',1,'tool.finished','{"outcome":"completed"}'),
                ('r',2,'panel.updated','{"op":"mounted","handoff":{"review_id":"rev","message_seq":17}}'),
                ('r',3,'effect.reconciled','{"result":"refused","handoff":{"review_id":"rev","message_seq":17}}');
        "#)?;
        assert!(!effect_matches(&tx, "r", 1, "rev", 17)?);
        assert!(!effect_matches(&tx, "r", 2, "other", 17)?);
        assert!(!effect_matches(&tx, "r", 2, "rev", 18)?);
        assert!(effect_matches(&tx, "r", 2, "rev", 17)?);
        assert!(!effect_matches(&tx, "r", 3, "rev", 17)?);
        Ok(())
    }

    #[test]
    fn only_the_exact_core_request_binds_the_typed_recommendation() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        tx.execute_batch(r#"
            CREATE TABLE inbox(run TEXT,seq INTEGER,recipient TEXT,consumed INTEGER);
            CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
            CREATE TABLE turn_steps(run TEXT,turn TEXT,step INTEGER,requested_seq INTEGER);
            CREATE TABLE turn_step_inbox(run TEXT,turn TEXT,step INTEGER,events TEXT);
            INSERT INTO inbox VALUES ('r',1,'core',4),('r',7,'core',NULL),('r',9,'core',10);
            INSERT INTO events VALUES
              ('r',1,'agent.message','{"from":"advisor","to":"core"}'),
              ('r',2,'advisor.review.finished','{"schema_version":1,"outcome":"recommend","review_id":"r1","message_seq":1,"recipient":"core"}'),
              ('r',4,'step.requested','{}'),
              ('r',7,'agent.message','{"from":"advisor","to":"core"}'),
              ('r',8,'advisor.review.finished','{"schema_version":1,"outcome":"recommend","review_id":"r2","message_seq":7,"recipient":"core"}'),
              ('r',9,'agent.message','{"from":"advisor","to":"core"}'),
              ('r',10,'turn.reserved','{"role":"core"}');
            INSERT INTO turn_steps VALUES ('r','ct',1,4);
            INSERT INTO turn_step_inbox VALUES ('r','ct',1,'[1]');
        "#)?;
        assert_eq!(
            captured_review(&tx, "r", "core", 1, Some(4))?,
            Some(("r1".into(), 4))
        );
        assert_eq!(captured_review(&tx, "r", "core", 1, Some(5))?, None);
        assert_eq!(captured_review(&tx, "other", "core", 1, Some(4))?, None);
        assert_eq!(captured_review(&tx, "r", "core", 7, Some(4))?, None);
        assert_eq!(captured_review(&tx, "r", "core", 9, Some(10))?, None);
        Ok(())
    }
}
