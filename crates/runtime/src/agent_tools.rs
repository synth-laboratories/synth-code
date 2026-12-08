//! Agent tools on Temper stepped turns: the closed tool set, its per-class grants, and the
//! shared side-agent tools (SIDE_AGENTS_SPEC §1 Tools row, §3; SYN-6425).
//!
//! Grants are profile data: `[temper.tools.<class>] allow` in `synth-code.toml`, keyed by role
//! class (core, subagent, sideagent), never by agent name. A call to an agent tool the caller's
//! class is not granted is answered with the typed refusal `tool_not_granted`.
//!
//! Replay: every effectful handler here records its output in `agent_tool_receipts` under the
//! call's key (`tool_registry::effect_id`) in the step's dispatch transaction. A replayed call
//! returns the recorded output and appends nothing, on top of the step loop's own rule that a
//! settled call is never redispatched.
//!
//! Registration seam for other lanes: a lane adds one line to [`LANE_TOOLS`] in its own marked
//! slot (`// lane:<name>`), pairing a [`LaneTool`] spec with its typed handler
//! (`fn(&Transaction, &StepContext, &ToolCall) -> Result<ToolDispatch>`) that lives in the lane's
//! own module. Dispatch finds lane tools by name; no [`AgentTool`] variant is needed. Grants for
//! it go in `[temper.tools.<class>] allow`.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::{
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id, refused},
};

/// Run facts one `read_journal` call returns (limits.toml `read_journal_rows_max`).
const READ_JOURNAL_ROWS: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;
/// A notice is one line, bounded like an agent message.
const NOTICE_BYTES: usize = 2048;

/// Every agent tool the registry knows. Closed: a new tool is a new variant.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum AgentTool {
    DelegateSubagents,
    QueueTo,
    NotifyUser,
    ReadJournal,
    /// Panel tools; handlers in `agent_tools/ui.rs`.
    SetWorkflowStatus,
    HideMonitor,
    OpenSideAgentPanel,
    /// Never dispatched for agents: owner-only view management (see `agent_tools/ui.rs`).
    UiManage,
}

impl AgentTool {
    pub(crate) const ALL: [Self; 8] = [
        Self::DelegateSubagents,
        Self::QueueTo,
        Self::NotifyUser,
        Self::ReadJournal,
        Self::SetWorkflowStatus,
        Self::HideMonitor,
        Self::OpenSideAgentPanel,
        Self::UiManage,
    ];

    pub(crate) const fn name(self) -> &'static str {
        match self {
            Self::DelegateSubagents => "delegate_subagents",
            Self::QueueTo => "queue_to",
            Self::NotifyUser => "notify_user",
            Self::ReadJournal => "read_journal",
            Self::SetWorkflowStatus => "set_workflow_status",
            Self::HideMonitor => "hide_monitor",
            Self::OpenSideAgentPanel => "open_side_agent_panel",
            Self::UiManage => "ui_manage",
        }
    }

    pub(crate) fn from_name(name: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|tool| tool.name() == name)
    }

    /// Whether this runtime executes the tool; an undispatched tool is never advertised.
    pub(crate) const fn dispatches(self) -> bool {
        matches!(
            self,
            Self::DelegateSubagents
                | Self::QueueTo
                | Self::NotifyUser
                | Self::ReadJournal
                | Self::SetWorkflowStatus
                | Self::HideMonitor
                | Self::OpenSideAgentPanel
        )
    }
}

/// A tool another lane registers through [`LANE_TOOLS`].
pub(crate) struct LaneTool {
    pub(crate) name: &'static str,
    pub(crate) description: &'static str,
    /// JSON Schema text.
    pub(crate) parameters: &'static str,
    pub(crate) handler: fn(&Transaction, &StepContext<'_>, &ToolCall<'_>) -> Result<ToolDispatch>,
}

