//! Native receipt for Core's handling of a captured Advisor recommendation.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    agent_tools::LaneTool,
    domain_refusal::DomainRefusalCode,
    effect_refusal::{EffectRefusal, bounded_cause},
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with},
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

/// The delivered recommendations that Core has not answered yet, oldest first. `delivering` is the mail in
/// the request being built: its rows count as consumed only once that request has a number.
pub(crate) fn open(tx: &Transaction, run: &str, delivering: &[i64]) -> Result<Vec<i64>> {
    Ok(tx
        .prepare(
            "SELECT i.seq FROM events r JOIN inbox i ON i.run=r.run
               AND i.seq=json_extract(r.payload,'$.message_seq')
               AND i.recipient=json_extract(r.payload,'$.recipient')
             WHERE r.run=?1 AND r.kind=?2 AND i.recipient='core'
               AND r.kind IN ('advisor.review.finished','advisor.handoff_included','advisor.handoff_resolved')
               AND json_extract(r.payload,'$.outcome')='recommend'
               AND (i.consumed IS NOT NULL OR i.seq IN (SELECT value FROM json_each(?4)))
               AND NOT EXISTS (SELECT 1 FROM events d WHERE d.run=r.run AND d.kind=?3
                 AND d.kind IN ('advisor.review.finished','advisor.handoff_included','advisor.handoff_resolved')
                 AND json_extract(d.payload,'$.message_seq')=i.seq)
             ORDER BY i.seq",
        )?
        .query_map(
            params![run, crate::review_handoff::FINISHED, RESOLVED, serde_json::to_string(delivering)?],
            |row| row.get(0),
        )?
        .collect::<rusqlite::Result<_>>()?)
}

/// The number has no open recommendation. Nothing is wrong with Core's work, so the cause says what to
/// do instead: a model that reads only `tool_arguments_invalid` repeats the call.
fn not_open(open: &[i64]) -> ToolDispatch {
    let named = if open.is_empty() {
        String::new()
    } else {
        let numbers: Vec<_> = open.iter().map(ToString::to_string).collect();
        format!(" Open: {}.", numbers.join(", "))
    };
    refused_because(
        ToolRefusalCode::HandoffNotOpen,
        "handoff_not_open",
        &format!("No open recommendation with this number.{named} Answer the person."),
    )
}

