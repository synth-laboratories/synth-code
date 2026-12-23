//! Quiet side-turn outcomes (SYN-6706).
//!
//! A side agent that did not act on a wake ends its turn with exactly `ok`. That
//! reply is a settlement signal, not chat: the journal records it as a typed
//! `side.outcome` fact of outcome `quiet`, never as `message.completed`. The
//! Python projection keeps a display filter for journals written before this.
//!
//! A side agent's reply in a turn that already delivered a steer or notice
//! (`agent.message` / `agent.notice`) may recap what it did. A bare steer recap
//! settles as `acted` and retains its text in the journal. A reply with findings
//! stays chat.
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};

/// The journal kind for a side turn's settled outcome.
pub(crate) const SIDE_OUTCOME_KIND: &str = "side.outcome";

/// Built-in side-agent roles; a custom side agent is an open `side_agent` node instead.
const SHIPPED_SIDE_ROLES: [&str; 4] = ["side", "advisor", "manager", "visualizer"];

/// Replies that mean "checked, nothing to do" (compared trimmed, case-folded).
const QUIET_ACKNOWLEDGEMENTS: [&str; 2] = ["ok", "ok."];

/// What a side agent's activity row shows when its last reply was the quiet acknowledgement.
pub(crate) const QUIET_CHECK_SUMMARY: &str = "quiet check";

/// True when `text` is only the quiet acknowledgement: trimmed, any case, `ok` or `ok.`.
pub(crate) fn is_quiet_acknowledgement(text: &str) -> bool {
    let trimmed = text.trim();
    QUIET_ACKNOWLEDGEMENTS
        .iter()
        .any(|ack| trimmed.eq_ignore_ascii_case(ack))
}

/// True when a reply from `role` settles as a quiet outcome instead of a chat message.
/// Core and subagent replies are never quiet: a subagent's `ok` is its parent's answer.
pub(crate) fn is_quiet_side_reply(db: &Connection, run: &str, role: &str, text: &str) -> Result<bool> {
    Ok(is_quiet_acknowledgement(text) && is_side_role(db, run, role)?)
}

/// How a reply from `role` in `turn` settles: `None` is a chat message.
pub(crate) fn side_reply_outcome(
    db: &Connection,
    run: &str,
    turn: &str,
    role: &str,
    text: &str,
) -> Result<Option<SideOutcomeKind>> {
    if !is_side_role(db, run, role)? {
        return Ok(None);
    }
    if is_quiet_acknowledgement(text) {
        return Ok(Some(SideOutcomeKind::Quiet));
    }
    Ok(
        (is_steer_recap(text) && turn_delivered(db, run, turn, role)?)
            .then_some(SideOutcomeKind::Acted),
    )
}

/// The brief, single-sentence steer acknowledgments emitted by the public Manager.
fn is_steer_recap(text: &str) -> bool {
    let text = text.trim();
    let folded = text.to_ascii_lowercase();
    ["steered core to ", "steered core toward "]
        .into_iter()
        .filter_map(|prefix| folded.strip_prefix(prefix))
        .any(|body| {
            let body = body.trim_end_matches(['.', '!', '?']);
            !body.trim().is_empty() && !body.contains(['.', '!', '?', ';', '\n', '\r'])
        })
}

/// True when `role` already delivered a steer or notice from `turn`.
fn turn_delivered(db: &Connection, run: &str, turn: &str, role: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM fact_metadata m JOIN events f USING(run,seq)
           WHERE m.run=?1 AND m.turn=?2 AND f.kind IN ('agent.message','agent.notice')
             AND json_extract(f.payload,'$.from')=?3)",
        params![run, turn, role],
        |row| row.get(0),
    )?)
}

/// Built-in side roles, or an open custom `side_agent` node. Core and subagents are not.
fn is_side_role(db: &Connection, run: &str, role: &str) -> Result<bool> {
    if SHIPPED_SIDE_ROLES.contains(&role) {
        return Ok(true);
    }
    let kind: Option<String> = db
        .query_row(
            "SELECT json_extract(input,'$[1]') FROM nodes WHERE run=? AND id=?",
            params![run, role],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    Ok(kind.as_deref() == Some("side_agent"))
}

/// Closed set of side-turn outcomes recorded in the journal.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SideOutcomeKind {
    /// The agent checked and chose not to act; nothing is shown as chat.
    Quiet,
    /// The agent already delivered a steer or notice this turn and sent a bare recap.
    Acted,
}