/// One line per lane tool, inserted under its lane's slot. Dispatch grants them like any agent
/// tool, from `[temper.tools.<class>] allow`.
pub(crate) const LANE_TOOLS: &[LaneTool] = &[
    // lane:wakes (`schedule_wake`, `cancel_wake`)
    crate::wakes::schedule::SCHEDULE, // lane:wakes
    crate::wakes::schedule::CANCEL, // lane:wakes
    // lane:monitors (`monitor_*`)
    crate::monitors::tools::CREATE, // lane:monitors
    crate::monitors::tools::UPDATE, // lane:monitors
    crate::monitors::tools::DELETE, // lane:monitors
    crate::monitors::tools::LIST, // lane:monitors
    // lane:profile
    profile::REVISE, // lane:profile
    profile::ADD, // lane:profile
    profile::REMOVE, // lane:profile
    profile::ROLLBACK, // lane:profile
    // lane:playbook
    crate::playbooks::tools::APPEND_LESSON, // lane:playbook
    crate::playbooks::tools::REVISE, // lane:playbook
    crate::playbooks::tools::ROLLBACK, // lane:playbook
    panel::UPDATE, // lane:visualizer
    crate::playbooks::tools::PROMOTE, // lane:playbook2
    crate::playbooks::tools::STRIKE, // lane:playbook2
    // lane:advisoragent (`hillclimb_read`, `glyph_summarize`)
    advisor::HILLCLIMB_READ, // lane:advisoragent
    advisor::GLYPH_SUMMARIZE, // lane:advisoragent
    // lane:memory (`memory_read`)
    memory::MEMORY_READ, // lane:memory
];

/// The agent tools `actor`'s class is granted, from `[temper.tools.<class>] allow`.
pub(crate) fn granted(tx: &Transaction, run: &str, actor: &str) -> Result<Vec<String>> {
    let class = crate::messaging::role_class(tx, run, actor)?;
    let mut tools = crate::messaging::tool_grants(tx, &class)?;
    // Public edition, `subagents` pack off: no agent tool is offered or dispatched (SYN-6299).
    if !crate::edition::run_offers(tx, run, crate::edition::EditionFeature::Subagents)? {
        tools.retain(|name| AgentTool::from_name(name).is_none());
    }
    Ok(tools)
}

/// The `tools` allowlist of `actor`'s entry in the applied agent set, or `None` when the set
/// has no entry for it (core, delegates, the anonymous `side` step). Enabled or not, an entry
/// bounds its actor: a disabled agent that runs as a delegate keeps its own list.
fn entry_tools(tx: &Transaction, run: &str, actor: &str) -> Result<Option<Vec<String>>> {
    Ok(crate::profile_agents::store::active(tx, run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == actor))
        .map(|entry| entry.tools))
}

/// The agent tools `actor` may call on any step role: its class grant, narrowed by its agent
/// entry's `tools` when the applied set has one (SYN-6492: a class grant alone never admits a
/// tool the agent's own list leaves out).
pub(crate) fn effective(tx: &Transaction, run: &str, actor: &str) -> Result<Vec<String>> {
    let mut tools = granted(tx, run, actor)?;
    if let Some(entry) = entry_tools(tx, run, actor)? {
        tools.retain(|name| entry.iter().any(|tool| tool == name));
    }
    Ok(tools)
}

/// The effective tool set of a side step (SYN-6425 decision): the `sideagent` class grant
/// intersected with the `tools` allowlist of the actor's entry in the applied agent set. No
/// applied set, or no entry for the actor (today's advisory step runs as `side`), is the empty
/// set, so that step stays tool-less with `tool_choice` none.
pub(crate) fn side_tools(tx: &Transaction, run: &str, actor: &str) -> Result<Vec<String>> {
    if entry_tools(tx, run, actor)?.is_none() {
        return Ok(Vec::new());
    }
    effective(tx, run, actor)
}

/// Test fixture: the shipped policy with the `sideagent` grant replaced by `allow` (a TOML
/// array body, e.g. `"\"queue_to\""`). Errors if the shipped section moved, so a fixture can
/// never silently fall back to the shipped grant.
#[cfg(test)]
pub(crate) fn policy_with_side_grant(allow: &str) -> Result<String> {
    use anyhow::Context as _;
    let shipped = include_str!("../synth-code.toml");
    let head = "[temper.tools.sideagent]\nallow = [";
    let start = shipped.find(head).context("shipped policy has a [temper.tools.sideagent] allow list")? + head.len();
    let end = start + shipped[start..].find(']').context("sideagent allow list is closed")?;
    Ok(format!("{}{allow}{}", &shipped[..start], &shipped[end..]))
}

/// Whether `name` is a side-agent tool or a lane tool (anything else is a workspace or unknown tool).
pub(crate) fn is_agent_or_lane_tool(name: &str) -> bool {
    AgentTool::from_name(name).is_some() || LANE_TOOLS.iter().any(|tool| tool.name == name)
}

