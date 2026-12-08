//! Read one agent's digest from the journal, inside the caller's transaction.

use anyhow::{Context as _, Result};
use rusqlite::{Connection, params};

use rusqlite::OptionalExtension;
use serde::Deserialize;
use sha2::{Digest as _, Sha256};

use super::{
    Bounded, CORE_ROLE, Content, DIGEST_ROWS_MAX, Digest, Failure, GOAL_BYTES_MAX, Goal, JobRow,
    MonitorFire, MonitorRow, Notes, PendingApproval, TURN_TEXT_BYTES_MAX, ToolOutcome, ToolResult,
    ToolRow, TurnRow, TurnText,
};
use engine_core::input_queue::Part;
use crate::provider_approval::ApprovalPhase;
use crate::turn_actor::JobPhase;
use crate::wakes::WAKE_FIRED;

const JOB_FINISHED: &str = "job.finished";
const JOB_FAILED: &str = "job.failed";
const TOOL_FINISHED: &str = "tool.finished";
const TURN_FINISHED: &str = "turn.finished";
const INPUT_RECEIVED: &str = "input.received";
const EFFECT_PROPOSED: &str = "effect.proposed";
const EFFECT_REFUSED: &str = "effect.refused";
const OWNER: &str = "owner";
const MONITOR_KEY_PREFIX: &str = "monitor:";
/// Settled phases that mean the turn failed (not cancelled): refused or unknown outcome.
const FAILED_PHASES: [JobPhase; 2] = [JobPhase::Refused, JobPhase::Unknown];

/// One more than the bound, so a full list reports truncation.
fn limit() -> i64 {
    i64::try_from(DIGEST_ROWS_MAX).unwrap_or(i64::MAX).saturating_add(1)
}

/// `role`'s digest of `run` for the window `(since_seq, latest]`. `own_turn` (the turn
/// being reviewed) is never its own previous notes.
pub(crate) fn build(
    db: &Connection,
    run: &str,
    role: &str,
    since_seq: i64,
    own_turn: &str,
    budget: Option<crate::profile_agents::SpendBudget>,
) -> Result<Digest> {
    let through_seq: i64 = db.query_row(
        "SELECT coalesce(max(seq),0) FROM events WHERE run=?",
        [run],
        |r| r.get(0),
    )?;
    let mut truncated = false;
    let turns = bound(turns(db, run, role, since_seq)?, &mut truncated);
    let tool_calls = bound(tool_calls(db, run, role, since_seq)?, &mut truncated);
    let jobs = bound(jobs(db, run, since_seq)?, &mut truncated);
    let mut failures: Vec<Failure> = jobs
        .iter()
        .filter(|job| job.kind == JOB_FAILED)
        .map(|job| Failure::Job { seq: job.seq })
        .collect();
    failures.extend(
        turns
            .iter()
            .filter(|turn| FAILED_PHASES.iter().any(|phase| turn.phase == phase.as_str()))
            .map(|turn| Failure::Turn { id: turn.id.clone(), role: turn.role.clone() }),
    );
    failures.extend(refused_effects(db, run, since_seq)?);
    let failures = bound(failures, &mut truncated);
    let pending_approvals = bound(pending_approvals(db, run)?, &mut truncated);
    let monitors = bound(monitors(db, run)?, &mut truncated);
    let monitor_fires = bound(monitor_fires(db, run, since_seq)?, &mut truncated);
    let spend = super::spend::read(db, run, budget)?;
    let content = Content {
        goal: goal(db, run)?,
        turns,
        tool_calls,
        jobs,
        failures,
        pending_approvals,
        budget: super::spend::state(spend),
        monitors,
        monitor_fires,
        truncated,
    };
    let notes = notes(db, run, role, own_turn)?;
    Ok(Digest { role: role.to_owned(), since_seq, through_seq, content, spend, notes })
}

/// Keep at most [`DIGEST_ROWS_MAX`] rows, noting when more matched.
fn bound<T>(mut rows: Vec<T>, truncated: &mut bool) -> Vec<T> {
    if rows.len() > DIGEST_ROWS_MAX {
        rows.truncate(DIGEST_ROWS_MAX);
        *truncated = true;
    }
    rows
}