/// The durable `side.outcome` payload: which agent, which turn, which reply.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SideOutcomeFact {
    pub(crate) outcome: SideOutcomeKind,
    pub(crate) role: String,
    pub(crate) turn: String,
    pub(crate) message_id: String,
    pub(crate) index: usize,
    /// The recap reply of an `acted` outcome, inline or as a blob; absent for `quiet`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) recap: Option<crate::turn_facts::StoredText>,
}

/// Use the adapter's current credential observation for each call. A later step
/// can retry after sign-in without a daemon restart or a stale negative cache.
pub(crate) fn credential_refusal(turn: &crate::step_loop::StepTurn<'_>, error: anyhow::Error) -> anyhow::Error {
    use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
    use crate::step_transport::StepTransportError;

    if turn.role != crate::step_loop::StepRole::Side {
        return error;
    }
    let Some(StepTransportError::Fault {
        fault, partial: None, output_observed: false,
    }) = error.downcast_ref::<StepTransportError>() else {
        return error;
    };
    if fault.code != FaultCode::SignedOut || !matches!(fault.stage, Stage::Admission) {
        return error;
    }
    let mut detail = fault.clone();
    detail.cause = format!(
        "side_route_credential_missing: role '{}' on route '{}': {}",
        turn.actor, turn.provider.id(), fault.cause,
    );
    EngineFault::from_provider("daemon", detail, FaultIds::turn(turn.run, turn.turn)).into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quiet_acknowledgement_matches_trimmed_ok_in_any_case() {
        for quiet in ["ok", "ok.", "OK", "Ok.", "  ok\n", "\tOK. "] {
            assert!(is_quiet_acknowledgement(quiet), "{quiet:?} should be quiet");
        }
        for loud in ["ok, I steered the core", "okay", "ok!", "", "not ok", "ok.."] {
            assert!(!is_quiet_acknowledgement(loud), "{loud:?} should not be quiet");
        }
    }

    #[test]
    fn only_side_roles_settle_quiet() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE nodes(run TEXT, id TEXT, input TEXT, state TEXT);
             CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, payload TEXT);
             CREATE TABLE fact_metadata(run TEXT, seq INTEGER, turn TEXT);",
        )?;
        db.execute(
            "INSERT INTO nodes VALUES('r','helper','[\"core\",\"subagent\",\"g\"]','open'),
                                     ('r','critic','[\"core\",\"side_agent\",\"g\"]','open')",
            [],
        )?;
        assert!(is_quiet_side_reply(&db, "r", "manager", "ok")?);
        assert!(is_quiet_side_reply(&db, "r", "critic", "OK.")?);
        assert!(!is_quiet_side_reply(&db, "r", "core", "ok")?);
        assert!(!is_quiet_side_reply(&db, "r", "helper", "ok")?, "subagent ok is an answer");
        assert!(!is_quiet_side_reply(&db, "r", "manager", "ok, steering")?);
        Ok(())
    }

    #[test]
    fn a_side_reply_after_a_steer_in_its_turn_is_an_acted_recap() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE nodes(run TEXT, id TEXT, input TEXT, state TEXT);
             CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, payload TEXT);
             CREATE TABLE fact_metadata(run TEXT, seq INTEGER, turn TEXT);
             INSERT INTO events VALUES('r',5,'agent.message','{"from":"manager"}'),
                                      ('r',6,'agent.notice','{"from":"advisor"}'),
                                      ('r',7,'tool.started','{"from":"manager"}');
             INSERT INTO fact_metadata VALUES('r',5,'steered'),('r',6,'noticed'),('r',7,'tooled');"#,
        )?;
        let recap = "Steered Core to check the baseline runner.";
        let outcome = |turn, role, text| side_reply_outcome(&db, "r", turn, role, text);
        assert_eq!(outcome("steered", "manager", recap)?, Some(SideOutcomeKind::Acted));
        assert_eq!(outcome("noticed", "advisor", recap)?, Some(SideOutcomeKind::Acted));
        assert_eq!(outcome("steered", "manager", "ok")?, Some(SideOutcomeKind::Quiet));
        assert_eq!(outcome("tooled", "manager", recap)?, None, "no steer: the reply is content");
        assert_eq!(outcome("steered", "core", recap)?, None, "core replies are always chat");
        assert_eq!(outcome("steered", "advisor", recap)?, None, "another agent's steer does not count");
        assert_eq!(
            outcome(
                "steered",
                "manager",
                "The held-out run uses a different split."
            )?,
            None,
            "a substantive reply after a steer remains chat"
        );
        assert_eq!(
            outcome(
                "steered",
                "manager",
                "Steered Core to check it. The held-out run also ran out of memory."
            )?,
            None,
            "a reply with a recap and an additional finding remains chat"
        );
        Ok(())
    }
}
