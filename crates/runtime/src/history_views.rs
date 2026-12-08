//! Run-scoped reads for the terminal's status, roles, checkpoints and pending edits.

use crate::agent_tools_legacy::MonitorState;
use crate::profiles::Profile;
use crate::topology::NodePhase;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{EffectPhase, Input};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::{Deserialize, Serialize};

const ITEMS_MAX: usize = 1000;

#[derive(Serialize)]
pub(crate) struct OwnerView {
    runs: Vec<String>,
    cursor: u64,
    phase: String,
    profile_revision: Option<String>,
    profile: Option<Profile>,
    checkpoint: Option<Checkpoint>,
    context_usage: ContextUsage,
    nodes: Vec<Node>,
    pending_effects: Vec<PendingEffect>,
}

#[derive(Serialize)]
struct Checkpoint {
    id: String,
    through: u64,
    summary: String,
    seq: u64,
}

#[derive(Serialize)]
struct Node {
    id: String,
    parent: String,
    class: String,
    state: String,
}

#[derive(Serialize)]
struct ContextUsage {
    reserved_context_bytes: Option<u64>,
    last_report: Option<ContextReport>,
}

#[derive(Serialize)]
struct ContextReport {
    seq: u64,
    input_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    output_tokens: Option<u64>,
    reasoning_tokens: Option<u64>,
}

fn reported_tokens(row: &Row<'_>, column: usize) -> rusqlite::Result<Option<u64>> {
    Ok(row
        .get::<_, Option<String>>(column)?
        .and_then(|encoded| encoded.parse().ok()))
}

fn context_usage(db: &Connection, run: &str) -> Result<ContextUsage> {
    let reserved_context_bytes = db
        .query_row(
            "SELECT json_extract(payload,'$.context_ref.bytes') FROM events
             WHERE run=?1 AND kind='turn.reserved' AND json_extract(payload,'$.role')='core'
             ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let last_report = db
        .query_row(
            "WITH turns_report AS (
                SELECT seq,json_extract(payload,'$.usage') AS usage FROM events
                WHERE run=?1 AND kind='turn.finished'
                  AND json_extract(payload,'$.role')='core'
                  AND json_type(payload,'$.usage')='object'
                ORDER BY seq DESC LIMIT 1
             ), steps_report AS (
                SELECT s.answered_seq AS seq,json_extract(s.receipt,'$.usage') AS usage
                FROM turn_steps s JOIN turns t ON t.run=s.run AND t.id=s.turn
                WHERE s.run=?1 AND t.role='core' AND s.answered_seq IS NOT NULL
                  AND json_type(s.receipt,'$.usage')='object'
                ORDER BY s.answered_seq DESC LIMIT 1
             )
             SELECT seq,
                    usage -> '$.input_tokens',
                    usage -> '$.input_tokens_details.cached_tokens',
                    usage -> '$.output_tokens',
                    usage -> '$.output_tokens_details.reasoning_tokens'
             FROM (SELECT * FROM turns_report UNION ALL SELECT * FROM steps_report)
             ORDER BY seq DESC LIMIT 1",
            [run],
            |row| {
                Ok(ContextReport {
                    seq: row.get(0)?,
                    input_tokens: reported_tokens(row, 1)?,
                    cached_tokens: reported_tokens(row, 2)?,
                    output_tokens: reported_tokens(row, 3)?,
                    reasoning_tokens: reported_tokens(row, 4)?,
                })
            },
        )
        .optional()?;
    Ok(ContextUsage {
        reserved_context_bytes,
        last_report,
    })
}