fn turns(db: &Connection, run: &str, role: &str, since: i64) -> Result<Vec<TurnRow>> {
    let mut statement = db.prepare(
        "SELECT t.id,t.role,j.phase,t.result FROM turns t JOIN jobs j USING(run,id)
         WHERE t.run=?1 AND t.role<>?2 AND (j.seq>?3 OR EXISTS(
             SELECT 1 FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
             WHERE e.run=t.run AND m.turn=t.id AND e.kind=?4 AND e.seq>?3))
         ORDER BY j.seq LIMIT ?5",
    )?;
    let raw = statement
        .query_map(params![run, role, since, TURN_FINISHED, limit()], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?, r.get::<_, Option<String>>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    raw.into_iter()
        .map(|(id, role, phase, result)| Ok(TurnRow { id, role, phase, final_text: turn_text(result)? }))
        .collect()
}

/// The settled receipt's final message, bounded.
fn turn_text(result: Option<String>) -> Result<TurnText> {
    let Some(result) = result else { return Ok(TurnText::NoFinal) };
    let raw = serde_json::value::RawValue::from_string(result)?;
    Ok(crate::advice::final_text(&raw)
        .map_or(TurnText::NoFinal, |text| TurnText::Final(Bounded::new(&text, TURN_TEXT_BYTES_MAX))))
}

#[derive(Deserialize)]
struct Received {
    parts: Vec<Part>,
}

/// The first owner input to the core role: its text parts, joined and bounded.
fn goal(db: &Connection, run: &str) -> Result<Goal> {
    let payload: Option<String> = db
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.from')=?3
             AND json_extract(payload,'$.target')=?4 ORDER BY seq LIMIT 1",
            params![run, INPUT_RECEIVED, OWNER, CORE_ROLE],
            |r| r.get(0),
        )
        .optional()?;
    let Some(payload) = payload else { return Ok(Goal::NotGiven) };
    let received: Received = serde_json::from_str(&payload).context("side_digest_goal_input_invalid")?;
    let text: Vec<&str> = received
        .parts
        .iter()
        .filter_map(|part| match part {
            Part::Text { text } => Some(text.as_str()),
            Part::Blob { .. } => None,
        })
        .collect();
    Ok(Goal::Given(Bounded::new(&text.join("\n"), GOAL_BYTES_MAX)))
}

