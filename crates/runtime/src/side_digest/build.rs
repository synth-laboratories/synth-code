//! Read one agent's digest from the journal, inside the caller's transaction.

use std::collections::BTreeMap;

use anyhow::{Context as _, Result};
use rusqlite::{Connection, params};

use rusqlite::OptionalExtension;
use serde::Deserialize;
use sha2::{Digest as _, Sha256};

use super::{
    Bounded, CORE_ROLE, Content, DIGEST_ROWS_MAX, Digest, Failure, GOAL_BYTES_MAX, Goal, JobRow,
    MonitorFire, MonitorRow, Notes, PROBE_REPEAT_MIN, PendingApproval, SOURCE_FACT_FIELDS_MAX, SOURCE_FACTS_MAX,
    SourceFactRow, TURN_TEXT_BYTES_MAX, ToolOutcome, ToolResult, ToolRow, TurnRow, TurnText,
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
const SOURCE_FACT: &str = "source.fact";
const PROBE_REFUSED: &str = crate::monitors::facts::MONITOR_PROBE_REFUSED;
/// Written by the probe-quarantine branch; matched by name so the digest reads it once it lands.
const PROBE_QUARANTINED: &str = "monitor.probe.quarantined";
/// Probe failure facts read per review, newest first; older ones fall outside the digest.
const PROBE_FACTS_SCAN_MAX: i64 = 1024;
const MEASUREMENT_KIND: &str = "measurement";
const SOURCE_FACT_SCAN_DEPTH_MAX: usize = 4;
const SOURCE_FACT_ROWS_SCAN_MAX: usize = 256;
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
        .map(failed_job)
        .collect::<Result<_>>()?;
    failures.extend(
        turns
            .iter()
            .filter(|turn| FAILED_PHASES.iter().any(|phase| turn.phase == phase.as_str()))
            .map(|turn| Failure::Turn { id: turn.id.clone(), role: turn.role.clone() }),
    );
    failures.extend(refused_calls_and_effects(db, run, since_seq)?);
    failures.extend(probe_failures(db, run, since_seq)?);
    let research_progress = if role == "manager" {
        command_health(db, run, since_seq, &mut failures)?
    } else { None };
    let failures = bound(failures, &mut truncated);
    let pending_approvals = bound(pending_approvals(db, run)?, &mut truncated);
    let monitors = bound(monitors(db, run)?, &mut truncated);
    let monitor_fires = bound(monitor_fires(db, run, since_seq)?, &mut truncated);
    let owner_controls = bound(super::owner_controls::read(db, run, since_seq, limit())?, &mut truncated);
    let source_facts = source_facts(db, run, since_seq, &mut truncated)?;
    let spend = super::spend::read(db, run, budget)?;
    let content = Content {
        goal: goal(db, run)?,
        recent_owner_requests: recent_owner_requests(db, run)?,
        turns,
        tool_calls,
        jobs,
        failures,
        research_progress,
        pending_approvals,
        budget: super::spend::state(role, spend),
        monitors,
        monitor_fires,
        owner_controls,
        source_facts,
        truncated,
    };
    let notes = notes(db, run, role, own_turn)?;
    Ok(Digest { role: role.to_owned(), since_seq, through_seq, content, spend, notes })
}

/// A plain job has no node: it is named as such rather than by its id or hash.
const UNNAMED_JOB: &str = "unnamed job";