/// Whether `actor` may call `name` (`effective`: class grant and the agent's own list);
/// refusals are model-visible, never engine faults.
pub(crate) fn check_grant(tx: &Transaction, step: &StepContext<'_>, name: &str) -> Result<Option<ToolRefusalCode>> {
    let granted = effective(tx, step.run, step.actor)?;
    Ok((!granted.iter().any(|g| g == name)).then_some(ToolRefusalCode::ToolNotGranted))
}

/// Dispatch a granted side-agent tool or lane tool; `None` when `name` is not one of them.
pub(crate) fn dispatch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Option<Result<ToolDispatch>> {
    let handler: fn(&Transaction, &StepContext<'_>, &ToolCall<'_>) -> Result<ToolDispatch> =
        match AgentTool::from_name(call.name) {
            Some(AgentTool::QueueTo) => queue_to,
            Some(AgentTool::NotifyUser) => notify_user,
            Some(AgentTool::ReadJournal) => read_journal,
            _ => LANE_TOOLS.iter().find(|tool| tool.name == call.name)?.handler,
        };
    // The registry checked the caller's grant before routing here.
    Some(handler(tx, step, call))
}

/// The recorded output of an already-dispatched call, or `None` for a first dispatch.
fn recorded(tx: &Transaction, step: &StepContext<'_>, operation: &str) -> Result<Option<ToolDispatch>> {
    let output: Option<String> = tx
        .query_row(
            "SELECT response FROM agent_tool_receipts WHERE run=? AND turn=? AND operation=?",
            params![step.run, step.turn, operation],
            |row| row.get(0),
        )
        .optional()?;
    Ok(output.map(|output_json| ToolDispatch::Completed { output_json }))
}

fn record(tx: &Transaction, step: &StepContext<'_>, operation: &str, call: &ToolCall<'_>, dispatch: &ToolDispatch) -> Result<()> {
    if let ToolDispatch::Completed { output_json } = dispatch {
        tx.execute(
            "INSERT INTO agent_tool_receipts VALUES(?,?,?,?,?)",
            params![step.run, step.turn, operation, call.arguments, output_json],
        )?;
    }
    Ok(())
}

/// Run `work` once per call key; a replay returns its recorded output.
pub(crate) fn once( // lane:playbook (visibility)
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    work: impl FnOnce(&str) -> Result<ToolDispatch>,
) -> Result<ToolDispatch> {
    let key = effect_id(step.identity, step.step, call.call_id);
    let operation = format!("{}:{key}", call.name);
    if let Some(dispatch) = recorded(tx, step, &operation)? {
        return Ok(dispatch);
    }
    let dispatch = work(&key)?;
    record(tx, step, &operation, call, &dispatch)?;
    Ok(dispatch)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct QueueArgs {
    role: String,
    message: String,
}

/// Whether the caller's per-agent grant admits `target` (`grants.queue_to` of its entry in the
/// applied agent set). An actor with no entry there (core, delegates, the anonymous `side` step)
/// is bound by its class `queue` grant alone, which `messaging::queue_to` checks.
fn queue_target_granted(tx: &Transaction, step: &StepContext<'_>, target: &str) -> Result<bool> {
    let entry = crate::profile_agents::store::active(tx, step.run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == step.actor));
    Ok(entry.is_none_or(|entry| entry.grants.queue_to.iter().any(|granted| granted == target)))
}