fn refused_because(code: ToolRefusalCode, reason: &str, cause: &str) -> ToolDispatch {
    refused_with(
        code,
        EffectRefusal {
            code: reason.to_owned(),
            stage: RESOLVE.name.to_owned(),
            cause: bounded_cause(cause),
        },
    )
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
        let open = open(tx, step.run, &[])?;
        return Ok(if open.contains(&input.message_seq) {
            refused_because(
                ToolRefusalCode::ToolArgumentsInvalid,
                "handoff_request_mismatch",
                "request_seq is not the request that carried this message. Leave request_seq out.",
            )
        } else {
            not_open(&open)
        });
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
            || previous.review_id != review_id
            || previous.effect_seq != input.effect_seq
            // The reason is not identity: a later wake may paraphrase it, and the first is kept.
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
            return Ok(refused_because(
                ToolRefusalCode::ToolArgumentsInvalid,
                "handoff_effect_mismatch",
                "effect_seq is not a completed effect of this recommendation. Leave effect_seq out.",
            ));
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
    description: "Record Core's disposition of an open Advisor recommendation: a delivered message that says answer_with resolve_handoff. Its event is the message_seq. Offered only while one is open. What a side agent answered the user directly is not a recommendation and needs no disposition. The runtime derives the frozen request, so leave request_seq omitted for a fresh disposition. Attach an effect sequence only for a completed effect already bound to this handoff.",
    parameters: r#"{"type":"object","properties":{"message_seq":{"type":"integer","minimum":1,"description":"The event of the delivered message that says answer_with resolve_handoff."},"request_seq":{"type":"integer","minimum":1,"description":"Optional assertion from a known native inclusion receipt. Omit for a fresh disposition and use the runtime's captured request."},"disposition":{"enum":["accepted","already_in_progress","declined","needs_evidence"]},"reason":{"type":"string","maxLength":512},"effect_seq":{"type":"integer","minimum":1,"description":"Optional completed effect already bound to this exact handoff."}},"required":["message_seq","disposition","reason"],"additionalProperties":false}"#,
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

    const RUN: &str = "handoff-identity";

    /// One resolve call from Core's turn `turn`, after everything already in the journal.
    fn resolve(tx: &Transaction, turn: &str, arguments: serde_json::Value) -> Result<std::result::Result<i64, ToolRefusalCode>> {
        let cause = crate::journal::append_test_fact(tx, RUN, "step.answered", 1, serde_json::json!({}))?;
        let step = StepContext { run: RUN, identity: "handoff-identity/turn", step: 0, turn, actor: "core", cause };
        let arguments = arguments.to_string();
        Ok(match resolve_handoff(tx, &step, &ToolCall { call_id: "c", name: "resolve_handoff", arguments: &arguments })? {
            ToolDispatch::Completed { output_json } => {
                let output: serde_json::Value = serde_json::from_str(&output_json)?;
                Ok(output["output"]["receipt_seq"].as_i64().ok_or_else(|| anyhow::anyhow!("no receipt: {output}"))?)
            }
            ToolDispatch::Refused { code } | ToolDispatch::RefusedWith { code, .. } => Err(code),
            _ => anyhow::bail!("resolve_handoff proposed work"),
        })
    }

    /// A recommendation has one resolution. Rewording it in a later turn returns the first
    /// receipt; changing the decision, request, review or effect is a conflict.
    #[test]
    fn a_handoff_is_resolved_once_across_turns() -> Result<()> {
        use crate::journal::append_test_fact;
        use serde_json::json;
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-handoff-{}-{nonce}", std::process::id()));
        std::fs::create_dir(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let start = serde_json::from_value(json!({
            "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": {"op": "start"}
        }))?;
        let tx = db.transaction()?;
        crate::journal::append_request(&tx, start)?;
        let message = append_test_fact(&tx, RUN, "agent.message", 1, json!({"from":"advisor","to":"core"}))?;
        let review = append_test_fact(&tx, RUN, crate::review_handoff::FINISHED, message, json!({
            "schema_version":1,"outcome":"recommend","review_id":"r1","message_seq":message,"recipient":"core"
        }))?;
        let reserve = |turn: &str| crate::journal::append_explicit(&tx, RUN, "turn.reserved", message, json!({"role":"core"}), crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Engine, cause: crate::run_facts::CauseRef::System("fixture"),
            subject: crate::run_facts::SubjectId::Turn(turn), turn: Some(turn), kind_version: 1,
        });
        let request = reserve("t1")?;
        tx.execute(
            "INSERT INTO inbox(run,seq,recipient,message,consumed) VALUES(?,?,'core','',?)",
            params![RUN, message, request],
        )?;
        let effect = |review_id: &str| append_test_fact(&tx, RUN, "effect.succeeded", request, json!({
            "op_id":"job","handoff":{"review_id":review_id,"message_seq":message}
        }));
        let (first_effect, second_effect) = (effect("r1")?, effect("r1")?);
        let decision = |disposition: &str, reason: &str, effect: Option<i64>| json!({
            "message_seq":message,"disposition":disposition,"reason":reason,"effect_seq":effect
        });
        let conflict = Err(ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict));

        let first = resolve(&tx, "t1", decision("accepted", "Test ranged combat", Some(first_effect)))?;
        assert!(first.is_ok(), "{first:?}");
        assert_eq!(resolve(&tx, "t2", decision("accepted", "Trying the ranged idea", Some(first_effect)))?, first);
        let mut asserted = decision("accepted", "Same again", Some(first_effect));
        asserted["request_seq"] = json!(request);
        assert_eq!(resolve(&tx, "t2", asserted)?, first);
        for (changed, effect) in [("declined", Some(first_effect)), ("accepted", Some(second_effect)), ("accepted", None)] {
            assert_eq!(resolve(&tx, "t2", decision(changed, "Test ranged combat", effect))?, conflict, "{changed} {effect:?}");
        }
        tx.execute_batch("SAVEPOINT changed")?;
        tx.execute(
            "UPDATE events SET payload=json_set(payload,'$.review_id','r2') WHERE run=? AND seq=?",
            params![RUN, review],
        )?;
        assert_eq!(resolve(&tx, "t2", decision("accepted", "Another review", Some(first_effect)))?, conflict);
        tx.execute_batch("ROLLBACK TO changed")?;
        let later = reserve("t3")?;
        tx.execute("UPDATE inbox SET consumed=? WHERE run=? AND seq=?", params![later, RUN, message])?;
        assert_eq!(resolve(&tx, "t2", decision("accepted", "Another request", Some(first_effect)))?, conflict);
        tx.execute_batch("ROLLBACK TO changed")?;

        let kept: Vec<String> = tx
            .prepare("SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind=?")?
            .query_map(params![RUN, RESOLVED], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?;
        assert_eq!(kept, ["Test ranged combat"], "one receipt with its original reason");
        drop(tx);
        drop(db);
        std::fs::remove_dir_all(&dir)?;
        Ok(())
    }

    /// One started journal and Core's open turn `t1`; the closure gets the reservation's number.
    fn with_core_turn(name: &str, check: impl FnOnce(&Transaction, i64) -> Result<()>) -> Result<()> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-handoff-{name}-{}-{nonce}", std::process::id()));
        std::fs::create_dir(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let start = serde_json::from_value(serde_json::json!({
            "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": {"op": "start"}
        }))?;
        let tx = db.transaction()?;
        crate::journal::append_request(&tx, start)?;
        #[cfg(feature = "public-edition")]
        crate::edition::test_pack_on(&tx, RUN)?;
        let reserved = append_explicit(&tx, RUN, "turn.reserved", 1, serde_json::json!({"role":"core"}), FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("fixture"),
            subject: SubjectId::Turn("t1"), turn: Some("t1"), kind_version: 1,
        })?;
        check(&tx, reserved)?;
        drop(tx);
        drop(db);
        std::fs::remove_dir_all(&dir)?;
        Ok(())
    }

    /// A finished review and its message to `recipient`, not delivered yet. Returns the message's number.
    fn review(tx: &Transaction, outcome: &str, recipient: &str) -> Result<i64> {
        use crate::journal::append_test_fact;
        let message = append_test_fact(tx, RUN, "agent.message", 1,
            serde_json::json!({"from":"advisor","to":recipient,"mode":"queue","summary":"Add seeds."}))?;
        append_test_fact(tx, RUN, crate::review_handoff::FINISHED, message, serde_json::json!({
            "schema_version":1,"outcome":outcome,"review_id":format!("r{message}"),"message_seq":message,"recipient":recipient
        }))?;
        tx.execute(
            "INSERT INTO inbox(run,seq,recipient,message,consumed) VALUES(?,?,?,'Add seeds.',NULL)",
            params![RUN, message, recipient],
        )?;
        Ok(message)
    }

    fn offered(tx: &Transaction, step: u32) -> Result<bool> {
        let key = crate::turn_steps::StepKey { run: RUN, turn: "t1", step };
        Ok(crate::tool_registry::ToolRegistry::new(crate::tool_registry::ToolSurface::WorkspaceAndAgent)
            .step_definitions(tx, &key, "core")?
            .iter()
            .any(|tool| tool.name == RESOLVE.name))
    }

    #[test]
    fn the_call_is_offered_only_while_a_delivered_recommendation_is_open() -> Result<()> {
        with_core_turn("offered", |tx, reserved| {
            assert!(!offered(tx, 0)?, "nothing was recommended");
            let (message, _, _) = (review(tx, "recommend", "core")?, review(tx, "no_change", "core")?, review(tx, "recommend", "visualizer")?);
            assert!(!offered(tx, 0)?, "queued, not delivered");
            // The request that carries it offers the call too: its mail is consumed only afterwards.
            tx.execute(
                "INSERT INTO turn_step_inbox(run,turn,step,events,content) VALUES(?,'t1',1,?,'')",
                params![RUN, format!("[{message}]")],
            )?;
            assert!(offered(tx, 1)?, "delivered with this step");
            tx.execute("UPDATE inbox SET consumed=? WHERE run=? AND seq=?", params![reserved, RUN, message])?;
            assert!(offered(tx, 2)?, "still open");
            assert_eq!(open(tx, RUN, &[])?, [message]);
            crate::journal::append_test_fact(tx, RUN, RESOLVED, message, serde_json::json!({"message_seq":message}))?;
            assert!(!offered(tx, 3)?, "answered");
            Ok(())
        })
    }

    /// The film's call: the number is the owner's own question to the Advisor.
    #[test]
    fn a_number_without_an_open_recommendation_says_what_to_do_instead() -> Result<()> {
        with_core_turn("closed", |tx, reserved| {
            let question = crate::journal::append_test_fact(tx, RUN, "input.received", 1, serde_json::json!({
                "id":"review","from":"owner","target":"side","expected_turn_id":null,
                "parts":[{"type":"text","text":"Name the strongest objection."}]
            }))?;
            let call = |arguments: serde_json::Value| -> Result<serde_json::Value> {
                let cause = crate::journal::append_test_fact(tx, RUN, "step.answered", 1, serde_json::json!({}))?;
                let step = StepContext { run: RUN, identity: "handoff-identity/t1", step: 0, turn: "t1", actor: "core", cause };
                let output = resolve_handoff(tx, &step, &ToolCall { call_id: "c", name: RESOLVE.name, arguments: &arguments.to_string() })?
                    .settled_output().ok_or_else(|| anyhow::anyhow!("not settled"))?;
                Ok(serde_json::from_str(&output)?)
            };
            let accept = |seq: i64| serde_json::json!({"message_seq":seq,"disposition":"accepted","reason":"It holds."});
            let refused = call(accept(question))?;
            assert_eq!((refused["code"].as_str(), refused["refusal"]["cause"].as_str()),
                (Some("handoff_not_open"), Some("No open recommendation with this number. Answer the person.")));

            let message = review(tx, "recommend", "core")?;
            tx.execute("UPDATE inbox SET consumed=? WHERE run=? AND seq=?", params![reserved.max(message) + 2, RUN, message])?;
            let named = call(accept(question))?;
            assert_eq!(named["refusal"]["cause"], format!("No open recommendation with this number. Open: {message}. Answer the person."));
            let mut wrong_request = accept(message);
            wrong_request["request_seq"] = serde_json::json!(1);
            let refused = call(wrong_request)?;
            assert_eq!((refused["code"].as_str(), refused["refusal"]["code"].as_str()),
                (Some("tool_arguments_invalid"), Some("handoff_request_mismatch")));
            Ok(())
        })
    }
}