/// `job.failed` as the Manager names it: node name, attempt, exit code, state, then the seq.
fn failed_job(job: &JobRow) -> Result<Failure> {
    let payload: serde_json::Value = serde_json::from_str(job.payload.get())?;
    let node = &payload["node"];
    // The name the jobs panel shows: the graph node, else the job's operation (02B qra7).
    let name = node["node_id"].as_str()
        .or_else(|| payload["operation"].as_str().filter(|operation| !operation.is_empty()))
        .unwrap_or(UNNAMED_JOB)
        .to_owned();
    let (attempt, exit_code) = (node["attempt"].as_u64(), payload["exit_code"].as_i64());
    let mut about = format!("{name} failed");
    if let Some(code) = exit_code {
        about.push_str(&format!(" with exit code {code}"));
    }
    if let Some(attempt) = attempt {
        about.push_str(&format!(" on attempt {attempt}"));
    }
    Ok(Failure::Job {
        about,
        name,
        attempt,
        exit_code,
        state: payload["state"].as_str().map(str::to_owned),
        seq: job.seq,
    })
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

// Keep the original objective and recent amendments separate. Never infer
// owner authorization from agent messages, summaries, or tool output.
pub(crate) fn recent_owner_requests(db: &Connection, run: &str) -> Result<Vec<(i64, Bounded)>> {
    let mut query = db.prepare(
        "SELECT seq,payload FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.from')=?
         AND json_extract(payload,'$.target')=? ORDER BY seq DESC LIMIT 4")?;
    let rows = query.query_map(params![run, INPUT_RECEIVED, OWNER, CORE_ROLE], |r| {
        Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
    })?;
    let mut requests = Vec::new();
    for row in rows {
        let (seq, raw) = row?;
        let received: Received = serde_json::from_str(&raw)?;
        let parts = received.parts.iter().filter_map(|p| match p {
            Part::Text { text } => Some(text.as_str()),
            _ => None,
        }).collect::<Vec<_>>();
        requests.push((seq, Bounded::new(&parts.join("\n"), GOAL_BYTES_MAX / 2)));
    }
    requests.reverse();
    Ok(requests)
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

// An approved launch is distinct from the eventual command exit. Denials remain binding.
fn command_health(db: &Connection, run: &str, since: i64, failures: &mut Vec<Failure>)
    -> Result<Option<super::ResearchProgress>> {
    let mut stmt = db.prepare(
        "SELECT seq,kind,json_extract(payload,'$.source'),json_extract(payload,'$.values.last'),
                json_extract(payload,'$.effect')
         FROM events WHERE run=?1 AND seq>?2 AND (kind='effect.denied' OR
           (kind='glyph.event' AND json_extract(payload,'$.source') GLOB 'command-*'
            AND json_extract(payload,'$.ids.name')='exit_status'
            AND json_type(payload,'$.values.last') IN ('integer','real')
            AND json_extract(payload,'$.values.last')!=0))
         ORDER BY seq DESC LIMIT ?3")?;
    let mut rows = stmt.query(params![run,since,limit()])?;
    while let Some(row) = rows.next()? {
        let seq = row.get(0)?;
        failures.push(if row.get::<_,String>(1)? == "effect.denied" {
            let advisor_message_seq = match row.get::<_, Option<String>>(4)? {
                None => None,
                Some(effect) => db.query_row(
                    "SELECT json_extract(h.payload,'$.message_seq') FROM turn_step_calls c
                     JOIN turn_steps s USING(run,turn,step) JOIN events h ON c.run=h.run
                     WHERE c.run=? AND c.effect_id=? AND c.name='command_run'
                       AND h.kind='advisor.handoff_resolved' AND h.seq<s.requested_seq
                       AND json_extract(h.payload,'$.disposition')='accepted'
                       AND json_extract(h.payload,'$.message_seq')=json_extract(c.arguments,'$.advisor_message_seq')",
                    params![run,effect], |r| r.get::<_, i64>(0),
                ).optional()?,
            };
            // Look across cadence boundaries without rescanning the full run.
            let recent_command_denials = db.query_row(
                "SELECT count(*) FROM events WHERE run=?1 AND seq BETWEEN ?2-512 AND ?2
                 AND kind='effect.denied' AND json_extract(payload,'$.effect') GLOB 'command-run-*'",
                params![run,seq], |r| r.get(0),
            )?;
            Failure::Denied { seq, advisor_message_seq, recent_command_denials }
        } else {
            Failure::CommandExit { seq, source: row.get(2)?, code: row.get::<_,f64>(3)? as i64 }
        });
    }
    let (last, fresh): (i64, i64) = db.query_row(
        "SELECT coalesce(max(seq),0),count(*) FILTER(WHERE seq>?2)
         FROM native_domain_events WHERE run=?1 AND kind=?3",
        params![run, since, crate::surface::native::MEASUREMENT_GRADE],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let (commands, after_grade): (i64, i64) = db.query_row(
        "SELECT count(*),count(*) FILTER(WHERE seq>?3)
         FROM events WHERE run=?1 AND seq>?2 AND kind='tool.finished'
         AND json_extract(payload,'$.role')='core' AND json_extract(payload,'$.target')='command_run'",
        params![run, since, last],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    Ok((last > 0 && (commands > 0 || fresh > 0)).then_some(super::ResearchProgress {
        last_measurement_seq: last, new_measurements: fresh, core_commands: commands,
        inspect_stall: after_grade >= 8,
    }))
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

/// Use settlement order to distinguish consecutive typed refusals from retries interrupted
/// by a different call. Count across review checkpoints, then select streaks ending in the window.
fn refused_calls_and_effects(db: &Connection, run: &str, since: i64) -> Result<Vec<Failure>> {
    let refused = crate::output_status::OutputStatus::Refused.as_str();
    // Reuse both event sets across streaks and fallback lookups. Inlining them
    // can rescan the full run for each settled call while the journal is locked.
    let mut statement = db.prepare(
        "WITH refused_effects AS MATERIALIZED (
             SELECT seq, json_extract(payload,'$.effect') AS effect,
                    json_extract(payload,'$.refusal.code') AS code,
                    json_extract(payload,'$.fault') AS fault,
                    json_extract(payload,'$.refusal.stage') AS stage,
                    coalesce(json_extract(payload,'$.refusal.cause'),json_extract(payload,'$.detail')) AS cause
             FROM events WHERE run=?1 AND kind=?2
         ), settled AS (
             SELECT e.seq,c.effect_id AS effect,nullif(trim(c.name),'') AS tool,
                    CASE WHEN json_valid(c.output) THEN c.output END AS output
             FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
             JOIN turn_step_calls c ON c.run=e.run AND c.turn=m.turn AND c.step=json_extract(e.payload,'$.step')
                  AND c.call_id=json_extract(e.payload,'$.call_id')
             WHERE e.run=?1 AND e.kind=?3
         ), outcomes AS MATERIALIZED (
             SELECT s.seq,s.effect,s.tool,
                    CASE WHEN json_extract(s.output,'$.status')=?7 THEN
                        coalesce(
                            CASE WHEN json_type(s.output,'$.refusal.code')='text'
                                 THEN nullif(json_extract(s.output,'$.refusal.code'),'') END,
                            r.code,
                            CASE WHEN json_type(s.output,'$.code')='text'
                                 THEN nullif(json_extract(s.output,'$.code'),'') END)
                    END AS class,
                    coalesce(CASE WHEN json_type(s.output,'$.refusal.stage')='text'
                                  THEN json_extract(s.output,'$.refusal.stage') END,r.stage) AS stage,
                    coalesce(CASE WHEN json_type(s.output,'$.refusal.cause')='text'
                                  THEN json_extract(s.output,'$.refusal.cause') END,r.cause) AS cause
             FROM settled s LEFT JOIN refused_effects r ON r.seq=(
                 SELECT max(seq) FROM refused_effects WHERE effect=s.effect AND seq<s.seq
             )
         ), numbered AS (
             SELECT *,row_number() OVER (ORDER BY seq)
                      -row_number() OVER (PARTITION BY tool,class ORDER BY seq) AS streak
             FROM outcomes
         ), streaks AS (
             SELECT max(seq) AS seq,count(*) AS repeat FROM numbered
             WHERE class IS NOT NULL AND tool IS NOT NULL GROUP BY tool,class,streak
         )
         SELECT o.seq,o.effect,o.tool,o.class,o.stage,o.cause,s.repeat,o.effect IS NULL
         FROM streaks s JOIN outcomes o USING(seq) WHERE s.seq>?4
         UNION ALL
         SELECT r.seq,r.effect,
                coalesce(
                    (SELECT nullif(trim(c.name),'') FROM turn_step_calls c
                     WHERE c.run=?1 AND c.effect_id=r.effect ORDER BY c.step DESC LIMIT 1),
                    (SELECT json_extract(p.payload,'$.action') FROM events p
                     WHERE p.run=?1 AND p.kind=?5 AND json_extract(p.payload,'$.effect')=r.effect
                     ORDER BY p.seq LIMIT 1)),
                coalesce(r.code,r.fault),r.stage,r.cause,1,0
         FROM refused_effects r WHERE r.seq>?4 AND NOT EXISTS (
             SELECT 1 FROM outcomes o WHERE o.effect=r.effect AND o.seq>r.seq
                   AND o.class IS NOT NULL AND o.tool IS NOT NULL
         )
         ORDER BY 1 LIMIT ?6",
    )?;
    let raw = statement
        .query_map(params![run, EFFECT_REFUSED, crate::turn_steps::TOOL_SETTLED, since, EFFECT_PROPOSED, limit(), refused], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
                r.get::<_, Option<String>>(4)?,
                r.get::<_, Option<String>>(5)?,
                r.get::<_, u64>(6)?,
                r.get::<_, bool>(7)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(raw
        .into_iter()
        .map(|(seq, effect, tool, class, stage, cause, repeat, immediate)| {
            let tool = bounded_field(tool.as_deref());
            let error_class = bounded_field(class.as_deref());
            let stage = bounded_field(stage.as_deref());
            let cause = bounded_field(cause.as_deref());
            if immediate {
                Failure::Tool {
                    seq, tool, error_class, stage, cause, repeat,
                }
            } else {
                Failure::Effect {
                    seq, effect: bounded_field(effect.as_deref()), tool, error_class, stage, cause, repeat,
                }
            }
        })
        .collect())
}

/// One window row of a probe failure fact, with the fields both fact kinds carry.
struct ProbeFact {
    seq: i64,
    quarantined: bool,
    monitor: String,
    code: Option<String>,
    exit_code: Option<i64>,
    stderr: Option<String>,
}

/// Probe refusals and quarantines in the window, one row per (monitor, code) that repeated
/// [`PROBE_REPEAT_MIN`] times or was quarantined, ordered by latest `seq` (SYN-6707).
fn probe_failures(db: &Connection, run: &str, since: i64) -> Result<Vec<Failure>> {
    let mut groups: Vec<Failure> = Vec::new();
    for fact in probe_facts(db, run, since)? {
        let found = groups.iter_mut().find(|row| {
            matches!(row, Failure::Probe { monitor, code, .. } if *monitor == fact.monitor && *code == fact.code)
        });
        match found {
            Some(Failure::Probe { seq, exit_code, stderr, quarantined, repeat, .. }) => {
                *seq = fact.seq;
                if !fact.quarantined {
                    *repeat = repeat.saturating_add(1);
                }
                *quarantined |= fact.quarantined;
                if fact.exit_code.is_some() {
                    *exit_code = fact.exit_code;
                }
                if fact.stderr.is_some() {
                    *stderr = fact.stderr;
                }
            }
            _ => groups.push(Failure::Probe {
                seq: fact.seq,
                monitor: fact.monitor,
                code: fact.code,
                exit_code: fact.exit_code,
                stderr: fact.stderr,
                quarantined: fact.quarantined,
                repeat: 1,
            }),
        }
    }
    groups.retain(|row| matches!(row, Failure::Probe { repeat, quarantined, .. } if *quarantined || *repeat >= PROBE_REPEAT_MIN));
    groups.sort_by_key(|row| match row {
        Failure::Probe { seq, .. } => *seq,
        _ => 0,
    });
    Ok(groups)
}

fn probe_facts(db: &Connection, run: &str, since: i64) -> Result<Vec<ProbeFact>> {
    let mut statement = db.prepare(
        "SELECT seq,kind,
         coalesce(json_extract(payload,'$.monitor_id'),json_extract(payload,'$.monitor'),json_extract(payload,'$.id')),
         coalesce(json_extract(payload,'$.error.code'),json_extract(payload,'$.failure.code')),
         coalesce(json_extract(payload,'$.error.exit_code'),json_extract(payload,'$.failure.exit_code')),
         coalesce(json_extract(payload,'$.error.stderr_preview'),json_extract(payload,'$.failure.stderr_tail[#-1]'),
                  json_extract(payload,'$.error.cause'))
         FROM events WHERE run=?1 AND kind IN (?2,?3) AND seq>?4 ORDER BY seq DESC LIMIT ?5",
    )?;
    let mut rows = statement
        .query_map(params![run, PROBE_REFUSED, PROBE_QUARANTINED, since, PROBE_FACTS_SCAN_MAX], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
                r.get::<_, Option<i64>>(4)?,
                r.get::<_, Option<String>>(5)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.reverse();
    Ok(rows
        .into_iter()
        .map(|(seq, kind, monitor, code, exit_code, stderr)| ProbeFact {
            seq,
            quarantined: kind == PROBE_QUARANTINED,
            monitor: bounded_field(monitor.as_deref()).unwrap_or_default(),
            code: bounded_field(code.as_deref()),
            exit_code,
            stderr: last_line(stderr.as_deref()),
        })
        .collect())
}

/// The last non-blank line of `text`, bounded.
fn last_line(text: Option<&str>) -> Option<String> {
    bounded_field(text?.lines().rev().find(|line| !line.trim().is_empty()))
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

#[derive(Default, Deserialize)]
struct SourceFactEnvelope {
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    dialect: Option<String>,
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    payload: serde_json::Value,
}

/// Recent `source.fact` entries in `(since, latest]`, bounded to the newest [`SOURCE_FACTS_MAX`]
/// rows and returned in ascending `seq` order (SYN-6640).
fn source_facts(
    db: &Connection,
    run: &str,
    since: i64,
    truncated: &mut bool,
) -> Result<Vec<SourceFactRow>> {
    let fetch_limit = i64::try_from(SOURCE_FACTS_MAX).unwrap_or(i64::MAX).saturating_add(1);
    let mut statement = db.prepare(
        "SELECT seq,payload FROM events WHERE run=?1 AND kind=?2 AND seq>?3
         ORDER BY seq DESC LIMIT ?4",
    )?;
    let mut raw = statement
        .query_map(params![run, SOURCE_FACT, since, fetch_limit], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if raw.len() > SOURCE_FACTS_MAX {
        raw.truncate(SOURCE_FACTS_MAX);
        *truncated = true;
    }
    raw.reverse();
    raw.into_iter().map(|(seq, payload)| summarize_source_fact(seq, &payload)).collect()
}

fn summarize_source_fact(seq: i64, payload: &str) -> Result<SourceFactRow> {
    let envelope: SourceFactEnvelope =
        serde_json::from_str(payload).context("side_digest_source_fact_invalid")?;
    let body = &envelope.payload;
    let phase = body.as_object().and_then(|map| string_field(map, &["phase", "search_phase"]));
    let status = body.as_object().and_then(|map| string_field(map, &["status"]));
    let (row_count, unmeasured_fields, fields_truncated) =
        if let Some(rows) = find_object_rows(body, 0) {
            let (count, fields, clipped) = summarize_object_rows(rows);
            (Some(count), fields, clipped)
        } else if envelope.kind.as_deref() == Some(MEASUREMENT_KIND) {
            let mut fields = BTreeMap::new();
            let mut clipped = false;
            collect_null_fields(body, "", 0, &mut fields, &mut clipped);
            (None, fields, clipped)
        } else {
            (None, BTreeMap::new(), false)
        };
    Ok(SourceFactRow {
        seq,
        source: bounded_field(envelope.source.as_deref()),
        dialect: bounded_field(envelope.dialect.as_deref()),
        kind: bounded_field(envelope.kind.as_deref()),
        phase,
        status,
        row_count,
        unmeasured_fields,
        fields_truncated,
    })
}

fn string_field(map: &serde_json::Map<String, serde_json::Value>, keys: &[&str]) -> Option<String> {
    keys.iter().find_map(|key| bounded_field(map.get(*key)?.as_str()))
}

fn is_object_row_array(items: &[serde_json::Value]) -> bool {
    !items.is_empty() && items.iter().take(SOURCE_FACT_ROWS_SCAN_MAX).all(serde_json::Value::is_object)
}

fn find_object_rows(value: &serde_json::Value, depth: usize) -> Option<&[serde_json::Value]> {
    if depth > SOURCE_FACT_SCAN_DEPTH_MAX {
        return None;
    }
    match value {
        serde_json::Value::Array(items) if is_object_row_array(items) => Some(items.as_slice()),
        serde_json::Value::Object(map) => {
            let mut keys: Vec<&str> = map.keys().map(String::as_str).collect();
            keys.sort_unstable();
            for key in &keys {
                if let Some(serde_json::Value::Array(items)) = map.get(*key)
                    && is_object_row_array(items)
                {
                    return Some(items.as_slice());
                }
            }
            for key in keys {
                if let Some(child @ serde_json::Value::Object(_)) = map.get(key)
                    && let Some(rows) = find_object_rows(child, depth + 1)
                {
                    return Some(rows);
                }
            }
            None
        }
        _ => None,
    }
}

fn insert_unmeasured(
    fields: &mut BTreeMap<String, u64>,
    key: &str,
    count: u64,
    clipped: &mut bool,
) {
    let Some(name) = bounded_field(Some(key)) else { return };
    if let Some(existing) = fields.get_mut(&name) {
        *existing = existing.saturating_add(count);
        return;
    }
    if fields.len() >= SOURCE_FACT_FIELDS_MAX {
        *clipped = true;
        return;
    }
    fields.insert(name, count);
}

fn summarize_object_rows(rows: &[serde_json::Value]) -> (u64, BTreeMap<String, u64>, bool) {
    let total_rows = u64::try_from(rows.len()).unwrap_or(u64::MAX);
    let sample = &rows[..rows.len().min(SOURCE_FACT_ROWS_SCAN_MAX)];
    let sample_len = u64::try_from(sample.len()).unwrap_or(u64::MAX);
    let mut stats: BTreeMap<&str, (bool, bool, u64)> = BTreeMap::new();
    for row in sample {
        let Some(object) = row.as_object() else { continue };
        for (key, value) in object {
            let entry = stats.entry(key.as_str()).or_insert((false, false, 0));
            if value.is_number() {
                entry.0 = true;
                entry.2 = entry.2.saturating_add(1);
            } else if value.is_null() {
                entry.1 = true;
            } else {
                entry.2 = entry.2.saturating_add(1);
            }
        }
    }
    let mut unmeasured = BTreeMap::new();
    let mut clipped = rows.len() > SOURCE_FACT_ROWS_SCAN_MAX;
    for (key, (has_number, has_null, present_non_null)) in stats {
        if !(has_number || has_null) {
            continue;
        }
        let missing = sample_len.saturating_sub(present_non_null);
        if missing > 0 {
            insert_unmeasured(&mut unmeasured, key, missing, &mut clipped);
        }
    }
    (total_rows, unmeasured, clipped)
}

fn collect_null_fields(
    value: &serde_json::Value,
    prefix: &str,
    depth: usize,
    fields: &mut BTreeMap<String, u64>,
    clipped: &mut bool,
) {
    if depth > SOURCE_FACT_SCAN_DEPTH_MAX {
        return;
    }
    let Some(map) = value.as_object() else { return };
    let mut keys: Vec<&str> = map.keys().map(String::as_str).collect();
    keys.sort_unstable();
    for key in keys {
        let path = if prefix.is_empty() { key.to_owned() } else { format!("{prefix}.{key}") };
        match &map[key] {
            serde_json::Value::Null => insert_unmeasured(fields, &path, 1, clipped),
            child @ serde_json::Value::Object(_) => {
                collect_null_fields(child, &path, depth + 1, fields, clipped);
            }
            _ => (),
        }
    }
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

#[test]
fn command_health_distinguishes_stalls_recovery_and_idle() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(r#"
        CREATE TABLE events(run,seq,kind,payload);
        CREATE VIEW native_domain_events AS SELECT * FROM events;
        INSERT INTO events VALUES
            ('r',1,'experiment.measurement.recorded','{}'),
            ('r',2,'effect.denied','{}'),
            ('r',3,'glyph.event','{"source":"command-1","ids":{"name":"exit_status"},"values":{"last":2}}'),
            ('r',4,'glyph.event','{"source":"command-2","ids":{"name":"exit_status"},"values":{"last":0}}');
    "#)?;
    for seq in 5..13 {
        db.execute(r#"INSERT INTO events VALUES('r',?,'tool.finished','{"role":"core","target":"command_run"}')"#,[seq])?;
    }
    let mut failures = Vec::new();
    let stalled = command_health(&db,"r",1,&mut failures)?.context("missing stall")?;
    assert!(stalled.inspect_stall);
    assert!(command_health(&db,"r",0,&mut Vec::new())?.context("early grade")?.inspect_stall);
    assert!(matches!(failures.as_slice(),[Failure::CommandExit{code:2,..},Failure::Denied{..}]));
    db.execute("INSERT INTO events VALUES('r',13,'experiment.measurement.recorded','{}')",[])?;
    assert!(!command_health(&db,"r",12,&mut failures)?.context("recovery")?.inspect_stall);
    assert!(command_health(&db,"r",13,&mut failures)?.is_none());
    Ok(())
}

#[test]
fn denial_cites_only_an_accepted_test_from_the_same_run() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(r#"
        CREATE TABLE events(run,seq,kind,payload);
        CREATE VIEW native_domain_events AS SELECT * FROM events;
        CREATE TABLE turn_step_calls(run,turn,step,effect_id,name,arguments);
        CREATE TABLE turn_steps(run,turn,step,requested_seq);
        INSERT INTO turn_steps VALUES('r','core',1,4);
        INSERT INTO turn_step_calls VALUES('r','core',1,'command-run-e','command_run','{"advisor_message_seq":1}');
        INSERT INTO events VALUES
            ('r',3,'advisor.handoff_resolved','{"message_seq":1,"disposition":"accepted"}'),
            ('r',4,'effect.denied','{"effect":"command-run-previous"}'),
            ('r',5,'effect.denied','{"effect":"command-run-e"}');
    "#)?;
    let mut failures = Vec::new();
    command_health(&db,"r",4,&mut failures)?;
    assert!(matches!(failures.as_slice(),[Failure::Denied{advisor_message_seq:Some(1),recent_command_denials:2,..}]));
    db.execute("UPDATE events SET run='other' WHERE seq=3",[])?;
    failures.clear();
    command_health(&db,"r",4,&mut failures)?;
    assert!(matches!(failures.as_slice(),[Failure::Denied{advisor_message_seq:None,..}]));
    Ok(())
}