/// `queue_to(role, message)`: queue a message within the caller's class `queue` grant and its
/// agent entry's `grants.queue_to`.
fn queue_to(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<QueueArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !queue_target_granted(tx, step, &args.role)? {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    once(tx, step, call, |_| {
        let receipt = crate::messaging::queue_to(tx, step.run, step.actor, step.cause, step.turn, &args.role, &args.message);
        match receipt {
            Ok(receipt) => complete(&receipt),
            Err(error) => Err(error),
        }
    })
    .or_else(|error| match crate::tool_registry::effect_refusal_code(&error) {
        ToolRefusalCode::EffectDeliveryRefused => Err(error),
        code => Ok(refused(code)),
    })
}

#[derive(Deserialize, Serialize, Clone, Copy)]
#[serde(rename_all = "snake_case")]
enum NoticeLevel {
    Info,
    Warning,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NoticeArgs {
    text: String,
    level: NoticeLevel,
}

#[derive(Serialize)]
struct NoticeOutput {
    notice: i64,
}

/// `notify_user(text, level)`: a passive journaled notice row (`agent.notice`); no bell.
fn notify_user(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<NoticeArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if args.text.is_empty() || args.text.len() > NOTICE_BYTES || args.text.contains('\n') {
        return Ok(refused(ToolRefusalCode::NoticeTextInvalid));
    }
    once(tx, step, call, |key| {
        let notice = append_explicit(
            tx,
            step.run,
            "agent.notice",
            step.cause,
            json!({"from":step.actor,"text":args.text,"level":args.level,"call":key}),
            FactMetadata {
                actor: ActorRef::Agent(step.actor),
                cause: CauseRef::Turn(step.turn),
                subject: SubjectId::Node(step.actor),
                turn: Some(step.turn),
                kind_version: 1,
            },
        )?;
        complete(&NoticeOutput { notice })
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadJournalArgs {
    #[serde(default)]
    kinds: Vec<String>,
    since: i64,
}

#[derive(Serialize)]
struct JournalRow {
    seq: i64,
    kind: String,
    cause: Option<i64>,
    payload: Box<serde_json::value::RawValue>,
}

#[derive(Serialize)]
struct ReadJournalOutput {
    facts: Vec<JournalRow>,
    /// More facts match past the last returned `seq`; page with `since` set to it.
    truncated: bool,
    /// Actionable guidance when a caller passed non-dotted kinds (e.g. digest section names).
    #[serde(skip_serializing_if = "Option::is_none")]
    hint: Option<String>,
}

/// `read_journal(kinds?, since)`: read-only, at most `read_journal_rows_max` facts after `since`.
fn read_journal(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<ReadJournalArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let non_dotted: Vec<String> = args
        .kinds
        .iter()
        .filter(|kind| !kind.contains('.'))
        .map(|kind| format!("{kind:?}"))
        .collect();
    let hint = (!non_dotted.is_empty()).then(|| {
        format!(
            "Non-dotted kinds ({}) match no journal events; kinds must be dotted event kinds \
             (e.g. effect.refused, turn.finished, tool.finished, source.fact, monitor.fired), \
             not digest section names (turns, failures, tool_calls). Omit kinds or pass [] to \
             read all events since `since`.",
            non_dotted.join(", ")
        )
    });
    let kinds = serde_json::to_string(&args.kinds)?;
    let mut statement = tx.prepare(
        "SELECT seq,kind,cause,payload FROM events WHERE run=?1 AND seq>?2
         AND (json_array_length(?3)=0 OR kind IN (SELECT value FROM json_each(?3)))
         ORDER BY seq LIMIT ?4",
    )?;
    let mut facts = statement
        .query_map(params![step.run, args.since, kinds, READ_JOURNAL_ROWS as i64 + 1], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, Option<i64>>(2)?, row.get::<_, String>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let truncated = facts.len() > READ_JOURNAL_ROWS;
    facts.truncate(READ_JOURNAL_ROWS);
    let facts = facts
        .into_iter()
        .map(|(seq, kind, cause, payload)| {
            Ok(JournalRow { seq, kind, cause, payload: serde_json::value::RawValue::from_string(payload)? })
        })
        .collect::<Result<Vec<_>>>()?;
    complete(&ReadJournalOutput { facts, truncated, hint })
}

pub(crate) const QUEUE_TO_SCHEMA: &str = r#"{"type":"object","properties":{"role":{"type":"string"},"message":{"type":"string"}},"required":["role","message"],"additionalProperties":false}"#;
pub(crate) const NOTIFY_USER_SCHEMA: &str = r#"{"type":"object","properties":{"text":{"type":"string"},"level":{"enum":["info","warning"]}},"required":["text","level"],"additionalProperties":false}"#;
pub(crate) const READ_JOURNAL_SCHEMA: &str = r#"{"type":"object","properties":{"kinds":{"type":"array","items":{"type":"string"},"description":"Optional dotted journal event kinds (e.g. effect.refused, turn.finished, tool.finished, source.fact, monitor.fired). Do NOT pass digest section names (turns, failures, tool_calls). Omit kinds or pass [] to read all events since `since`."},"since":{"type":"integer","description":"Return events with seq strictly greater than this cursor."}},"required":["since"],"additionalProperties":false}"#;

pub(crate) mod panel; // lane:visualizer
pub(crate) mod advisor; // lane:advisoragent
pub(crate) mod memory; // lane:memory
pub(crate) mod profile;
pub(crate) mod profile_diff;
pub(crate) mod ui;

#[cfg(test)]
#[path = "agent_tools_tests.rs"]
mod tests;
