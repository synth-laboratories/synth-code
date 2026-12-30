use crate::advice::facts::wake_schedule;
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::turn_actor::JobPhase;
use anyhow::{Context, Result, bail, ensure};
use engine_core::lifecycle::CancelReason;
use engine_core::lifecycle::Job as JobLifecycle;
use engine_core::lifecycle::Wake as WakeLifecycle;
use rusqlite::{Connection, OptionalExtension, params};
use serde::de::value::{Error as LabelError, StrDeserializer, StringDeserializer};
use serde_json::json;

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::settlement_cause::Left;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS node_assignments(
    run TEXT NOT NULL,
    node TEXT NOT NULL,
    turn TEXT NOT NULL,
    PRIMARY KEY(run,node),
    UNIQUE(run,turn),
    FOREIGN KEY(run,node) REFERENCES nodes(run,id)
);
CREATE INDEX IF NOT EXISTS node_status_latest
    ON events(run, json_extract(payload, '$.node'), seq DESC) WHERE kind='node.status';";

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum NodeKind {
    Core,
    #[serde(alias = "side_agent")]
    Side,
    Subagent,
    Swarm,
    Workflow,
    Worker,
}

pub(crate) use crate::settlement_cause::SettlementCause;
pub(crate) use engine_core::lifecycle::AgentStatus;

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum NodeClass {
    Core,
    Side,
    Subagent,
    Swarm,
    Workflow,
}

const ACTIVE_NODES_MAX: usize = 16;
const SNAPSHOT_GOAL_BYTES_MAX: usize = 512;
const NODE_LOCATOR_BYTES_MAX: usize = 96;

#[derive(Serialize)]
struct NodeStatusPayload<'a> {
    node: &'a str,
    status: AgentStatus,
    turn: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    settlement_cause: Option<SettlementCause>,
    #[serde(skip_serializing_if = "Option::is_none")]
    status_label: Option<&'static str>,
}

#[derive(Serialize)]
struct NodeClosedPayload<'a> {
    node: &'a str,
    status: AgentStatus,
    #[serde(skip_serializing_if = "Option::is_none")]
    turn: Option<&'a str>,
    settlement_cause: SettlementCause,
    status_label: &'static str,
    summary: &'a str,
}

/// Resolve a terminal node's typed settlement cause from its linked `turn.finished` fact.
pub(crate) fn turn_settlement_cause(
    db: &Connection,
    run: &str,
    turn: Option<&str>,
    cause_seq: Option<i64>,
    outcome: AgentStatus,
) -> Result<SettlementCause> {
    #[derive(Deserialize)]
    struct FinishedEnvelope {
        outcome: FinishedOutcome,
    }
    #[derive(Deserialize)]
    #[serde(tag = "kind", rename_all = "snake_case")]
    enum FinishedOutcome {
        Completed,
        Failed,
        Cancelled { reason: CancelReason },
    }
    let by_seq = match cause_seq {
        Some(seq) => db
            .query_row(
                "SELECT payload FROM events WHERE run=?1 AND seq=?2 AND kind='turn.finished'",
                params![run, seq],
                |row| row.get::<_, String>(0),
            )
            .optional()?,
        None => None,
    };
    let raw = match (by_seq, turn) {
        (Some(payload), _) => Some(payload),
        (None, Some(turn_id)) => db
            .query_row(
                "SELECT e.payload FROM events e
                 JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
                 WHERE e.run=?1 AND e.kind='turn.finished' AND m.turn=?2
                 ORDER BY e.seq DESC LIMIT 1",
                params![run, turn_id],
                |row| row.get::<_, String>(0),
            )
            .optional()?,
        (None, None) => None,
    };
    if let Some(payload) = raw
        && let Ok(parsed) = serde_json::from_str::<FinishedEnvelope>(&payload)
    {
        return Ok(match parsed.outcome {
            FinishedOutcome::Completed => SettlementCause::Completed,
            FinishedOutcome::Failed => SettlementCause::Failed,
            FinishedOutcome::Cancelled { reason } => SettlementCause::from_cancel_reason(reason),
        });
    }
    Ok(match outcome {
        AgentStatus::Completed => SettlementCause::Completed,
        AgentStatus::Errored => SettlementCause::Failed,
        AgentStatus::Shutdown if turn.is_none() => SettlementCause::Cancelled,
        AgentStatus::Shutdown
        | AgentStatus::Interrupted
        | AgentStatus::PendingInit
        | AgentStatus::Running => SettlementCause::Unknown,
    })
}

