//! Maintain transcript rows in the same transaction as the corresponding durable facts.

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::domain_refusal::DomainRefusalCode;
use crate::history_contract::{
    BlobRef, Block, DurableEvent, HistoryChange, HistorySchema, HistorySnapshot, InputPart,
    MessagePhase, TranscriptRow, WireValue,
};

const ROWS_MAX: usize = engine_core::limits::HISTORY_ROWS_MAX;
const PAGE_BYTES_MAX: usize = engine_core::limits::HISTORY_PAGE_BYTES_MAX;
const PAGE_TEXT_BYTES_MAX: u64 = 4 * 1024 * 1024;
const SNAPSHOT_BYTES_MAX: usize = 2_000_000 - 1024;

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS history_events(
    run TEXT NOT NULL,
    seq INTEGER NOT NULL,
    change TEXT NOT NULL,
    PRIMARY KEY(run,seq),
    FOREIGN KEY(run,seq) REFERENCES events(run,seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS history_latest(
    run TEXT NOT NULL,
    kind TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,kind),
    FOREIGN KEY(run,seq) REFERENCES history_events(run,seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS history_agent_handoff ON events(run,seq DESC)
    WHERE kind='agent.message';
CREATE INDEX IF NOT EXISTS history_run_plan ON events(run,seq DESC)
    WHERE kind IN ('goal.changed','plan.updated');
CREATE INDEX IF NOT EXISTS history_monitor_panel ON events(run,seq DESC)
    WHERE kind='agent.panel_requested' AND json_extract(payload,'$.panel')='monitor';
CREATE INDEX IF NOT EXISTS history_fact_turn ON fact_metadata(run,turn,seq) WHERE turn IS NOT NULL;
CREATE TABLE IF NOT EXISTS history_blocks(
    run TEXT NOT NULL,
    identity TEXT NOT NULL,
    anchor INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    block TEXT NOT NULL,
    PRIMARY KEY(run,identity,seq),
    FOREIGN KEY(run,seq) REFERENCES history_events(run,seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS history_blocks_anchor ON history_blocks(run,anchor DESC,seq DESC);
CREATE TABLE IF NOT EXISTS history_lifetimes(
    run TEXT NOT NULL,
    category TEXT NOT NULL,
    identity TEXT NOT NULL,
    opened INTEGER NOT NULL,
    closed INTEGER,
    PRIMARY KEY(run,category,identity,opened),
    FOREIGN KEY(run,opened) REFERENCES history_events(run,seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS history_open ON history_lifetimes(run,category,opened) WHERE closed IS NULL;";

/// Keep retained job transitions in the same display index used by live subscriptions.
/// The first installation also indexes terminal notices in existing v2 journals.
pub(crate) fn install_job_notices(tx: &Transaction<'_>) -> Result<()> {
    let installed: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='trigger'
         AND name='history_job_notice_v2')",
        [],
        |row| row.get(0),
    )?;
    if installed {
        return Ok(());
    }
    tx.execute_batch("
        DROP TRIGGER IF EXISTS history_job_notice_v1;
        DROP VIEW IF EXISTS history_job_notices_v1;
        CREATE VIEW history_job_notices_v2 AS
        SELECT e.run,e.seq,json_object('cursor',e.seq,'upsert',NULL,'display',json('true')) AS change
        FROM events e JOIN fact_metadata f USING(run,seq)
        WHERE e.kind='source.fact' AND json_extract(f.actor,'$.kind')='plugin'
          AND json_extract(f.actor,'$.id') IN ('jobs','harbor','hillclimb')
          AND json_extract(f.actor,'$.id')=json_extract(e.payload,'$.plugin')
          AND json_extract(e.payload,'$.kind')='state' AND json_extract(e.payload,'$.dialect')=(json_extract(e.payload,'$.plugin') || '-state')
          AND json_extract(e.payload,'$.dialect_version') IN (1,2)
          AND json_extract(e.payload,'$.payload.status') IN
            ('in_doubt','succeeded','failed','stopped','timed_out','launch_failed','paused','quota_paused',
             'completed','finished','cancelled');
        INSERT OR IGNORE INTO history_events SELECT * FROM history_job_notices_v2;
        CREATE TRIGGER history_job_notice_v2 AFTER INSERT ON fact_metadata
        WHEN json_extract(NEW.actor,'$.kind')='plugin' AND json_extract(NEW.actor,'$.id') IN ('jobs','harbor','hillclimb')
        BEGIN
          INSERT INTO history_events SELECT * FROM history_job_notices_v2
          WHERE run=NEW.run AND seq=NEW.seq;
        END;"
    )?;
    Ok(())
}

#[derive(Deserialize)]
struct Input {
    id: String,
    target: String,
    parts: Vec<InputPart>,
    from: Option<String>,
    delivery: Option<InputDelivery>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum InputDelivery {
    TurnOnly,
}

#[derive(Deserialize)]
struct Reasoning {
    item: String,
    text: Option<String>,
    text_ref: Option<BlobRef>,
}

#[derive(Deserialize)]
struct ToolIdentity {
    tool_id: String,
}

#[derive(Deserialize)]
struct ToolFinish {
    tool_id: String,
    #[serde(rename = "outcome")]
    _outcome: ToolResult,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum ToolResult {
    Completed,
    Failed,
    Declined,
    Superseded,
    Cancelled,
    Incomplete,
}

#[derive(Deserialize)]
struct ApprovalIdentity {
    id: String,
    request: u64,
}

#[derive(Deserialize)]
struct PanelRequest {
    panel: Panel,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Panel {
    Monitor,
    SideAgent,
}

#[derive(Deserialize)]
struct Message {
    message_id: String,
    index: u64,
    phase: MessagePhase,
    text: Option<String>,
    text_ref: Option<BlobRef>,
    role: String,
    stream_final: bool,
}

#[derive(Deserialize)]
struct ToolStart {
    tool_id: String,
    kind: String,
    target: String,
    actions: Vec<WireValue>,
    parent_tool_id: Option<String>,
}

pub(crate) struct Fact<'a> {
    pub(crate) run: &'a str,
    pub(crate) seq: u64,
    pub(crate) kind: &'a str,
    pub(crate) turn: Option<&'a str>,
    pub(crate) payload: &'a str,
}

pub(crate) fn record(tx: &Transaction<'_>, fact: Fact<'_>) -> Result<()> {
    if !display_kind(fact.kind) {
        return Ok(());
    }
    let block = transcript(tx, &fact)
        .with_context(|| format!("history_fact_invalid: {} #{}", fact.kind, fact.seq))?;
    let change = HistoryChange {
        cursor: fact.seq,
        upsert: block.as_ref().map(|(_, row)| row.clone()),
        display: true,
    };
    tx.execute(
        "INSERT INTO history_events(run,seq,change) VALUES(?,?,?)",
        params![fact.run, fact.seq, serde_json::to_string(&change)?],
    )?;
    if fact.kind == "agent.panel_requested"
        && matches!(
            serde_json::from_str::<PanelRequest>(fact.payload)?.panel,
            Panel::Monitor
        )
    {
        tx.execute(
            "INSERT INTO history_latest(run,kind,seq) VALUES(?,?,?)
             ON CONFLICT(run,kind) DO UPDATE SET seq=excluded.seq",
            params![fact.run, fact.kind, fact.seq],
        )?;
    }
    if let Some((identity, row)) = block {
        tx.execute(
            "INSERT INTO history_blocks(run,identity,anchor,seq,block) VALUES(?,?,?,?,?)",
            params![
                fact.run,
                identity,
                row.seq,
                fact.seq,
                serde_json::to_string(&row)?
            ],
        )?;
    }
    lifetime(tx, &fact)?;
    Ok(())
}

fn display_kind(kind: &str) -> bool {
    matches!(
        kind,
        "input.received"
            | "input.queued"
            | "input.admitted"
            | "input.steered"
            | "input.withdrawn"
            | "input.not_delivered"
            | "input.quarantined"
            | "message.completed"
            // The quiet row where a long turn's context was summarised, on a reopened session too.
            | crate::checkpoint_text::CHECKPOINT_WRITTEN
            | "tool.started"
            | "tool.finished"
            | "reasoning.summary"
            | "file.changed"
            | "turn.diff"
            | "turn.reserved"
            | "turn.finished"
            | "turn.started"
            | "turn.cancel_requested"
            | "goal.changed"
            | "plan.updated"
            | "research.comparison"
            | "research.comparison.rejected"
            | "agent.ui.changed"
            | "approval.requested"
            | "approval.resolved"
            | "approval.refused"
            | "approval.closed"
            | crate::delegation::REFUSED
            | "node.opened"
            | "node.status"
            | "node.closed"
            | "agent.panel_requested"
            | "agent.message"
            | "agent.message_refused"
            | crate::worker_stall::STALLED
            // The figures a review states, and the recommendation it queued, stay on a reopened session.
            | crate::review_handoff::FINISHED
            | crate::extra_folder::GRANTED
            | crate::extra_folder::REMOVED
            | crate::session_label::RAISED
            | crate::agent_box::session::STARTED
            | crate::agent_box::session::COPIED_BACK
            | crate::agent_box::agent_run::STARTED
            | crate::agent_box::agent_run::FINISHED
            | crate::agent_box::agent_run::COPIED_BACK
            | "run.started"
            | "run.finished"
            | crate::turn_conversation::forked::CARRIED
            | crate::turn_conversation::forked::FORKED
            | "user.message"
            | "user.steer"
            | "core.profile.active"
            | "core.profile.restored"
            | "core.model.changed"
            | "core.service_tier.changed"
            | crate::settings_boundary::SETTINGS_QUEUED
            | crate::settings_boundary::SETTINGS_APPLIED
            | "config.changed"
            | "context.checkpoint"
            | "context.compacted"
            | "notification.requested"
            | "notification.delivered"
            | "core.notification.requested"
            | "side.recommendation"
            | "effect.proposed"
            | "effect.approved"
            | "effect.denied"
            | "effect.deferred"
            | "effect.superseded"
            | "effect.approval.refused"
            | "effect.invalidated"
            | "effect.claimed"
            | "effect.dispatching"
            | "effect.succeeded"
            | "effect.refused"
            | "effect.in_doubt"
            | "effect.reconciled"
            | crate::job_stop_refusal::KIND
            // A project file that was not used says so once per run, on a reopened session too.
            | crate::project_file_notice::KIND
            // The owner's Pause/Resume/Remove row (owner_activity.py) has no other replay path.
            | "monitor.control"
            | crate::monitor_control::REFUSED_KIND
            // A client reopened while Core waits on its delegation paints `Waiting on <names>`.
            | crate::awaiting_wake::KIND
            // 12B: the owner's memory changes paint a lasting row; ids and revisions only.
            | "memory.preference_revised"
            | "memory.preference_undone"
            | "memory.recall_changed"
            | "memory.recall_entry_added"
            | "machine.transition"
            | "wake.scheduled"
            | "wake.fired"
            | "wake.blocked"
            | "wake.superseded"
            | "agent.notice"
            | crate::wakes::policy::AGENT_WAKES_ARMED
            // An automation or check stands in the conversation where it was made, on a reopened session too.
            | "automation.changed"
            | crate::monitors::facts::MONITOR_CREATED
            | crate::monitors::facts::MONITOR_FIRED
            | crate::monitors::facts::MONITOR_EVIDENCE_REVISED
            | crate::profile_agents::applied::AGENT_PROFILE_APPLIED
            | crate::mcp_bridge::events::EVENT_KIND
            | crate::swarms::COMPLETED_FACT
    )
}

fn transcript(tx: &Transaction<'_>, fact: &Fact<'_>) -> Result<Option<(String, TranscriptRow)>> {
    let (identity, block) = match fact.kind {
        "input.received" => {
            let data = serde_json::from_str::<Input>(fact.payload)?;
            if matches!(data.delivery, Some(InputDelivery::TurnOnly))
                && data.from.as_deref() != Some("owner")
            {
                return Ok(None);
            }
            (
                format!("input:{}", data.id),
                Block::Input {
                    id: data.id,
                    target: data.target,
                    parts: data.parts,
                },
            )
        }
        "message.completed" => {
            let data = serde_json::from_str::<Message>(fact.payload)?;
            let turn = required_turn(fact)?;
            ensure!(
                data.text.is_some() != data.text_ref.is_some(),
                "message_requires_one_text_source"
            );
            (
                format!("message:{turn}:{}", data.message_id),
                Block::Message {
                    turn: turn.to_owned(),
                    message_id: data.message_id,
                    index: data.index,
                    phase: data.phase,
                    text: data.text,
                    text_ref: data.text_ref,
                    role: data.role,
                    stream_final: data.stream_final,
                },
            )
        }
        "tool.started" => {
            let data = serde_json::from_str::<ToolStart>(fact.payload)?;
            let turn = required_turn(fact)?;
            (
                format!("tool:{turn}:{}", data.tool_id),
                Block::Tool {
                    turn: turn.to_owned(),
                    tool_id: data.tool_id,
                    tool_kind: data.kind,
                    target: data.target,
                    actions: data.actions,
                    parent_tool_id: data.parent_tool_id,
                    finish: None,
                },
            )
        }
        "tool.finished" => return finish_tool(tx, fact).map(Some),
        "reasoning.summary" => {
            let turn = required_turn(fact)?;
            let Reasoning {
                item,
                text,
                text_ref,
            } = serde_json::from_str::<Reasoning>(fact.payload)?;
            ensure!(
                text.is_some() != text_ref.is_some(),
                "reasoning_requires_one_text_source"
            );
            (
                format!("reasoning:{turn}:{item}"),
                Block::Reasoning {
                    turn: turn.to_owned(),
                    item,
                    text,
                    text_ref,
                },
            )
        }
        _ => return Ok(None),
    };
    Ok(Some((
        identity,
        TranscriptRow {
            seq: fact.seq,
            block,
        },
    )))
}

fn finish_tool(tx: &Transaction<'_>, fact: &Fact<'_>) -> Result<(String, TranscriptRow)> {
    let turn = required_turn(fact)?;
    let ToolFinish { tool_id, .. } = serde_json::from_str::<ToolFinish>(fact.payload)?;
    let identity = format!("tool:{turn}:{tool_id}");
    let raw: String = tx
        .query_row(
            "SELECT block FROM history_blocks WHERE run=? AND identity=? ORDER BY seq DESC LIMIT 1",
            params![fact.run, identity],
            |row| row.get(0),
        )
        .context("history_tool_start_required")?;
    let mut row: TranscriptRow = serde_json::from_str(&raw)?;
    match &mut row.block {
        Block::Tool { finish, .. } => {
            ensure!(finish.is_none(), "history_tool_already_finished");
            // Keep the original wire receipt. Provider/plugin receipt metadata has
            // no bearing on the outcome discriminator or transcript identity.
            *finish = Some(serde_json::from_str(fact.payload)?);
        }
        _ => anyhow::bail!("history_tool_block_invalid"),
    }
    Ok((identity, row))
}

fn required_turn<'a>(fact: &Fact<'a>) -> Result<&'a str> {
    fact.turn.context("history_turn_required")
}

fn lifetime(tx: &Transaction<'_>, fact: &Fact<'_>) -> Result<()> {
    let (category, identity, open) = match fact.kind {
        "tool.started" | "tool.finished" => (
            "tool",
            format!(
                "tool:{}:{}",
                required_turn(fact)?,
                serde_json::from_str::<ToolIdentity>(fact.payload)?.tool_id
            ),
            fact.kind == "tool.started",
        ),
        "turn.reserved" | "turn.finished" => (
            "turn",
            required_turn(fact)?.to_owned(),
            fact.kind == "turn.reserved",
        ),
        "approval.requested" | "approval.resolved" | "approval.closed" => {
            let ApprovalIdentity { id, request } =
                serde_json::from_str::<ApprovalIdentity>(fact.payload)?;
            (
                "approval",
                format!("{id}:{request}"),
                fact.kind == "approval.requested",
            )
        }
        _ => return Ok(()),
    };
    if open {
        tx.execute(
            "INSERT INTO history_lifetimes(run,category,identity,opened) VALUES(?,?,?,?)",
            params![fact.run, category, identity, fact.seq],
        )?;
    } else {
        tx.execute(
            "UPDATE history_lifetimes SET closed=? WHERE run=? AND category=? AND identity=?
             AND closed IS NULL",
            params![fact.seq, fact.run, category, identity],
        )?;
        if category == "turn" {
            tx.execute(
                "UPDATE history_lifetimes SET closed=? WHERE run=? AND category='approval'
                 AND closed IS NULL AND substr(identity,1,length(?3)+1)=?3||':'",
                params![fact.seq, fact.run, identity],
            )?;
        }
    }
    Ok(())
}

#[cfg(test)]
pub(crate) fn snapshot(
    db: &Connection,
    run: &str,
    at: Option<u64>,
    before: Option<u64>,
) -> Result<HistorySnapshot> {
    let mut snapshot = seed(db, run, at)?;
    display_page(db, &mut snapshot, before, SNAPSHOT_BYTES_MAX)?;
    Ok(snapshot)
}

fn seed(db: &Connection, run: &str, at: Option<u64>) -> Result<HistorySnapshot> {
    let head: u64 = db.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?",
        [run],
        |row| row.get(0),
    )?;
    let cursor = at.unwrap_or(head);
    ensure!(
        cursor <= head,
        DomainRefusalCode::CursorAhead.limit(Some(run), "cursor_lte_head", head, cursor)
    );
    let at_head = cursor == head;
    Ok(HistorySnapshot {
        schema: HistorySchema::V2,
        run: run.to_owned(),
        cursor,
        before: None,
        rows: Vec::new(),
        transcript: Vec::new(),
        active_turns: open_events(db, run, cursor, "turn", at_head)?,
        open_tools: open_tools(db, run, cursor, at_head)?,
        approvals: open_events(db, run, cursor, "approval", at_head)?,
    })
}

fn display_page(
    db: &Connection,
    snapshot: &mut HistorySnapshot,
    before: Option<u64>,
    available_wire_bytes: usize,
) -> Result<()> {
    let cursor = snapshot.cursor;
    let run = &snapshot.run;
    let upper = before.map_or(cursor, |before| before.saturating_sub(1).min(cursor));
    // A tool's latest outcome can be newer than both its anchor and this page's
    // upper bound. Only its original anchor owns that transcript row.
    let mut statement = db.prepare(&format!(
        "SELECT {},(
            SELECT block FROM history_blocks b
            WHERE b.run=h.run AND b.anchor=h.seq AND b.seq<=?4
            ORDER BY b.seq DESC LIMIT 1
         ) AS transcript_block
         FROM history_events h JOIN events e USING(run,seq)
         {} WHERE h.run=?1 AND h.seq<=?2 ORDER BY h.seq DESC LIMIT ?3",
        crate::stream::event_columns(),
        crate::stream::EVENT_JOINS,
    ))?;
    let mut query = statement.query(params![run, upper, ROWS_MAX + 1, cursor])?;
    let mut bytes = 0;
    let mut text_bytes = 0_u64;
    while let Some(row) = query.next()? {
        let event = crate::stream::event(run, row)?;
        let block: Option<TranscriptRow> = row
            .get::<_, Option<String>>("transcript_block")?
            // An older journal's checkpoint text has a block, but it is no message.
            .filter(|_| event.kind != crate::checkpoint_text::CHECKPOINT_WRITTEN)
            .as_deref()
            .map(serde_json::from_str)
            .transpose()?;
        bytes += serialized_page_bytes(&event, block.as_ref())?;
        text_bytes = text_bytes.saturating_add(referenced_text_bytes(block.as_ref()));
        if !snapshot.rows.is_empty()
            && (snapshot.rows.len() == ROWS_MAX
                || bytes > PAGE_BYTES_MAX.min(available_wire_bytes)
                || text_bytes > PAGE_TEXT_BYTES_MAX)
        {
            snapshot.before = snapshot.rows.last().map(|oldest| oldest.seq);
            break;
        }
        check_size(run, bytes, available_wire_bytes)?;
        if let Some(block) = block {
            ensure!(block.seq == event.seq, "history_transcript_anchor_mismatch");
            snapshot.transcript.push(block);
        }
        snapshot.rows.push(event);
    }
    snapshot.rows.reverse();
    snapshot.transcript.reverse();
    Ok(())
}

fn serialized_page_bytes(event: &DurableEvent, anchor: Option<&TranscriptRow>) -> Result<usize> {
    // Charge the row (including its embedded change), both transcript copies,
    // and one separator per entry to bound the exact serializer on the wire.
    let event_bytes = serde_json::to_vec(event)?.len() + 1;
    let anchor_bytes = match anchor {
        Some(block) => (serde_json::to_vec(block)?.len() + 1) * 2,
        None => 0,
    };
    Ok(event_bytes + anchor_bytes)
}

fn referenced_text_bytes(block: Option<&TranscriptRow>) -> u64 {
    match block.map(|row| &row.block) {
        Some(
            Block::Message {
                text_ref: Some(blob),
                ..
            }
            | Block::Reasoning {
                text_ref: Some(blob),
                ..
            },
        ) => blob.bytes,
        _ => 0,
    }
}

fn check_size(run: &str, bytes: usize, limit: usize) -> Result<()> {
    ensure!(
        bytes <= limit,
        DomainRefusalCode::HistorySnapshotTooLarge.limit(
            Some(run),
            "history_snapshot_bytes",
            limit as u64,
            bytes as u64,
        )
    );
    Ok(())
}

fn open_events(
    db: &Connection,
    run: &str,
    cursor: u64,
    category: &str,
    at_head: bool,
) -> Result<Vec<DurableEvent>> {
    let closure = if at_head {
        "l.closed IS NULL"
    } else {
        "(l.closed IS NULL OR l.closed>?3)"
    };
    let mut statement = db.prepare(&format!(
        "SELECT {} FROM history_lifetimes l JOIN events e ON e.run=l.run AND e.seq=l.opened
         {} WHERE l.run=? AND l.category=? AND l.opened<=?3 AND {closure}
         ORDER BY l.opened LIMIT ?4",
        crate::stream::event_columns(),
        crate::stream::EVENT_JOINS,
    ))?;
    let mut query = statement.query(params![run, category, cursor, ROWS_MAX + 1])?;
    let mut events = Vec::new();
    while let Some(row) = query.next()? {
        ensure!(events.len() < ROWS_MAX, "history_open_{category}_limit");
        events.push(crate::stream::event(run, row)?);
    }
    Ok(events)
}

fn open_tools(
    db: &Connection,
    run: &str,
    cursor: u64,
    at_head: bool,
) -> Result<Vec<TranscriptRow>> {
    let closure = if at_head {
        "l.closed IS NULL"
    } else {
        "(l.closed IS NULL OR l.closed>?2)"
    };
    let mut statement = db.prepare(&format!(
        "SELECT b.block FROM history_lifetimes l JOIN history_blocks b
           ON b.run=l.run AND b.identity=l.identity AND b.seq=l.opened
         WHERE l.run=?1 AND l.category='tool' AND l.opened<=?2 AND {closure}
         ORDER BY l.opened LIMIT ?3",
    ))?;
    let mut rows = statement.query(params![run, cursor, ROWS_MAX + 1])?;
    let mut tools = Vec::new();
    while let Some(row) = rows.next()? {
        ensure!(tools.len() < ROWS_MAX, "history_open_tool_limit");
        tools.push(serde_json::from_str(&row.get::<_, String>(0)?)?);
    }
    Ok(tools)
}

fn latest_workflow(db: &Connection, run: &str) -> Result<Option<DurableEvent>> {
    let mut statement = db.prepare(&format!(
        "SELECT {} FROM history_latest l JOIN events e USING(run,seq) {}
         WHERE l.run=? AND l.kind='agent.panel_requested'",
        crate::stream::event_columns(),
        crate::stream::EVENT_JOINS,
    ))?;
    let mut query = statement.query([run])?;
    query
        .next()?
        .map(|row| crate::stream::event(run, row))
        .transpose()
}

#[derive(Serialize)]
struct SnapshotReply<'a, State> {
    #[serde(flatten)]
    state: State,
    workflow_settled: bool,
    workflow_event: Option<DurableEvent>,
    // A seek hint for conversation views only. Raw event pagination stays contiguous.
    previous_display_anchor: Option<u64>,
    history: &'a HistorySnapshot,
    #[serde(skip_serializing_if = "<[crate::step_steering::Status]>::is_empty")]
    steering: &'a [crate::step_steering::Status],
    transcript: &'a [TranscriptRow],
}

pub(crate) fn reply(
    db: &Connection,
    run: &str,
    at: Option<u64>,
    before: Option<u64>,
) -> Result<crate::journal_reply::CommandReply> {
    let mut history = seed(db, run, at)?;
    let state = crate::state_view::snapshot(db, run, history.cursor, at.is_some())?;
    let steering = if at.is_none() && before.is_none() {
        crate::step_steering::snapshot(db, run)?
    } else {
        Vec::new()
    };
    let workflow_event = latest_workflow(db, run)?;
    let workflow_settled = match &workflow_event {
        Some(event) => crate::history_views::monitor_settled(db, run, event)?,
        None => false,
    };
    // Reserve the longest pagination cursor before filling either array. The
    // command reply ID and framing fit in the reserved headroom.
    history.before = Some(u64::MAX);
    let header = SnapshotReply {
        state,
        workflow_settled,
        workflow_event,
        previous_display_anchor: Some(u64::MAX),
        history: &history,
        steering: &steering,
        transcript: &[],
    };
    let fixed_bytes = serde_json::to_vec(&header)?.len();
    check_size(run, fixed_bytes, SNAPSHOT_BYTES_MAX)?;
    let SnapshotReply {
        state,
        workflow_settled,
        workflow_event,
        ..
    } = header;

    history.before = None;
    display_page(db, &mut history, before, SNAPSHOT_BYTES_MAX - fixed_bytes)?;
    // A healthy monitor can write thousands of non-display events overnight.
    // Seek the previous input, message, reasoning or tool via history_blocks_anchor.
    // Use the original anchor, never the date a tool's outcome became visible.
    let previous_display_anchor = match history.before {
        Some(bound) => db.query_row(
            // A delivered handoff belongs to a side session, not a Core block.
            // Both branches use an index and respect the pinned history cursor.
            "SELECT MAX(anchor) FROM (
                SELECT MAX(anchor) AS anchor FROM history_blocks WHERE run=?1 AND anchor<?2 AND seq<=?3
                UNION ALL
                SELECT MAX(seq) FROM events WHERE run=?1 AND kind='agent.message' AND seq<?2 AND seq<=?3
            )",
            params![run, bound, history.cursor],
            |row| row.get::<_, Option<u64>>(0),
        )?,
        None => None,
    };
    let reply = SnapshotReply {
        previous_display_anchor,
        state,
        workflow_settled,
        workflow_event,
        history: &history,
        steering: &steering,
        transcript: &history.transcript,
    };
    check_size(run, serde_json::to_vec(&reply)?.len(), SNAPSHOT_BYTES_MAX)?;
    crate::journal_reply::CommandReply::encoded(&reply)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn malformed_reasoning_text_is_refused_even_with_a_blob() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        let payload = r#"{"item":"thinking","text":17,"text_ref":{"sha256":"digest","bytes":3}}"#;
        let fact = Fact {
            run: "test",
            seq: 1,
            kind: "reasoning.summary",
            turn: Some("turn"),
            payload,
        };
        assert!(transcript(&tx, &fact).is_err());
        let payload = r#"{"item":"thinking","text_ref":{"sha256":"digest","bytes":3}}"#;
        assert!(transcript(&tx, &Fact { payload, ..fact })?.is_some());
        Ok(())
    }

    #[test]
    fn tool_finish_requires_a_closed_outcome() -> Result<()> {
        let unknown = r#"{"tool_id":"t","outcome":"finished"}"#;
        assert!(serde_json::from_str::<ToolFinish>(unknown).is_err());
        let success = r#"{"tool_id":"t","outcome":"completed","provider_receipt":{"extra":17}}"#;
        assert_eq!(serde_json::from_str::<ToolFinish>(success)?.tool_id, "t");
        Ok(())
    }

    #[test]
    fn job_notices_survive_upgrade_and_live_append() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        tx.execute_batch("CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT,PRIMARY KEY(run,seq));
            CREATE TABLE fact_metadata(run TEXT,seq INTEGER,actor TEXT,turn TEXT,PRIMARY KEY(run,seq));")?;
        tx.execute_batch(SCHEMA)?;
        let append = |seq: u32, actor: &str, plugin: &str, state: &str| -> Result<()> {
            let payload = serde_json::json!({"plugin":plugin,"kind":"state","dialect":format!("{plugin}-state"),
                "dialect_version":2,"payload":{"status":state}});
            tx.execute(
                "INSERT INTO events VALUES('r',?,'source.fact',?)",
                params![seq, payload.to_string()],
            )?;
            let actor = serde_json::json!({"kind":"plugin","id":actor});
            tx.execute(
                "INSERT INTO fact_metadata VALUES('r',?,?,NULL)",
                params![seq, actor.to_string()],
            )?;
            Ok(())
        };
        append(1, "jobs", "jobs", "failed")?;
        append(2, "jobs", "jobs", "running")?;
        install_job_notices(&tx)?;
        append(3, "jobs", "jobs", "quota_paused")?;
        append(4, "other", "jobs", "failed")?;
        append(5, "hillclimb", "hillclimb", "finished")?;
        append(6, "harbor", "jobs", "failed")?;
        install_job_notices(&tx)?;
        let mut stmt = tx.prepare("SELECT change FROM history_events ORDER BY seq")?;
        let changes = stmt
            .query_map([], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let changes = changes
            .iter()
            .map(|v| serde_json::from_str::<HistoryChange>(v))
            .collect::<serde_json::Result<Vec<_>>>()?;
        assert_eq!(
            changes.iter().map(|c| c.cursor).collect::<Vec<_>>(),
            [1, 3, 5]
        );
        assert!(changes.iter().all(|c| c.display && c.upsert.is_none()));
        Ok(())
    }

    #[test]
    fn durable_display_vocabulary_is_exact() {
        assert!(display_kind("effect.reconciled"));
        assert!(display_kind("wake.scheduled"));
        assert!(display_kind("machine.transition"));
        // Guard: side-agent facts reach history (SYN-6424/6422/6425).
        for kind in ["agent.notice", "agent_wakes.armed", "automation.changed", "monitor.created", "monitor.fired", "agent.profile.applied"] {
            assert!(display_kind(kind), "{kind} is not a history display kind");
        }
        // Guard: a reattached view still shows the owner's refused Stop (06B).
        assert!(display_kind("job.stop.refused"));
        assert!(display_kind(crate::project_file_notice::KIND));
        assert!(display_kind("monitor.control"));
        assert!(display_kind(crate::awaiting_wake::KIND));
        assert!(display_kind(crate::review_handoff::FINISHED));
        for kind in crate::memory_record::KINDS {
            assert!(display_kind(kind), "{kind} is not replayed on reattach");
        }
        assert!(!display_kind("panel.updated"), "nothing paints a restored-panel row");
        // Job rows replay through the jobs source notices; these would paint them twice.
        assert!(!display_kind("job.failed") && !display_kind("job.launch.settled"));
        assert!(!display_kind("effect.unsupported"));
        assert!(!display_kind("core.wake.synthetic"));
    }
}