fn tool_calls(db: &Connection, run: &str, role: &str, since: i64) -> Result<Vec<ToolRow>> {
    // A Temper stepped call's real input and tool name live in its `turn_step_calls` row
    // (same turn, call id = the tool fact's `tool_id`); the fact itself carries a coarse
    // category (`command`/`read`/`patch`) as `kind` and the tool name as `target`.
    let mut statement = db.prepare(
        "SELECT e.seq,t.role,coalesce(json_extract(e.payload,'$.name'),json_extract(e.payload,'$.tool'),json_extract(e.payload,'$.kind')),
         e.payload,
         (SELECT json_array(c.name,c.arguments) FROM turn_step_calls c
          WHERE c.run=e.run AND c.turn=m.turn AND c.call_id=json_extract(e.payload,'$.tool_id')
          ORDER BY c.step DESC LIMIT 1)
         FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         JOIN turns t ON t.run=e.run AND t.id=m.turn
         WHERE e.run=?1 AND e.kind=?2 AND e.seq>?3 AND t.role<>?4 ORDER BY e.seq LIMIT ?5",
    )?;
    let raw = statement
        .query_map(params![run, TOOL_FINISHED, since, role, limit()], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, Option<String>>(4)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    raw.into_iter()
        .map(|(seq, role, tool, payload, stepped)| {
            let call: ToolCall = serde_json::from_str(&payload).context("side_digest_tool_row_invalid")?;
            // A stepped call's row names its real tool (`workspace_evaluate`), not the fact's
            // kind (`command`), so repeats of one tool read as one tool.
            let (tool, arguments_digest) = match stepped {
                Some(stepped) => {
                    let (name, arguments): (String, String) =
                        serde_json::from_str(&stepped).context("side_digest_stepped_call_invalid")?;
                    let arguments_digest = stepped_arguments_digest(&name, &arguments)?;
                    let tool = if name.trim().is_empty() { tool } else { Some(name) };
                    (tool, Some(arguments_digest))
                }
                None => (tool, call.arguments_digest()?),
            };
            Ok(ToolRow { seq, role, tool, arguments_digest, result: call.result() })
        })
        .collect()
}

/// sha256 of a stepped call's canonical `{name, arguments}` (keys sorted at every depth), so
/// two calls of one tool on different inputs differ and repeats of one call match. Arguments
/// the provider sent as non-JSON text are hashed verbatim under `arguments_text`.
fn stepped_arguments_digest(name: &str, arguments: &str) -> Result<String> {
    let scope = match serde_json::from_str::<serde_json::Value>(arguments) {
        Ok(parsed) => serde_json::json!({"name": name, "arguments": parsed}),
        Err(_) => serde_json::json!({"name": name, "arguments_text": arguments}),
    };
    sha256_canonical(&scope)
}

fn sha256_canonical(scope: &serde_json::Value) -> Result<String> {
    let bytes = crate::provider_receipt::canonical(scope)?;
    Ok(format!("{:x}", Sha256::digest(bytes.get().as_bytes())))
}

/// The fields of a `tool.finished` payload the digest reads.
#[derive(Deserialize)]
struct ToolCall {
    kind: Option<String>,
    target: Option<String>,
    #[serde(default)]
    actions: serde_json::Value,
    outcome: Option<ToolOutcome>,
    exit_code: Option<i32>,
}

impl ToolCall {
    /// sha256 of the canonical call scope; `None` when the row names no target.
    fn arguments_digest(&self) -> Result<Option<String>> {
        let Some(target) = self.target.as_deref() else { return Ok(None) };
        let scope = serde_json::json!({"kind": self.kind, "target": target, "actions": self.actions});
        Ok(Some(sha256_canonical(&scope)?))
    }

    fn result(&self) -> ToolResult {
        self.outcome.map_or(ToolResult::NotReported, |outcome| ToolResult::Reported { outcome, exit_code: self.exit_code })
    }
}

fn jobs(db: &Connection, run: &str, since: i64) -> Result<Vec<JobRow>> {
    let mut statement = db.prepare(
        "SELECT seq,kind,payload FROM events WHERE run=?1 AND kind IN (?2,?3) AND seq>?4
         ORDER BY seq LIMIT ?5",
    )?;
    let raw = statement
        .query_map(params![run, JOB_FINISHED, JOB_FAILED, since, limit()], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    raw.into_iter()
        .map(|(seq, kind, payload)| Ok(JobRow { seq, kind, payload: serde_json::value::RawValue::from_string(payload)? }))
        .collect()
}

fn bounded_field(raw: Option<&str>) -> Option<String> {
    let value = crate::effect_refusal::bounded_cause(raw?);
    (!value.is_empty()).then_some(value)
}

/// Refused effects in the window (SYN-6426, SYN-6430), each with its proposing tool, its typed
/// error class, its typed stage and bounded cause, and its repeat count over the whole run
/// (same tool, same class).
fn refused_effects(db: &Connection, run: &str, since: i64) -> Result<Vec<Failure>> {
    let mut statement = db.prepare(
        "WITH refused AS (
             SELECT r.seq, json_extract(r.payload,'$.effect') AS effect,
             coalesce(json_extract(r.payload,'$.refusal.code'),json_extract(r.payload,'$.fault')) AS class,
             json_extract(r.payload,'$.refusal.stage') AS stage,
             coalesce(json_extract(r.payload,'$.refusal.cause'),json_extract(r.payload,'$.detail')) AS cause,
             coalesce(
                 (SELECT nullif(trim(c.name),'') FROM turn_step_calls c
                  WHERE c.run=r.run AND c.effect_id=json_extract(r.payload,'$.effect')
                  ORDER BY c.step DESC LIMIT 1),
                 (SELECT json_extract(p.payload,'$.action') FROM events p
                  WHERE p.run=r.run AND p.kind=?2 AND json_extract(p.payload,'$.effect')=json_extract(r.payload,'$.effect')
                  ORDER BY p.seq LIMIT 1)) AS tool
             FROM events r WHERE r.run=?1 AND r.kind=?3)
         SELECT a.seq,a.effect,a.tool,a.class,a.stage,a.cause,
         (SELECT count(*) FROM refused b WHERE b.seq<=a.seq AND b.tool IS a.tool AND b.class IS a.class)
         FROM refused a WHERE a.seq>?4 ORDER BY a.seq LIMIT ?5",
    )?;
    let raw = statement
        .query_map(params![run, EFFECT_PROPOSED, EFFECT_REFUSED, since, limit()], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
                r.get::<_, Option<String>>(4)?,
                r.get::<_, Option<String>>(5)?,
                r.get::<_, u64>(6)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(raw
        .into_iter()
        .map(|(seq, effect, tool, class, stage, cause, repeat)| Failure::Effect {
            seq,
            effect: bounded_field(effect.as_deref()),
            tool: bounded_field(tool.as_deref()),
            error_class: bounded_field(class.as_deref()),
            stage: bounded_field(stage.as_deref()),
            cause: bounded_field(cause.as_deref()),
            repeat,
        })
        .collect())
}

fn pending_approvals(db: &Connection, run: &str) -> Result<Vec<PendingApproval>> {
    let mut statement = db.prepare(
        "SELECT turn,request FROM provider_approvals WHERE run=?1 AND phase=?2
         ORDER BY seq LIMIT ?3",
    )?;
    let rows = statement
        .query_map(params![run, ApprovalPhase::Pending.as_str(), limit()], |r| {
            Ok(PendingApproval::Provider { turn: r.get(0)?, request: r.get(1)? })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut stepped = db.prepare(
        "SELECT c.turn,c.call_id,c.name,
         (SELECT max(e.seq) FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
          WHERE e.run=c.run AND e.kind=?4 AND m.turn=c.turn AND json_extract(e.payload,'$.call_id')=c.call_id)
         FROM turn_step_calls c WHERE c.run=?1 AND c.state=?2
         ORDER BY c.turn,c.step,c.ordinal LIMIT ?3",
    )?;
    let stepped = stepped
        .query_map(
            params![run, crate::turn_steps::CALL_AWAITING_APPROVAL, limit(), crate::turn_steps::TOOL_APPROVAL_PENDING],
            |r| {
                Ok(PendingApproval::Stepped {
                    turn: r.get(0)?,
                    call_id: r.get(1)?,
                    tool: r.get(2)?,
                    requested_seq: r.get(3)?,
                })
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows.into_iter().chain(stepped).collect())
}

fn monitors(db: &Connection, run: &str) -> Result<Vec<MonitorRow>> {
    let mut statement = db.prepare(
        "SELECT id,owner_role,coalesce(json_extract(state,'$.fire_count'),0) FROM monitors_v1
         WHERE run=?1 ORDER BY id LIMIT ?2",
    )?;
    let rows = statement
        .query_map(params![run, limit()], |r| {
            Ok(MonitorRow { id: r.get(0)?, owner: r.get(1)?, fire_count: r.get(2)? })
        })?
        .collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

fn monitor_fires(db: &Connection, run: &str, since: i64) -> Result<Vec<MonitorFire>> {
    let mut statement = db.prepare(
        "SELECT seq,json_extract(payload,'$.role'),json_extract(payload,'$.key') FROM events
         WHERE run=?1 AND kind=?2 AND seq>?3 AND json_extract(payload,'$.key') LIKE ?4 || '%'
         ORDER BY seq LIMIT ?5",
    )?;
    let rows = statement
        .query_map(params![run, WAKE_FIRED, since, MONITOR_KEY_PREFIX, limit()], |r| {
            Ok(MonitorFire { seq: r.get(0)?, role: r.get(1)?, key: r.get(2)? })
        })?
        .collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

/// The final message of `role`'s latest settled turn that has one (a skipped turn has
/// none), excluding `own_turn`.
fn notes(db: &Connection, run: &str, role: &str, own_turn: &str) -> Result<Notes> {
    let mut statement = db.prepare(
        "SELECT t.id,t.result FROM turns t JOIN jobs j USING(run,id)
         WHERE t.run=?1 AND t.role=?2 AND t.id<>?3 AND t.result IS NOT NULL
         ORDER BY j.seq DESC LIMIT ?4",
    )?;
    let rows = statement
        .query_map(params![run, role, own_turn, limit()], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (turn, result) in rows {
        let raw = serde_json::value::RawValue::from_string(result)?;
        if let Some(text) = crate::advice::final_text(&raw) {
            return Ok(Notes::Previous { turn, text });
        }
    }
    Ok(Notes::None)
}