/// Resolve the optional terminal settlement cause for a projected delegation node row,
/// honoring any persisted `settlement_cause` and falling back to the linked `turn.finished` fact
/// for legacy closed receipts.
pub(crate) fn resolve_node_settlement(
    db: &Connection,
    run: &str,
    status: AgentStatus,
    turn: Option<&str>,
    stored_cause: Option<&str>,
) -> Result<Option<SettlementCause>> {
    if !matches!(
        status,
        AgentStatus::Completed | AgentStatus::Errored | AgentStatus::Shutdown
    ) {
        return Ok(None);
    }
    if let Some(raw) = stored_cause
        && let Ok(parsed) = SettlementCause::deserialize(StrDeserializer::<LabelError>::new(raw))
    {
        return Ok(Some(parsed));
    }
    Ok(Some(turn_settlement_cause(db, run, turn, None, status)?))
}

fn bounded_node_locator(node_id: &str) -> String {
    let sanitized: String = node_id
        .chars()
        .filter(|ch| !ch.is_control() && !ch.is_whitespace())
        .collect();
    if sanitized.len() <= NODE_LOCATOR_BYTES_MAX {
        return sanitized;
    }
    let end = sanitized.floor_char_boundary(NODE_LOCATOR_BYTES_MAX);
    sanitized[..end].to_owned()
}

/// Bounded refusal diagnostic naming the colliding assignment ordinal, node id, and atomic rollback.
pub(crate) fn identity_conflict_cause(node_id: &str, index: usize) -> String {
    let bounded = bounded_node_locator(node_id);
    format!("assignment[{index}] node_id={bounded} already exists; atomic_rollback=true")
}

fn identity_conflict_refusal(
    run: &str,
    node_id: &str,
    index: Option<usize>,
) -> crate::fault::Refusal {
    let actual = match index {
        Some(ordinal) => identity_conflict_cause(node_id, ordinal),
        None => format!("node_id={}", bounded_node_locator(node_id)),
    };
    DomainRefusalCode::NodeIdentityConflict.check(
        Some(run),
        "node_matches_previous",
        crate::fault::CheckValue::Text("unique_node_id".to_owned()),
        crate::fault::CheckValue::Text(actual),
    )
}

#[derive(Deserialize, Serialize)]
pub(crate) struct ActiveNodes {
    nodes: Vec<ActiveNode>,
    truncated: bool,
}

#[derive(Deserialize, Serialize)]
struct ActiveNode {
    id: String,
    class: NodeClass,
    display_name: String,
    parent: String,
    goal: String,
    status: AgentStatus,
    opened_by_turn: Option<String>,
    tool_id: Option<String>,
    parent_tool_id: Option<String>,
}

pub(crate) fn active_nodes(db: &Connection, run: &str, scope: Option<&str>) -> Result<ActiveNodes> {
    let mut stmt = db.prepare(
        "WITH RECURSIVE visible(id) AS (
            SELECT ?2
            UNION
            SELECT n.id FROM nodes n JOIN visible v ON n.parent=v.id WHERE n.run=?1
        )
        SELECT n.id,n.parent,json_extract(n.input,'$[1]'),json_extract(n.input,'$[2]'),
            json_extract(o.payload,'$.class'),json_extract(o.payload,'$.display_name'),
            json_extract(o.payload,'$.opened_by_turn'),json_extract(o.payload,'$.tool_id'),
            json_extract(o.payload,'$.parent_tool_id'),
            (SELECT json_extract(s.payload,'$.status') FROM events s
             WHERE s.run=n.run AND s.kind='node.status' AND json_extract(s.payload,'$.node')=n.id
             ORDER BY s.seq DESC LIMIT 1),
            (SELECT j.phase FROM jobs j JOIN turns t USING(run,id)
             WHERE j.run=n.run AND t.role=n.id AND j.phase IN (?4,?5,?7) LIMIT 1)
        FROM nodes n JOIN events o ON o.run=n.run AND o.seq=n.opened
        WHERE n.run=?1 AND n.state=?6 AND json_extract(n.input,'$[1]') IN ('core','side_agent','subagent','swarm','workflow','worker')
            AND (?2 IS NULL OR ?2='core' OR n.id IN (SELECT id FROM visible))
        ORDER BY n.opened LIMIT ?3",
    )?;
    let mut rows = stmt.query(params![
        run,
        scope,
        ACTIVE_NODES_MAX + 1,
        JobPhase::Running.as_str(),
        JobPhase::Stopping.as_str(),
        NodePhase::Open.as_str(),
        JobPhase::AwaitingApproval.as_str()
    ])?;
    let mut nodes = Vec::with_capacity(ACTIVE_NODES_MAX);
    while let Some(row) = rows.next()? {
        if nodes.len() == ACTIVE_NODES_MAX {
            return Ok(ActiveNodes {
                nodes,
                truncated: true,
            });
        }
        let id: String = row.get(0)?;
        let class = match row.get::<_, Option<String>>(4)? {
            Some(class) => NodeClass::deserialize(StringDeserializer::<LabelError>::new(class))
                .context("read committed node class")?,
            None => match row.get::<_, String>(2)?.as_str() {
                "core" => NodeClass::Core,
                "side_agent" => NodeClass::Side,
                "subagent" => NodeClass::Subagent,
                "swarm" => NodeClass::Swarm,
                "workflow" => NodeClass::Workflow,
                "worker" => class_for_worker(worker_provider(db, run, &id, "subagent", "side")?)?,
                _ => bail!("unsupported_saved_node_class"),
            },
        };
        let status = match row.get::<_, Option<String>>(9)? {
            Some(status) => AgentStatus::deserialize(StringDeserializer::<LabelError>::new(status))
                .context("read committed agent status")?,
            None => match row.get::<_, Option<String>>(10)?.as_deref() {
                // A turn parked on owner approval is alive, waiting on the owner.
                Some("running" | "awaiting_approval") => AgentStatus::Running,
                Some("stopping") => AgentStatus::Interrupted,
                Some(_) => bail!("unsupported_saved_node_phase"),
                None => AgentStatus::PendingInit,
            },
        };
        let mut goal: String = row.get(3)?;
        goal.truncate(goal.floor_char_boundary(goal.len().min(SNAPSHOT_GOAL_BYTES_MAX)));
        nodes.push(ActiveNode {
            display_name: row
                .get::<_, Option<String>>(5)?
                .unwrap_or_else(|| id.clone()),
            id,
            parent: row.get(1)?,
            class,
            goal,
            status,
            opened_by_turn: row.get(6)?,
            tool_id: row.get(7)?,
            parent_tool_id: row.get(8)?,
        });
    }
    Ok(ActiveNodes {
        nodes,
        truncated: false,
    })
}

