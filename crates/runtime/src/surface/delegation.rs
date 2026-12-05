//! Product adapter from committed node lifecycle to the bundled Subagents source.

use anyhow::{Context, Result, ensure};
use engine_core::{
    lifecycle::AgentStatus,
    view_state::{SourceId, ViewId},
};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::de::value::{Error as DecodeError, StrDeserializer};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::run_facts::{ActorRef, CauseRef};

use super::source::{NativeFact, Registration, record_native};

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS delegation_source_members(
    run TEXT NOT NULL,
    node TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY(run,node),
    FOREIGN KEY(run,node) REFERENCES nodes(run,id)
);
CREATE INDEX IF NOT EXISTS delegation_source_batch ON delegation_source_members(run,source);
CREATE INDEX IF NOT EXISTS native_tool_pin_replay ON events(run,seq DESC)
    WHERE kind='tool.finished' AND json_type(payload,'$.pin')='object';";

const SOURCE_PREFIX: &str = "native-delegation-";
const PILL_VIEW: &str = "subagent-pill";
const PIN_REPLAY_MAX: usize = 32;
const GOAL_BYTES_MAX: usize = 256;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ToolPin {
    source_id: SourceId,
    view_id: ViewId,
}

#[derive(Serialize)]
pub(crate) struct CommittedPin {
    turn: String,
    tool_id: String,
    #[serde(flatten)]
    pin: ToolPin,
}

#[derive(Serialize)]
struct NodeState {
    id: String,
    parent: String,
    goal: String,
    status: AgentStatus,
}

#[derive(Serialize)]
struct State {
    id: String,
    status: AgentStatus,
    nodes: Vec<NodeState>,
}

pub(crate) fn delegation_node_changed(
    tx: &Transaction<'_>,
    run: &str,
    node: &str,
    cause: i64,
    turn: Option<&str>,
) -> Result<()> {
    let source: Option<String> = tx
        .query_row(
            "SELECT source FROM delegation_source_members WHERE run=? AND node=?",
            params![run, node],
            |row| row.get(0),
        )
        .optional()?;
    if let Some(source) = source {
        publish(tx, run, &source, cause, CauseRef::Node(node), turn)?;
    }
    Ok(())
}

fn publish(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    cause: i64,
    cause_ref: CauseRef<'_>,
    turn: Option<&str>,
) -> Result<()> {
    let mut query = tx.prepare_cached(
        "SELECT n.id,n.parent,json_extract(n.input,'$[2]'),
            (SELECT json_extract(e.payload,'$.status') FROM events e
             WHERE e.run=n.run AND e.kind='node.status' AND json_extract(e.payload,'$.node')=n.id
             ORDER BY e.seq DESC LIMIT 1)
         FROM delegation_source_members d JOIN nodes n ON n.run=d.run AND n.id=d.node
         WHERE d.run=? AND d.source=? ORDER BY n.opened",
    )?;
    let mut rows = query.query(params![run, source])?;
    let mut nodes = Vec::new();
    while let Some(row) = rows.next()? {
        let mut goal: String = row.get(2)?;
        goal.truncate(goal.floor_char_boundary(goal.len().min(GOAL_BYTES_MAX)));
        let status: String = row.get(3)?;
        nodes.push(NodeState {
            id: row.get(0)?,
            parent: row.get(1)?,
            goal,
            status: AgentStatus::deserialize(StrDeserializer::<DecodeError>::new(&status))?,
        });
    }
    ensure!(
        !nodes.is_empty() && nodes.len() <= 8,
        "invalid_delegation_source_members"
    );
    let status = [
        AgentStatus::Running,
        AgentStatus::PendingInit,
        AgentStatus::Errored,
        AgentStatus::Interrupted,
        AgentStatus::Shutdown,
        AgentStatus::Completed,
    ]
    .into_iter()
    .find(|status| nodes.iter().any(|node| node.status == *status))
    .context("delegation_status_required")?;
    let id = match nodes.len() {
        1 => nodes[0].id.clone(),
        count => format!("{count} subagents"),
    };
    let state = State { id, status, nodes };
    record_native(
        tx,
        run,
        &registration(source)?,
        NativeFact {
            cause,
            id: &format!("state-{cause}"),
            kind: "state",
            payload: serde_json::to_value(state)?,
            actor: ActorRef::Engine,
            cause_ref,
            turn,
        },
    )?;
    Ok(())
}

fn registration(source: &str) -> Result<Registration> {
    let identifier = json!({"type":"string","maxLength":96});
    let status = json!({"type":"string","maxLength":64});
    let node = json!({"type":"object","required":["id","parent","goal","status"],"additionalProperties":false,
        "properties":{"id":identifier,"parent":identifier,"goal":{"type":"string","maxLength":256},"status":status}
    });
    Ok(serde_json::from_value(json!({
        "source":source,"plugin":"subagents","dialect":"subagents-state","schema_ref":"subagents-state",
        "dialect_version":1,"transport":"journal","bounds":{"max_payload_bytes":32768},"streams":{},
        "facts":{"state":{"type":"object","required":["id","status","nodes"],"additionalProperties":false,
            "properties":{"id":identifier,"status":status,"nodes":{"type":"array","maxItems":8,"items":node}}}}
    }))?)
}

pub(crate) fn committed_tool_pins(
    db: &Connection,
    run: &str,
    at: Option<u64>,
) -> Result<Vec<CommittedPin>> {
    let mut statement = db.prepare_cached(
        "SELECT f.turn,json_extract(e.payload,'$.tool_id'),json_extract(e.payload,'$.pin')
         FROM events e JOIN fact_metadata f USING(run,seq)
         WHERE e.run=?1 AND e.kind='tool.finished' AND json_type(e.payload,'$.pin')='object'
            AND (?2 IS NULL OR e.seq<=?2)
         ORDER BY e.seq DESC LIMIT ?3",
    )?;
    let mut rows = statement.query(params![run, at, PIN_REPLAY_MAX])?;
    let mut pins = Vec::new();
    while let Some(row) = rows.next()? {
        pins.push(CommittedPin {
            turn: row.get(0)?,
            tool_id: row.get(1)?,
            pin: serde_json::from_str(&row.get::<_, String>(2)?)?,
        });
    }
    pins.reverse();
    Ok(pins)
}

pub(super) fn has_committed_pin(
    db: &Connection,
    run: &str,
    source: &SourceId,
    view: &ViewId,
) -> Result<bool> {
    if !source.as_str().starts_with(SOURCE_PREFIX) || view.as_str() != PILL_VIEW {
        return Ok(false);
    }
    Ok(db.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM events
            WHERE run=? AND kind='tool.finished' AND json_type(payload,'$.pin')='object'
              AND json_extract(payload,'$.pin.source_id')=? AND json_extract(payload,'$.pin.view_id')=?
        )",
        params![run,source.as_str(),view.as_str()], |row|row.get(0),
    )?)
}