pub(crate) fn read(
    db: &Connection,
    run: &str,
    checkpoint_id: Option<&str>,
) -> Result<crate::journal_reply::CommandReply> {
    let (cursor, phase) = db.query_row(
        "SELECT (SELECT MAX(seq) FROM events WHERE run=?1),phase FROM run_state WHERE run=?1",
        [run],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let profile = db
        .query_row(
            "SELECT rev,config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    let (profile_revision, profile) = match profile {
        Some((rev, raw)) => (
            Some(rev),
            Some(crate::role_migration::profile(&raw).context("invalid_stored_profile")?),
        ),
        None => (None, None),
    };
    let checkpoint = db
        .query_row(
            &format!(
                "{} WHERE c.run=?1 AND (?2 IS NULL OR c.id=?2) ORDER BY c.seq DESC LIMIT 1",
                crate::stream::CHECKPOINT_READ
            ),
            params![run, checkpoint_id],
            |row| {
                Ok(Checkpoint {
                    id: row.get(0)?,
                    through: row.get(1)?,
                    summary: row.get(2)?,
                    seq: row.get(3)?,
                })
            },
        )
        .optional()?;
    let runs = db
        .prepare("SELECT run FROM runs ORDER BY rowid DESC LIMIT ?")?
        .query_map([ITEMS_MAX + 1], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    let nodes = db
        .prepare(
            "SELECT n.id,n.parent,json_extract(e.payload,'$.class'),n.state FROM nodes n
         JOIN events e ON e.run=n.run AND e.seq=n.opened
         WHERE n.run=? AND e.kind='node.opened' ORDER BY n.opened LIMIT ?",
        )?
        .query_map(params![run, ITEMS_MAX + 1], |row| {
            Ok(Node {
                id: row.get(0)?,
                parent: row.get(1)?,
                class: row.get(2)?,
                state: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let pending_effects = pending(db, run)?;
    ensure!(runs.len() <= ITEMS_MAX, "owner_view_runs_limit");
    ensure!(nodes.len() <= ITEMS_MAX, "owner_view_nodes_limit");
    Ok(crate::journal_reply::CommandReply::from(OwnerView {
        runs,
        cursor,
        phase,
        profile_revision,
        profile,
        checkpoint,
        context_usage: context_usage(db, run)?,
        nodes,
        pending_effects,
    }))
}

/// One file effect awaiting the owner, in journal (proposal) order.
#[derive(Serialize)]
pub(crate) struct PendingEffect {
    effect_id: String,
    digest: String,
    /// The step call's tool name, or `owner_edit` / `turn_edit` when no step call proposed it.
    tool: String,
    path: String,
    action: crate::files::Action,
    bytes: u64,
    phase: String,
    proposed_seq: u64,
    proposed_at: Option<String>,
    run: String,
    turn: Option<String>,
    step: Option<u32>,
    call_id: Option<String>,
}

fn pending(db: &Connection, run: &str) -> Result<Vec<PendingEffect>> {
    let rows = db
        .prepare(
            "SELECT e.id,e.digest,e.name,f.action,length(CAST(e.body AS BLOB)),e.phase,
                    d.origin_seq,t.at,COALESCE(c.turn,d.turn),
                    COALESCE(c.name,CASE WHEN d.turn IS NULL THEN 'owner_edit' ELSE 'turn_edit' END),
                    c.step,c.call_id
             FROM effects e JOIN file_actions f USING(run,id) JOIN effect_delivery d USING(run,id)
             LEFT JOIN event_time t ON t.run=e.run AND t.seq=d.origin_seq
             LEFT JOIN turn_step_calls c ON c.run=e.run AND c.effect_id=e.id
             WHERE e.run=?1 AND e.phase IN (?3,?4) ORDER BY d.origin_seq LIMIT ?2",
        )?
        .query_map(
            params![
                run,
                ITEMS_MAX + 1,
                EffectPhase::Proposed.as_str(),
                EffectPhase::Approved.as_str()
            ],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, u64>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, u64>(6)?,
                    row.get::<_, Option<String>>(7)?,
                    row.get::<_, Option<String>>(8)?,
                    row.get::<_, String>(9)?,
                    row.get::<_, Option<u32>>(10)?,
                    row.get::<_, Option<String>>(11)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ensure!(rows.len() <= ITEMS_MAX, "owner_view_effects_limit");
    rows.into_iter()
        .map(
            |(
                effect_id,
                digest,
                path,
                action,
                bytes,
                phase,
                proposed_seq,
                proposed_at,
                turn,
                tool,
                step,
                call_id,
            )| {
                Ok(PendingEffect {
                    effect_id,
                    digest,
                    tool,
                    path,
                    action: serde_json::from_str(&action).context("invalid_stored_action")?,
                    bytes,
                    phase,
                    proposed_seq,
                    proposed_at,
                    run: run.to_owned(),
                    turn,
                    step,
                    call_id,
                })
            },
        )
        .collect()
}

/// Largest decision page `approvals.list` serves.
pub(crate) const APPROVALS_PAGE_MAX: u64 = engine_core::limits::APPROVALS_PAGE_MAX;

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Decision {
    Approved,
    Denied,
}

/// One owner (or cancellation) decision on a file effect.
#[derive(Serialize)]
pub(crate) struct DecisionEntry {
    seq: u64,
    effect_id: String,
    decision: Decision,
    actor: String,
    at: Option<String>,
    digest: Option<String>,
    path: Option<String>,
    cancelled_by: Option<String>,
}

/// Pending effects plus a page of decisions, read straight from the journal.
#[derive(Serialize)]
pub(crate) struct ApprovalsList {
    run: String,
    pending: Vec<PendingEffect>,
    decisions: Vec<DecisionEntry>,
    next_after: Option<u64>,
}

/// `approvals.list`: works for any run in the journal, attached or not. Without
/// `after` it returns the most recent `limit` decisions; with `after` the next
/// `limit` decisions whose seq is greater. Decisions are always in journal order.
pub(crate) fn approvals_list(
    db: &Connection,
    run: &str,
    after: Option<u64>,
    limit: u64,
) -> Result<ApprovalsList> {
    ensure!(
        (1..=APPROVALS_PAGE_MAX).contains(&limit),
        crate::domain_refusal::DomainRefusalCode::InvalidPageLimit.range(
            Some(run),
            "approvals_limit",
            1,
            APPROVALS_PAGE_MAX,
            limit
        )
    );
    let pending = pending(db, run)?;
    // Old facts predate actor/at/digest/path; fall back to event_time and the effect row.
    let sql = "SELECT ev.seq,json_extract(ev.payload,'$.effect'),ev.kind,
                      COALESCE(json_extract(ev.payload,'$.actor'),
                               CASE WHEN json_extract(ev.payload,'$.cancelled_by') IS NULL
                                    THEN 'local_owner' ELSE 'engine' END),
                      COALESCE(json_extract(ev.payload,'$.at'),t.at),
                      COALESCE(json_extract(ev.payload,'$.digest'),e.digest),
                      COALESCE(json_extract(ev.payload,'$.path'),e.name),
                      json_extract(ev.payload,'$.cancelled_by')
               FROM events ev
               LEFT JOIN event_time t ON t.run=ev.run AND t.seq=ev.seq
               LEFT JOIN effects e ON e.run=ev.run AND e.id=json_extract(ev.payload,'$.effect')
               WHERE ev.run=?1 AND ev.kind IN ('effect.approved','effect.denied')";
    let ordered = match after {
        Some(_) => format!("{sql} AND ev.seq>?2 ORDER BY ev.seq LIMIT ?3"),
        None => format!(
            "SELECT * FROM ({sql} AND ?2 IS NULL ORDER BY ev.seq DESC LIMIT ?3) ORDER BY 1"
        ),
    };
    let decisions = db
        .prepare(&ordered)?
        .query_map(params![run, after, limit], |row| {
            let kind: String = row.get(2)?;
            Ok(DecisionEntry {
                seq: row.get(0)?,
                effect_id: row.get(1)?,
                decision: if kind == "effect.approved" {
                    Decision::Approved
                } else {
                    Decision::Denied
                },
                actor: row.get(3)?,
                at: row.get(4)?,
                digest: row.get(5)?,
                path: row.get(6)?,
                cancelled_by: row.get(7)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let next_after = match (after, decisions.last()) {
        (Some(_), Some(last)) if decisions.len() as u64 == limit => Some(last.seq),
        _ => None,
    };
    Ok(ApprovalsList {
        run: run.to_owned(),
        pending,
        decisions,
        next_after,
    })
}

#[derive(Deserialize)]
struct MonitorSnapshot {
    watch: Vec<String>,
    state: Option<MonitorState>,
}

pub(crate) fn monitor_settled(
    db: &Connection,
    run: &str,
    event: &crate::history_contract::DurableEvent,
) -> Result<bool> {
    let status = event
        .payload
        .get("status")
        .with_context(|| format!("monitor_status_required: run={run}, seq={}", event.seq))?;
    let Some(status) = status.decode::<Option<MonitorSnapshot>>()? else {
        return Ok(false);
    };
    if status.watch.is_empty() {
        return Ok(
            status.state.context("monitor_state_required")?.as_str() == MonitorState::Done.as_str()
        );
    }
    Ok(db.query_row(
        "SELECT NOT EXISTS (
             SELECT 1 FROM json_each(?2) AS watched
             LEFT JOIN nodes n ON n.run=?1 AND n.id=watched.value
             WHERE n.state IS NULL OR n.state=?3
         )",
        params![
            run,
            serde_json::to_string(&status.watch)?,
            NodePhase::Open.as_str(),
        ],
        |row| row.get(0),
    )?)
}

#[derive(Serialize)]
pub(crate) struct InputResult {
    input: crate::input_queue::InputReceipt,
    result: Option<Box<serde_json::value::RawValue>>,
}

/// Read the exact compact completion receipt persisted by the turn settlement.
pub(crate) fn input_result(db: &Connection, run: &str, id: &str) -> Result<InputResult> {
    let input = crate::input_queue::get(db, run, id)?;
    let Input::Admitted { turn } = &input.outcome else {
        return Ok(InputResult {
            input,
            result: None,
        });
    };
    let saved: Option<String> = db
        .query_row(
            "SELECT result FROM turns WHERE run=? AND id=? AND role=? AND cause=?",
            params![run, turn.0, input.target.0, input.message_seq],
            |row| row.get(0),
        )
        .context("admitted_input_turn_binding_missing")?;
    let result = saved
        .map(serde_json::value::RawValue::from_string)
        .transpose()?;
    Ok(InputResult { input, result })
}