fn class_for_worker(kind: &str) -> Result<NodeClass> {
    match kind {
        "subagent" => Ok(NodeClass::Subagent),
        "side" => Ok(NodeClass::Side),
        _ => bail!("invalid_worker_node_class"),
    }
}

#[derive(Clone, Copy)]
pub(crate) struct DelegatedBy<'a> {
    pub turn: &'a str,
    pub tool_id: &'a str,
    pub parent_tool_id: Option<&'a str>,
    pub cause: i64,
    pub profile: &'a str,
    pub index: usize,
}

#[derive(Serialize)]
pub(crate) struct OpenedNode {
    seq: i64,
    id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    turn: Option<String>,
}

#[derive(Serialize)]
pub(crate) struct ClosedNode {
    state: NodePhase,
}

pub fn spawn(
    db: &mut Connection,
    run: &str,
    id: &str,
    parent: &str,
    kind: NodeKind,
    goal: &str,
) -> Result<OpenedNode> {
    let tx = db.transaction()?;
    let result = open(&tx, run, id, parent, kind, goal, None)?;
    tx.commit()?;
    Ok(result)
}

/// Open a subagent node delegated by a stepped agent's `delegate_subagents` call.
pub(crate) fn delegate(
    tx: &Transaction,
    run: &str,
    parent: &str,
    id: &str,
    goal: &str,
    by: DelegatedBy<'_>,
) -> Result<OpenedNode> {
    open(tx, run, id, parent, NodeKind::Subagent, goal, Some(by))
}

fn open(
    tx: &Transaction,
    run: &str,
    id: &str,
    parent: &str,
    kind: NodeKind,
    goal: &str,
    by: Option<DelegatedBy<'_>>,
) -> Result<OpenedNode> {
    crate::edition::require_for_run(tx, run, crate::edition::EditionFeature::Subagents)?;
    ensure!(
        identifier(id) && identifier(parent) && !matches!(id, "core" | "side" | "swarm-dispatch"),
        DomainRefusalCode::InvalidNode.required(Some(run), "node_and_parent_identifiers")
    );
    DomainRefusalCode::InvalidNode.text(Some(run), "assignment_goal_bytes", goal, 2048)?;
    let stored_kind = match kind {
        NodeKind::Core => "core",
        NodeKind::Side => "side_agent",
        NodeKind::Subagent => "subagent",
        NodeKind::Swarm => "swarm",
        NodeKind::Workflow => "workflow",
        NodeKind::Worker => "worker",
    };
    let input = json!([parent, stored_kind, goal]).to_string();
    if let Some((original, seq, delegated)) = tx
        .query_row(
            "SELECT input,opened,EXISTS(SELECT 1 FROM node_assignments a WHERE a.run=n.run AND a.node=n.id)
             FROM nodes n WHERE run=? AND id=?",
            params![run, id],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, bool>(2)?)),
        )
        .optional()?
    {
        ensure!(
            original == input && !delegated && by.is_none(),
            identity_conflict_refusal(run, id, by.map(|tool| tool.index))
        );
        return Ok(OpenedNode { seq, id: id.into(), turn: None });
    }
    let (parent_opened, depth) = parent_relation(tx, run, parent)?;
    let class = match kind {
        NodeKind::Core => NodeClass::Core,
        NodeKind::Side => NodeClass::Side,
        NodeKind::Subagent => NodeClass::Subagent,
        NodeKind::Swarm => NodeClass::Swarm,
        NodeKind::Workflow => NodeClass::Workflow,
        NodeKind::Worker => match parent {
            "core" => NodeClass::Subagent,
            "side" => NodeClass::Side,
            _ => class_for_worker(assignment(tx, run, parent, "subagent", "side")?.0)?,
        },
    };
    let cause = by.map_or(parent_opened, |tool| tool.cause);
    let seq = append_explicit(
        tx,
        run,
        "node.opened",
        cause,
        json!({
            "node":id,"parent":parent,"class":class,"display_name":id,"goal":goal,"depth":depth,
            "opened_by_turn":by.map(|tool|tool.turn),
            "tool_id":by.map(|tool|tool.tool_id),
            "parent_tool_id":by.and_then(|tool|tool.parent_tool_id),
        }),
        FactMetadata {
            actor: by.map_or(ActorRef::Owner, |_| ActorRef::Agent(parent)),
            cause: by.map_or(CauseRef::Node(parent), |tool| CauseRef::Tool(tool.tool_id)),
            subject: SubjectId::Node(id),
            turn: by.map(|tool| tool.turn),
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,NULL)",
        params![run, id, parent, input, depth, seq, NodePhase::Open.as_str()],
    )?;
    let Some(by) = by else {
        status(tx, run, id, seq, None, AgentStatus::PendingInit)?;
        return Ok(OpenedNode {
            seq,
            id: id.into(),
            turn: None,
        });
    };
    let turn = format!("node-{seq}");
    let queued = status(tx, run, id, seq, Some(&turn), AgentStatus::PendingInit)?;
    tx.execute(
        "INSERT INTO node_assignments VALUES(?,?,?)",
        params![run, id, turn],
    )?;
    let scheduled = wake_schedule(
        tx,
        run,
        queued,
        &turn,
        ActorRef::Agent(parent),
        CauseRef::Tool(by.tool_id),
        json!({"origin":"delegated","id":turn,"role":id,"node":id,"profile":by.profile,"opened":seq}),
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?,?,?,?,?,?)",
        params![
            run,
            turn,
            id,
            scheduled,
            by.profile,
            JobLifecycle::Ready.phase()
        ],
    )?;
    Ok(OpenedNode {
        seq,
        id: id.into(),
        turn: Some(turn),
    })
}

fn parent_relation(tx: &Transaction, run: &str, parent: &str) -> Result<(i64, u8)> {
    if matches!(parent, "core" | "side") {
        return Ok((1, 1));
    }
    let (opened, depth, state): (i64, u8, String) = tx
        .query_row(
            "SELECT opened,depth,state FROM nodes WHERE run=? AND id=?",
            params![run, parent],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?
        .ok_or_else(|| DomainRefusalCode::ParentRequired.required(Some(run), "parent_exists"))?;
    let refusal = DomainRefusalCode::ParentClosedOrDepthExhausted;
    ensure!(state == "open", refusal.required(Some(run), "parent_open"));
    let max_depth = crate::temper_config::load(tx)?.limits().max_agent_depth;
    ensure!(
        depth < max_depth,
        refusal.limit(Some(run), "parent_depth_lt", max_depth.into(), depth.into())
    );
    Ok((opened, depth + 1))
}

pub(crate) fn status(
    tx: &Transaction,
    run: &str,
    id: &str,
    seq: i64,
    turn: Option<&str>,
    status: AgentStatus,
) -> Result<i64> {
    status_with_settlement(tx, run, id, seq, turn, status, None)
}

fn status_with_settlement(
    tx: &Transaction,
    run: &str,
    id: &str,
    seq: i64,
    turn: Option<&str>,
    status: AgentStatus,
    settlement_cause: Option<SettlementCause>,
) -> Result<i64> {
    let payload = NodeStatusPayload {
        node: id,
        status,
        turn,
        settlement_cause,
        status_label: settlement_cause.map(SettlementCause::label),
    };
    let changed = append_explicit(
        tx,
        run,
        "node.status",
        seq,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: turn.map_or(CauseRef::Node(id), CauseRef::Turn),
            subject: SubjectId::Node(id),
            turn,
            kind_version: 1,
        },
    )?;
    crate::surface::delegation_node_changed(tx, run, id, changed, turn)?;
    Ok(changed)
}

pub(crate) fn turn_started(
    tx: &Transaction,
    run: &str,
    role: &str,
    turn: &str,
    seq: i64,
) -> Result<()> {
    if is_open(tx, run, role)? {
        status(tx, run, role, seq, Some(turn), AgentStatus::Running)?;
    }
    Ok(())
}

/// Close open `roots` and all of their recursive open descendants as `Shutdown`, stopping any
/// active (`Running` or `AwaitingApproval`) turns owned by cancelled nodes. Returns parked turn
/// IDs that the caller must pass to `turn_settlement::settle_stopped_parked` after commit.
fn close_subtree_nodes(
    tx: &Transaction,
    run: &str,
    roots: &[String],
    cause: i64,
    reason_text: &str,
    operation: &str,
) -> Result<Vec<String>> {
    if roots.is_empty() {
        return Ok(Vec::new());
    }
    let mut to_close: Vec<(i64, String)> = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    let mut descendants = tx.prepare(
        "WITH RECURSIVE tree(id) AS (
             SELECT id FROM nodes WHERE run=?1 AND id=?2
             UNION ALL
             SELECT n.id FROM nodes n JOIN tree t ON n.parent=t.id WHERE n.run=?1
         )
         SELECT n.depth, n.id FROM nodes n JOIN tree t USING(id)
         WHERE n.run=?1 AND n.state=?3 ORDER BY n.depth DESC, n.id",
    )?;
    for root in roots {
        let rows = descendants
            .query_map(params![run, root, NodePhase::Open.as_str()], |row| {
                Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        for (depth, id) in rows {
            if seen.insert(id.clone()) {
                to_close.push((depth, id));
            }
        }
    }
    drop(descendants);
    if to_close.is_empty() {
        return Ok(Vec::new());
    }
    to_close.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    for (_, node) in &to_close {
        close_fact(tx, run, node, cause, None, AgentStatus::Shutdown, reason_text)?;
    }
    let turns = tx
        .prepare(
            "SELECT j.id,j.seq,j.phase FROM jobs j JOIN turns t USING(run,id)
             JOIN nodes n ON n.run=t.run AND n.id=t.role
             WHERE j.run=?1 AND j.phase IN (?2,?3) AND n.state=?4 ORDER BY j.seq",
        )?
        .query_map(
            params![
                run,
                JobPhase::Running.as_str(),
                JobPhase::AwaitingApproval.as_str(),
                NodePhase::Cancelled.as_str()
            ],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?)),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut parked = Vec::new();
    for (turn, reservation, phase) in turns {
        if phase == JobPhase::AwaitingApproval.as_str() {
            crate::turn_settlement::stop_parked(
                tx,
                run,
                &turn,
                reservation,
                cause,
                CancelReason::User,
                operation,
            )?;
            parked.push(turn);
        } else {
            crate::turn_lifecycle::stop(tx, run, &turn, reservation, cause, CancelReason::User)?;
        }
    }
    Ok(parked)
}

/// W25G-004: propagate cancellation of a parent turn to every open delegated child node
/// (and recursive descendants) opened by `turn`, stopping their running or parked turns.
pub(crate) fn close_descendants_for_turn(
    tx: &Transaction,
    run: &str,
    turn: &str,
    cause: i64,
    reason_text: &str,
) -> Result<Vec<String>> {
    let roots = tx
        .prepare(
            "SELECT n.id FROM nodes n
             JOIN events o ON o.run=n.run AND o.seq=n.opened
             WHERE n.run=?1 AND n.state=?2 AND json_extract(o.payload,'$.opened_by_turn')=?3
             ORDER BY n.depth DESC, n.id",
        )?
        .query_map(params![run, NodePhase::Open.as_str(), turn], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    close_subtree_nodes(tx, run, &roots, cause, reason_text, turn)
}

pub(crate) fn turn_settled(
    tx: &Transaction,
    run: &str,
    role: &str,
    turn: &str,
    seq: i64,
    outcome: AgentStatus,
    left: Left<'_>,
) -> Result<Vec<String>> {
    if !is_open(tx, run, role)? {
        return Ok(Vec::new());
    }
    let delegated: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM node_assignments WHERE run=? AND node=? AND turn=?)",
        params![run, role, turn],
        |row| row.get(0),
    )?;
    if delegated {
        let settlement = turn_settlement_cause(tx, run, Some(turn), Some(seq), outcome)?;
        let text = crate::delegation::bounded(&left.closing(settlement));
        let children = tx
            .prepare("SELECT id FROM nodes WHERE run=?1 AND parent=?2 AND state=?3 ORDER BY depth DESC, id")?
            .query_map(params![run, role, NodePhase::Open.as_str()], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let parked = close_subtree_nodes(tx, run, &children, seq, "parent node settled", turn)?;
        close_fact(tx, run, role, seq, Some(turn), outcome, &text)?;
        crate::delegation::report_settled(tx, run, role, Some(turn), seq, settlement, left)?;
        return Ok(parked);
    } else {
        let status_after_turn = if outcome == AgentStatus::Shutdown {
            AgentStatus::Interrupted
        } else {
            outcome
        };
        status(tx, run, role, seq, Some(turn), status_after_turn)?;
    }
    Ok(Vec::new())
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum NodePhase {
    Open,
    Complete,
    Cancelled,
    Failed,
}

impl NodePhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Open => "open",
            Self::Complete => "complete",
            Self::Cancelled => "cancelled",
            Self::Failed => "failed",
        }
    }
}

fn is_open(tx: &Transaction, run: &str, role: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM nodes WHERE run=? AND id=? AND state=?)",
        params![run, role, NodePhase::Open.as_str()],
        |row| row.get(0),
    )?)
}

pub(crate) fn close_fact(
    tx: &Transaction,
    run: &str,
    id: &str,
    cause: i64,
    turn: Option<&str>,
    outcome: AgentStatus,
    result: &str,
) -> Result<i64> {
    let phase = match outcome {
        AgentStatus::Completed => NodePhase::Complete,
        AgentStatus::Shutdown => NodePhase::Cancelled,
        AgentStatus::Errored => NodePhase::Failed,
        _ => bail!("terminal_node_status_required"),
    }
    .as_str();
    tx.execute(
        "UPDATE nodes SET state=?,result=? WHERE run=? AND id=?",
        params![phase, result, run, id],
    )?;
    tx.execute(
        "UPDATE module_jobs SET state=?3 WHERE run=?1 AND role=?2 AND state IN (?4,?5,?6)",
        params![
            run,
            id,
            crate::advice::jobs::ModuleJobExit::Cancelled.as_str(),
            JobLifecycle::Ready.phase(),
            JobLifecycle::Paused.phase(),
            WakeLifecycle::Blocked.phase()
        ],
    )?;
    let settlement = turn_settlement_cause(tx, run, turn, Some(cause), outcome)?;
    let status = status_with_settlement(tx, run, id, cause, turn, outcome, Some(settlement))?;
    let closed_payload = NodeClosedPayload {
        node: id,
        status: outcome,
        turn,
        settlement_cause: settlement,
        status_label: settlement.label(),
        summary: result,
    };
    let seq = append_explicit(
        tx,
        run,
        "node.closed",
        status,
        closed_payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: turn.map_or(CauseRef::Node(id), CauseRef::Turn),
            subject: SubjectId::Node(id),
            turn,
            kind_version: 1,
        },
    )?;
    Ok(seq)
}

pub fn assignment<'a>(
    db: &Connection,
    run: &str,
    role: &str,
    core: &'a str,
    side: &'a str,
) -> Result<(&'a str, String)> {
    let (kind, goal): (String, String) = db
        .query_row(
            "SELECT json_extract(input,'$[1]'),json_extract(input,'$[2]')
             FROM nodes WHERE run=? AND id=? AND state=?",
            params![run, role, NodePhase::Open.as_str()],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::OpenDelegatedNodeRequired.required(Some(run), "open_delegated_node")
        })?;
    let provider = match kind.as_str() {
        "core" | "subagent" => core,
        "side_agent" => side,
        "swarm" | "workflow" | "worker" => worker_provider(db, run, role, core, side)?,
        _ => bail!(
            DomainRefusalCode::OpenDelegatedNodeRequired.required(Some(run), "open_delegated_node")
        ),
    };
    Ok((provider, goal))
}

fn worker_provider<'a>(
    db: &Connection,
    run: &str,
    role: &str,
    core: &'a str,
    side: &'a str,
) -> Result<&'a str> {
    let (kind, parent): (String, String) = db
        .query_row(
            "WITH RECURSIVE lineage(id,parent,kind,depth) AS (
             SELECT id,parent,json_extract(input,'$[1]'),depth
             FROM nodes WHERE run=?1 AND id=?2
             UNION ALL
             SELECT n.id,n.parent,json_extract(n.input,'$[1]'),n.depth
             FROM nodes n JOIN lineage branch ON n.id=branch.parent AND n.depth=branch.depth-1
             WHERE n.run=?1
         )
         SELECT kind,parent FROM lineage
         WHERE kind IN ('core','subagent','side_agent') OR parent IN ('core','side')
         ORDER BY depth DESC LIMIT 1",
            params![run, role],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::WorkerBranchRequired.required(Some(run), "worker_branch_exists")
        })?;
    match (kind.as_str(), parent.as_str()) {
        ("core" | "subagent", _) => Ok(core),
        ("side_agent", _) => Ok(side),
        (_, "core") => Ok(core),
        (_, "side") => Ok(side),
        _ => bail!(
            DomainRefusalCode::InvalidWorkerBranch.required(Some(run), "worker_branch_supported")
        ),
    }
}

pub fn close(
    db: &mut Connection,
    run: &str,
    id: &str,
    cancel: bool,
    result: &str,
) -> Result<ClosedNode> {
    ensure!(
        result.len() <= 2048,
        DomainRefusalCode::ResultTooLarge.limit(
            Some(run),
            "result_bytes_lte",
            2048,
            result.len() as u64
        )
    );
    let tx = db.transaction()?;
    let (state, opened, previous): (String, i64, Option<String>) = tx
        .query_row(
            "SELECT state,opened,result FROM nodes WHERE run=? AND id=?",
            params![run, id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?
        .ok_or_else(|| DomainRefusalCode::NodeRequired.required(Some(run), "node_exists"))?;
    let state = NodePhase::deserialize(StringDeserializer::<LabelError>::new(state))
        .context("read committed node phase")?;
    let next = if cancel {
        NodePhase::Cancelled
    } else {
        NodePhase::Complete
    };
    if state != NodePhase::Open {
        ensure!(
            state == next && previous.as_deref() == Some(result),
            DomainRefusalCode::TerminalConflict
                .required(Some(run), "terminal_state_and_result_match")
        );
        return Ok(ClosedNode { state });
    }
    let mut children=tx.prepare("WITH RECURSIVE tree(id) AS (SELECT id FROM nodes WHERE run=?1 AND parent=?2 UNION ALL SELECT n.id FROM nodes n JOIN tree t ON n.parent=t.id WHERE n.run=?1) SELECT nodes.id,opened FROM nodes JOIN tree USING(id) WHERE run=?1 AND state=?3 ORDER BY depth DESC,id")?;
    let active = children
        .query_map(params![run, id, NodePhase::Open.as_str()], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    drop(children);
    ensure!(
        cancel || active.is_empty(),
        DomainRefusalCode::ChildrenOutstanding.limit(
            Some(run),
            "open_descendants_eq",
            0,
            active.len() as u64
        )
    );
    let active_turns: u64 = tx.query_row(
        &format!(
            "SELECT count(*) FROM jobs j JOIN turns t USING(run,id)
         WHERE j.run=? AND t.role=? AND j.phase IN ({})",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ),
        params![run, id],
        |r| r.get(0),
    )?;
    ensure!(
        cancel || active_turns == 0,
        DomainRefusalCode::TurnOutstanding.limit(Some(run), "active_turns_eq", 0, active_turns)
    );
    let outcome = if cancel {
        AgentStatus::Shutdown
    } else {
        AgentStatus::Completed
    };
    let seq = close_fact(&tx, run, id, opened, None, outcome, result)?;
    for (child, _) in active {
        close_fact(&tx, run, &child, seq, None, AgentStatus::Shutdown, result)?;
    }
    if !cancel && !result.is_empty() {
        let parent: String = tx.query_row(
            "SELECT parent FROM nodes WHERE run=? AND id=?",
            params![run, id],
            |r| r.get(0),
        )?;
        let delivered = crate::journal::append_explicit(
            &tx,
            run,
            "agent.message",
            seq,
            json!({"from":id,"to":parent,"summary":result,"mode":"queue"}),
            FactMetadata {
                actor: ActorRef::Agent(id),
                cause: CauseRef::Node(id),
                subject: SubjectId::Node(&parent),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO inbox VALUES(?,?,?,?,NULL)",
            params![run, delivered, parent, result],
        )?;
    }
    crate::delegation::report_closed(&tx, run, id, seq, cancel, result)?;
    let mut parked = Vec::new();
    if cancel {
        let turns = tx
            .prepare(
                "SELECT j.id,j.seq,j.phase FROM jobs j JOIN turns t USING(run,id)
             JOIN nodes n ON n.run=t.run AND n.id=t.role
             WHERE j.run=? AND j.phase IN (?,?) AND n.state=? ORDER BY j.seq",
            )?
            .query_map(
                params![
                    run,
                    JobPhase::Running.as_str(),
                    JobPhase::AwaitingApproval.as_str(),
                    NodePhase::Cancelled.as_str()
                ],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?)),
            )?
            .collect::<Result<Vec<_>, _>>()?;
        for (turn, reservation, phase) in turns {
            let reason = engine_core::lifecycle::CancelReason::User;
            if phase == JobPhase::AwaitingApproval.as_str() {
                // A parked turn has no actor: deny its approvals, settle after commit.
                crate::turn_settlement::stop_parked(&tx, run, &turn, reservation, seq, reason, id)?;
                parked.push(turn);
            } else {
                crate::turn_lifecycle::stop(&tx, run, &turn, reservation, seq, reason)?;
            }
        }
    }
    tx.commit()?;
    for turn in parked {
        crate::turn_settlement::settle_stopped_parked(db, run, &turn)?;
    }
    Ok(ClosedNode { state: next })
}

#[cfg(test)]
mod w25g_cancel_tests {
    use super::*;

    #[test]
    fn cancelling_parent_turn_closes_delegated_descendants_and_stops_their_turns() -> Result<()> {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-w25g004-{}-{nanos}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "r-w25g004";
        db.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
        db.execute("INSERT INTO run_state(run, phase) VALUES(?1, 'active')", [run])?;
        {
            let tx = db.transaction()?;
            let start_seq = append_explicit(
                &tx,
                run,
                "run.started",
                0,
                json!({}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::System("test"),
                    subject: SubjectId::Run(run),
                    turn: None,
                    kind_version: 1,
                },
            )?;
            // Parent turn running on core.
            let p_seq = append_explicit(
                &tx,
                run,
                "turn.reserved",
                start_seq,
                json!({"id": "turn-parent", "role": "core"}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::System("test"),
                    subject: SubjectId::Turn("turn-parent"),
                    turn: Some("turn-parent"),
                    kind_version: 1,
                },
            )?;
            tx.execute("INSERT INTO turns VALUES(?1,'turn-parent','core',?2,NULL)", params![run, p_seq])?;
            tx.execute("INSERT INTO jobs VALUES(?1,'turn-parent',?2,'rev1','inkling-2-mini','running')", params![run, p_seq])?;

            // Child node opened by turn-parent, plus grandchild node opened under child.
            let c_open = append_explicit(
                &tx,
                run,
                "node.opened",
                p_seq,
                json!({"node": "sub-1", "parent": "core", "opened_by_turn": "turn-parent"}),
                FactMetadata {
                    actor: ActorRef::Agent("core"),
                    cause: CauseRef::Turn("turn-parent"),
                    subject: SubjectId::Node("sub-1"),
                    turn: Some("turn-parent"),
                    kind_version: 1,
                },
            )?;
            tx.execute(
                "INSERT INTO nodes VALUES(?1,'sub-1','core','task',1,?2,'open',NULL)",
                params![run, c_open],
            )?;
            let gc_open = append_explicit(
                &tx,
                run,
                "node.opened",
                c_open,
                json!({"node": "sub-1-a", "parent": "sub-1", "opened_by_turn": "turn-child"}),
                FactMetadata {
                    actor: ActorRef::Agent("sub-1"),
                    cause: CauseRef::Node("sub-1"),
                    subject: SubjectId::Node("sub-1-a"),
                    turn: None,
                    kind_version: 1,
                },
            )?;
            tx.execute(
                "INSERT INTO nodes VALUES(?1,'sub-1-a','sub-1','subtask',2,?2,'open',NULL)",
                params![run, gc_open],
            )?;

            // Both child and grandchild have active running turns.
            let c_turn_seq = append_explicit(
                &tx,
                run,
                "turn.reserved",
                gc_open,
                json!({"id": "turn-child", "role": "sub-1"}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Node("sub-1"),
                    subject: SubjectId::Turn("turn-child"),
                    turn: Some("turn-child"),
                    kind_version: 1,
                },
            )?;
            tx.execute("INSERT INTO turns VALUES(?1,'turn-child','sub-1',?2,NULL)", params![run, c_turn_seq])?;
            tx.execute("INSERT INTO jobs VALUES(?1,'turn-child',?2,'rev1','inkling-2-mini','running')", params![run, c_turn_seq])?;

            let gc_turn_seq = append_explicit(
                &tx,
                run,
                "turn.reserved",
                c_turn_seq,
                json!({"id": "turn-grandchild", "role": "sub-1-a"}),
                FactMetadata {
                    actor: ActorRef::Engine,
                    cause: CauseRef::Node("sub-1-a"),
                    subject: SubjectId::Turn("turn-grandchild"),
                    turn: Some("turn-grandchild"),
                    kind_version: 1,
                },
            )?;
            tx.execute("INSERT INTO turns VALUES(?1,'turn-grandchild','sub-1-a',?2,NULL)", params![run, gc_turn_seq])?;
            tx.execute("INSERT INTO jobs VALUES(?1,'turn-grandchild',?2,'rev1','inkling-2-mini','running')", params![run, gc_turn_seq])?;
            tx.commit()?;
        }

        crate::turn_settlement::cancel(&mut db, run, "turn-parent")?;

        let states: Vec<(String, String)> = db
            .prepare("SELECT id, state FROM nodes WHERE run=?1 ORDER BY id")?
            .query_map([run], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?;
        assert_eq!(
            states,
            vec![
                ("sub-1".to_owned(), "cancelled".to_owned()),
                ("sub-1-a".to_owned(), "cancelled".to_owned()),
            ]
        );
        let phases: Vec<(String, String)> = db
            .prepare("SELECT id, phase FROM jobs WHERE run=?1 ORDER BY id")?
            .query_map([run], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?;
        assert_eq!(
            phases,
            vec![
                ("turn-child".to_owned(), "stopping".to_owned()),
                ("turn-grandchild".to_owned(), "stopping".to_owned()),
                ("turn-parent".to_owned(), "stopping".to_owned()),
            ]
        );

        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
