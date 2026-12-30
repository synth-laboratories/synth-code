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
use serde_json::{Value, json};

mod draft_criteria;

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
    // lane:swarms (`swarm_launch`, `swarm_status`, `swarm_cancel`)
    crate::swarms::LAUNCH, // lane:swarms
    crate::swarms::STATUS, // lane:swarms
    crate::swarms::CANCEL, // lane:swarms
    plan::UPDATE,
    crate::capacity::EXPAND,
    crate::agent_box::agent_run::core_tools::STATUS,
    crate::agent_box::agent_run::core_tools::LAUNCH,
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
    author_view::AUTHOR_GLYPH_VIEW, // SYN-6504
    bounded_comparison::RUN_BOUNDED_COMPARISON, // SYN-6506
    crate::playbooks::tools::PROMOTE, // lane:playbook2
    crate::playbooks::tools::STRIKE, // lane:playbook2
    // lane:advisoragent (`hillclimb_read`, `glyph_summarize`)
    advisor::HILLCLIMB_READ, // lane:advisoragent
    advisor::GLYPH_SUMMARIZE, // lane:advisoragent
    evidence::HILLCLIMB_EVIDENCE, // lane:advisoragent (SYN-6492)
    // lane:memory (`memory_read`, `research_record_*`)
    memory::MEMORY_READ, // lane:memory
    research_record::APPEND, // lane:memory (SYN-6638)
    research_record::QUERY, // lane:memory (SYN-6638)
    research_record::WITHDRAW, // lane:memory (SYN-6638)
    research_record::VERIFY_CITATIONS, // lane:memory (SYN-6638)
    research_record::SUMMARY, // lane:memory (SYN-6638)
    research_record::WALKTHROUGH_COMPILE_AND_FILE, // lane:memory (SYN-6647)
    research_record::WALKTHROUGH_READ, // lane:memory (SYN-6647)
    FINISH_REVIEW,
    crate::figures::COMPUTE,
    crate::handoff_disposition::RESOLVE,
    crate::handoff_decision::ADVANCE,
];

const FINISH_REVIEW: LaneTool = LaneTool {
    name: "finish_review",
    description: "Record an Advisor grade review. Use recommend with one action and exact producer records, no_change with evidence, or abstain with a short reason. A recommendation queues the action for Core. Reserve the reason field for abstain.",
    parameters: r#"{
        "type":"object","additionalProperties":false,"required":["outcome","evidence"],
        "properties":{
            "outcome":{"type":"string","enum":["recommend","no_change","abstain"]},
            "action":{"type":"string","description":"For recommend only. Give Core one concrete action on a single line, at most 1,024 bytes."},
            "reason":{"type":"string","description":"Required for abstain only. Name the missing evidence on one line, at most 512 bytes."},
            "decision":{"type":"string","enum":["advance","hold","needs_evidence"],"description":"Optional for recommend only. State what the recommendation supports for a configured advance decision."},
            "disposition":{"type":"string","enum":["satisfied","violated","unavailable","in_doubt"],"description":"Optional typed review disposition for paired producer reviews."},
            "source_fact_seq":{"type":"integer","minimum":1,"description":"Optional pinned source.fact sequence for paired producer reviews."},
            "source_fact_id":{"type":"string","description":"Optional pinned source.fact id for paired producer reviews."},
            "criterion_digest":{"type":"string","description":"Optional active owner criterion SHA-256 digest for paired producer reviews."},
            "paired_worlds":{"type":"array","maxItems":16,"items":{"type":"object","additionalProperties":false,
                "required":["source","seq","world","seed_rollout","champion_rollout"],"properties":{
                    "source":{"type":"string"},
                    "seq":{"type":"integer","minimum":1},
                    "world":{"type":"string"},
                    "seed_rollout":{"type":"string"},
                    "champion_rollout":{"type":"string"}}}},
            "confidence_interval":{"type":"object","additionalProperties":false,
                "required":["low","high"],"properties":{
                    "low":{"type":"number"},
                    "high":{"type":"number"},
                    "mean":{"type":"number"},
                    "pairs":{"type":"integer","minimum":0},
                    "method":{"type":"string"}}},
            "figures":{"type":"array","maxItems":16,"description":"Every rate, mean or difference this review states. The runtime sets its own value from compute_figures beside each one.","items":{"type":"object","additionalProperties":false,
                "required":["figure","stated"],"properties":{
                    "figure":{"type":"string","description":"The name given to compute_figures in this turn."},
                    "stated":{"type":"string","description":"The number exactly as your review gives it, such as 77.5% or 2.5 pp."}}}},
            "evidence":{"type":"array","maxItems":16,"items":{"type":"object","additionalProperties":false,
                "required":["seq","source","record"],"properties":{
                    "seq":{"type":"integer","minimum":1,"description":"The committed producer fact sequence, or read_receipt_seq from the cited Tanha entry."},
                    "source":{"type":"string","description":"Exact registered source ID, or tanha for a cited standard."},
                    "record":{"type":"string","description":"Copy the episode ID or receipt value from inside the producer fact payload, or the Tanha entry's id. The enclosing fact is already identified by source and seq. Cite an episode ID and its receipt separately when both are useful."}}}}
        }
    }"#,
    handler: crate::review_handoff::finish_review,
};

/// The agent tools `actor`'s class is granted, from `[temper.tools.<class>] allow`.
pub(crate) fn granted(tx: &Transaction, run: &str, actor: &str) -> Result<Vec<String>> {
    let class = crate::messaging::role_class(tx, run, actor)?;
    let mut tools = crate::messaging::tool_grants(tx, &class)?;
    // Public edition, `subagents` pack off: no agent tool is offered or dispatched (SYN-6299).
    if !crate::edition::run_offers(tx, run, crate::edition::EditionFeature::Subagents)? {
        tools.retain(|name| AgentTool::from_name(name).is_none()
            && !matches!(name.as_str(), "finish_review" | crate::figures::NAME | "resolve_handoff" | "advance_review")
            && !research_record::is_tool(name));
    }
    // SYN-6638: cross-session research-record tools are exposed only while `memory` is active.
    if tools.iter().any(|name| research_record::is_tool(name)) && !memory::memory_enabled(tx, run)? {
        tools.retain(|name| !research_record::is_tool(name));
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

/// The effective tool set of a side step (SYN-6425 decision): the `sideagent` class grant, and the
/// file reads that `[temper.tools.<name>]` gives this agent alone,
/// intersected with the `tools` allowlist of the actor's entry in the applied agent set. No
/// applied set, or no entry for the actor (today's advisory step runs as `side`), is the empty
/// set, so that step stays tool-less with `tool_choice` none.
pub(crate) fn side_tools(tx: &Transaction, run: &str, actor: &str) -> Result<Vec<String>> {
    let Some(entry) = entry_tools(tx, run, actor)? else {
        return Ok(Vec::new());
    };
    let mut tools = effective(tx, run, actor)?;
    for name in crate::messaging::side_agent_grants(tx, actor)? {
        // The agent's own grant is for reading files; every other tool is the class's to give.
        if crate::tool_registry::is_side_read_tool(&name) && entry.contains(&name) && !tools.contains(&name) {
            tools.push(name);
        }
    }
    Ok(tools)
}

/// Test fixture: the shipped policy without Advisor's own grant, and with the `sideagent` grant replaced by `allow` (a TOML
/// array body, e.g. `"\"queue_to\""`). Errors if the shipped section moved, so a fixture can
/// never silently fall back to the shipped grant.
#[cfg(test)]
pub(crate) fn policy_with_side_grant(allow: &str) -> Result<String> {
    use anyhow::Context as _;
    let own = "[temper.tools.advisor]\nallow = [\"read_file\", \"count_bytes\"]\n";
    let shipped = include_str!("../synth-code.toml");
    anyhow::ensure!(shipped.contains(own), "shipped policy has Advisor's own grant");
    let shipped = shipped.replace(own, "");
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
    monitor_fact_seq: Option<i64>,
    role: String,
    message: Option<String>,
    forward_message_seq: Option<i64>,
    request: Option<String>,
    #[serde(default)]
    required_reviews: Option<Vec<String>>,
    #[serde(default)]
    prerequisites: Option<Vec<String>>,
}

/// Whether the caller's per-agent grant admits `target` (`grants.queue_to` of its entry in the
/// applied agent set). An actor with no entry there (core, delegates, the anonymous `side` step)
/// is bound by its class `queue` grant alone, which `messaging::queue_to` checks.
pub(crate) fn queue_target_granted(tx: &Transaction, step: &StepContext<'_>, target: &str) -> Result<bool> {
    let entry = crate::profile_agents::store::active(tx, step.run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == step.actor));
    Ok(entry.is_none_or(|entry| entry.grants.queue_to.iter().any(|granted| granted == target)))
}

/// An admitted wake can finish, but only while its monitor exists can it hand work on.
/// Check both the supplied fact and the turn's own wake. Omitting the fact on retry must
/// not bypass Remove. A new monitor reusing the name has a later firing sequence.
fn removed_monitor_origin(tx: &Transaction, step: &StepContext<'_>, fact: Option<i64>) -> Result<bool> {
    let wake = step.turn.strip_prefix("woken-").and_then(|seq| seq.parse::<i64>().ok());
    if fact.is_none() && wake.is_none() {
        return Ok(false);
    }
    Ok(tx.query_row(
        "SELECT EXISTS(
            SELECT 1 FROM events origin JOIN events removed
                ON removed.run=origin.run AND removed.seq>origin.seq
            WHERE origin.run=?1 AND removed.kind='monitor.removed'
              AND json_extract(removed.payload,'$.actor')='owner'
              AND json_extract(removed.payload,'$.identity.owner_role')=?2
              AND ((origin.seq=?3 AND origin.kind='monitor.fired'
                    AND json_extract(origin.payload,'$.monitor_id')=json_extract(removed.payload,'$.identity.monitor_id'))
                OR (origin.seq=?4 AND origin.kind='wake.fired'
                    AND json_extract(origin.payload,'$.key')='monitor:'||json_extract(removed.payload,'$.identity.monitor_id')))
        )",
        params![step.run, step.actor, fact, wake],
        |row| row.get(0),
    )?)
}

/// `queue_to(role, message)`: queue a message within the caller's class `queue` grant and its
/// agent entry's `grants.queue_to`.
fn queue_to(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<QueueArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if args.request.as_ref().is_some_and(|request| args.forward_message_seq.is_none()
        || request.trim().is_empty() || request.len() > 512 || request.contains(['\r', '\n'])) {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    if args.monitor_fact_seq.is_some() && (args.message.is_none() || args.forward_message_seq.is_some()) {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    if !queue_target_granted(tx, step, &args.role)? {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    if step.actor == "advisor" && args.role == "core"
        && crate::review_handoff::uses_typed_finish(tx, step.run, step.turn)?
    {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let guard_body = args.message.as_deref().or(args.request.as_deref()).unwrap_or("");
    if let Some(rejection) = check_action_boundary(
        tx,
        step,
        &ActionBoundaryRequest {
            stage: "queue_to",
            target: Some(&args.role),
            body: guard_body,
            forward_message_seq: args.forward_message_seq,
            required_reviews: args.required_reviews.as_deref(),
            prerequisites: args.prerequisites.as_deref(),
        },
    )? {
        return Ok(rejection);
    }
    once(tx, step, call, |_| {
        if removed_monitor_origin(tx, step, args.monitor_fact_seq)? {
            return Ok(refused(ToolRefusalCode::Domain(
                crate::domain_refusal::DomainRefusalCode::MonitorControlMissing,
            )));
        }
        if let Some(seq) = args.monitor_fact_seq {
            let (Some(text), None) = (args.message, args.forward_message_seq) else {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            };
            return match crate::messaging::queue_monitor(tx, step, &args.role, text, seq)? {
                Some(receipt) => complete(&receipt),
                None => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
            };
        }
        let mut review = None;
        let message = match (args.message, args.forward_message_seq) {
            (Some(text), None) => text,
            (None, Some(seq)) if args.role != step.actor => {
                let original = tx.query_row(
                    "SELECT json_extract(payload,'$.summary') FROM events
                     WHERE run=? AND seq=? AND kind='agent.message' AND json_extract(payload,'$.to')=?",
                    params![step.run, seq, step.actor],
                    |row| row.get::<_, String>(0),
                ).optional()?;
                let Some(text) = original else {
                    return Ok(not_delivered());
                };
                let outcome: Option<(i64, String, bool)> = tx.query_row(
                    "SELECT seq,json_extract(payload,'$.evidence'),EXISTS(SELECT 1 FROM inbox
                        WHERE run=?1 AND seq=?2 AND recipient=?3 AND consumed IS NOT NULL)
                     FROM events WHERE run=?1 AND kind='advisor.review.finished'
                       AND json_extract(payload,'$.message_seq')=?2",
                    params![step.run, seq, step.actor],
                    |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                ).optional()?;
                if let Some((review_seq, evidence, captured)) = outcome {
                    if !captured {
                        return Ok(not_delivered());
                    }
                    review = Some((review_seq, serde_json::from_str::<Vec<Value>>(&evidence)?));
                }
                if args.role == "visualizer" && review.is_some() && args.request.is_none() {
                    return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
                }
                match args.request.as_deref() {
                    Some(request) => format!("Request from {}: {request}\nForwarded message #{seq}: {text}", step.actor),
                    None => text,
                }
            }
            _ => return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
        };
        let receipt = match args.forward_message_seq {
            Some(message_seq) => crate::messaging::forward_to(tx, step, &args.role, message,
                crate::messaging::Forward { message_seq, request: args.request.as_deref(), review }),
            None => crate::messaging::queue_to(tx, step.run, step.actor, step.cause, step.turn, &args.role, &message),
        };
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
    #[serde(default)]
    required_reviews: Option<Vec<String>>,
    #[serde(default)]
    prerequisites: Option<Vec<String>>,
}

#[derive(Serialize)]
struct NoticeOutput {
    notice: i64,
}

/// Marker inserted by `draft_verifier.py` before the serialized JSON verification packet.
const DRAFT_VERIFY_MARKER: &str = "\nVerification request (JSON evidence):\n";
/// Maximum findings in a structured draft verification assessment (mirrors `draft_verifier.py`).
const DRAFT_FINDINGS_MAX: usize = 4;

/// `forward_message_seq` is no message that was delivered to the caller.
fn not_delivered() -> ToolDispatch {
    crate::tool_registry::refused_with(
        ToolRefusalCode::MessageNotDelivered,
        crate::effect_refusal::EffectRefusal {
            code: "message_not_delivered".to_owned(),
            stage: "queue_to".to_owned(),
            cause: "No message with this number was delivered to you. Leave forward_message_seq out and \
                    send your own words in message.".to_owned(),
        },
    )
}

fn notice_refusal(code: ToolRefusalCode, refusal_code: &str, cause: impl AsRef<str>) -> ToolDispatch {
    crate::tool_registry::refused_with(
        code,
        crate::effect_refusal::EffectRefusal {
            code: refusal_code.to_owned(),
            stage: "notify_user".to_owned(),
            cause: crate::effect_refusal::bounded_cause(cause.as_ref()),
        },
    )
}

#[derive(Deserialize)]
struct NoticeInputParts {
    parts: Vec<engine_core::input_queue::Part>,
}

#[derive(Deserialize)]
struct DraftVerifyPacket {
    brief: DraftVerifyBrief,
    #[serde(default)]
    evidence: Vec<DraftVerifyEvidence>,
    draft: Option<String>,
    criteria: Option<Vec<draft_criteria::Criterion>>,
}

#[derive(Deserialize)]
struct DraftVerifyBrief {
    revision: String,
}

#[derive(Deserialize)]
struct DraftVerifyEvidence {
    id: String,
    revision: String,
    #[serde(default)]
    text: String,
}

struct DraftReviewContext {
    sources: std::collections::BTreeMap<String, String>,
    typed_verdict: Option<&'static str>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DraftAssessmentNotice {
    verdict: String,
    resonance: Option<f64>,
    confidence: String,
    findings: Vec<DraftFindingNotice>,
    next_step: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DraftFindingNotice {
    kind: String,
    status: String,
    location: String,
    source_id: String,
    source_revision: String,
    reason: String,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum NoticeSeqField {
    Int(i64),
    Invalid(serde::de::IgnoredAny),
}

#[derive(Deserialize)]
struct StructuredCitation {
    #[serde(default)]
    seq: Option<NoticeSeqField>,
    #[serde(default)]
    fact_seq: Option<NoticeSeqField>,
    #[serde(default)]
    event_seq: Option<NoticeSeqField>,
    #[serde(default)]
    message_seq: Option<NoticeSeqField>,
    #[serde(default)]
    source_id: Option<String>,
    #[serde(default)]
    source_revision: Option<String>,
}

#[derive(Deserialize)]
struct StructuredNotice {
    #[serde(default)]
    seq: Option<NoticeSeqField>,
    #[serde(default)]
    fact_seq: Option<NoticeSeqField>,
    #[serde(default)]
    event_seq: Option<NoticeSeqField>,
    #[serde(default)]
    message_seq: Option<NoticeSeqField>,
    #[serde(default)]
    source_id: Option<String>,
    #[serde(default)]
    source_revision: Option<String>,
    #[serde(default)]
    findings: Option<Vec<StructuredCitation>>,
    #[serde(default)]
    citations: Option<Vec<StructuredCitation>>,
}

/// Load allowed `source_id -> revision` entries when `step.turn` is a draft-verification turn.
fn load_draft_review_sources(
    tx: &Transaction,
    step: &StepContext<'_>,
) -> Result<std::result::Result<Option<DraftReviewContext>, ToolDispatch>> {
    let payload: Option<String> = tx
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='input.received' \
             AND (json_extract(payload,'$.id')=?2 OR seq=(SELECT cause FROM turns WHERE run=?1 AND id=?2)) \
             ORDER BY seq DESC LIMIT 1",
            params![step.run, step.turn],
            |row| row.get(0),
        )
        .optional()?;
    let Some(payload) = payload else {
        return Ok(Ok(None));
    };
    let Ok(received) = serde_json::from_str::<NoticeInputParts>(&payload) else {
        return Ok(Ok(None));
    };
    let mut content = String::new();
    for (index, part) in received.parts.into_iter().enumerate() {
        if index > 0 {
            content.push('\n');
        }
        match part {
            engine_core::input_queue::Part::Text { text } => content.push_str(&text),
            engine_core::input_queue::Part::Blob { sha256, bytes } => {
                let Ok(blob) = crate::blobs::text(
                    tx,
                    step.run,
                    &sha256,
                    bytes,
                    engine_core::input_queue::BLOB_BYTES_MAX,
                ) else {
                    return Ok(Ok(None));
                };
                content.push_str(&blob);
            }
        }
    }
    let Some((_, tail)) = content.split_once(DRAFT_VERIFY_MARKER) else {
        return Ok(Ok(None));
    };
    let Ok(packet) = serde_json::from_str::<DraftVerifyPacket>(tail) else {
        return Ok(Err(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_packet_invalid",
            "bound draft verification packet could not be parsed for inline citation check",
        )));
    };
    let typed_verdict = match &packet.criteria {
        Some(criteria) => match packet.draft.as_deref().ok_or("typed criteria require a draft")
            .and_then(|draft| draft_criteria::verdict(criteria, draft, &packet.evidence))
        {
            Ok(verdict) => Some(verdict),
            Err(cause) => return Ok(Err(notice_refusal(
                ToolRefusalCode::NoticeTextInvalid, "verifier_criterion_invalid", cause,
            ))),
        },
        None => None,
    };
    let mut allowed = std::collections::BTreeMap::new();
    allowed.insert("brief".to_owned(), packet.brief.revision.trim().to_owned());
    for item in packet.evidence {
        allowed.insert(item.id.trim().to_owned(), item.revision.trim().to_owned());
    }
    let mut stmt = tx.prepare(
        "SELECT json_extract(e.payload,'$.id'), json_extract(e.payload,'$.path'), \
                COALESCE(json_extract(e.payload,'$.commit'),''), json_extract(e.payload,'$.sha256') \
         FROM events e JOIN fact_metadata f USING(run,seq) \
         WHERE e.run=?1 AND e.kind='memory.read.recorded' AND f.turn=?2 \
           AND json_extract(e.payload,'$.role')='advisor' \
           AND json_extract(e.payload,'$.store')='tanha' \
         ORDER BY e.seq ASC",
    )?;
    let rows = stmt.query_map(params![step.run, step.turn], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, String>(2)?,
            row.get::<_, String>(3)?,
        ))
    })?;
    for row in rows {
        let (id, path, commit, sha256) = row?;
        let in_standards = std::path::Path::new(&path)
            .parent()
            .and_then(|parent| parent.file_name())
            .and_then(|name| name.to_str())
            == Some("standards");
        if in_standards {
            let revision = if commit.is_empty() { sha256 } else { commit };
            allowed.insert(format!("tanha/{id}"), revision);
        }
    }
    Ok(Ok(Some(DraftReviewContext { sources: allowed, typed_verdict })))
}

fn validate_draft_assessment_notice(
    trimmed: &str,
    review: &DraftReviewContext,
) -> Option<ToolDispatch> {
    let notice = match serde_json::from_str::<DraftAssessmentNotice>(trimmed) {
        Ok(parsed) => parsed,
        Err(error) => {
            return Some(notice_refusal(
                ToolRefusalCode::NoticeTextInvalid,
                "verifier_notice_invalid",
                format!("draft assessment JSON did not match contract: {error}"),
            ));
        }
    };
    let allowed = &review.sources;
    if let Some(expected) = review.typed_verdict {
        if notice.verdict != expected {
            return Some(notice_refusal(ToolRefusalCode::NoticeTextInvalid,
                "verifier_criterion_mismatch", format!("Typed criteria require verdict {expected:?}")));
        }
    }
    if !matches!(notice.verdict.as_str(), "ready" | "revise" | "insufficient_evidence")
        || !matches!(notice.confidence.as_str(), "low" | "medium" | "high")
        || notice.findings.is_empty()
        || notice.findings.len() > DRAFT_FINDINGS_MAX
        || notice.next_step.trim().is_empty()
    {
        return Some(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_notice_invalid",
            "draft assessment requires valid verdict, confidence, 1..=4 findings, and non-empty next_step",
        ));
    }
    let mut req_fail = false;
    let mut req_unknown = false;
    let mut any_unknown = false;
    for (idx, finding) in notice.findings.iter().enumerate() {
        if !matches!(finding.kind.as_str(), "requirement" | "preference" | "inference")
            || !matches!(finding.status.as_str(), "pass" | "fail" | "unknown")
            || finding.location.trim().is_empty()
            || finding.reason.trim().is_empty()
        {
            return Some(notice_refusal(
                ToolRefusalCode::NoticeTextInvalid,
                "verifier_notice_invalid",
                format!("finding[{idx}] requires valid kind, status, location, and reason"),
            ));
        }
        if finding.kind == "requirement" && finding.status == "fail" {
            req_fail = true;
        }
        if finding.kind == "requirement" && finding.status == "unknown" {
            req_unknown = true;
        }
        if finding.status == "unknown" {
            any_unknown = true;
        }
        let sid = finding.source_id.trim();
        let rev = finding.source_revision.trim();
        let source = allowed.get_key_value(sid);
        if source.is_none_or(|(_, expected)| expected != rev) {
            let field = if source.is_some() { "source_revision" } else { "source_id" };
            let mut cause = format!(
                "finding[{idx}] invalid {field}. Copy source_id and source_revision as separate fields."
            );
            let example = source
                .or_else(|| allowed.iter().find(|(_, expected)| expected.as_str() == rev))
                .or_else(|| allowed.get_key_value("brief"));
            if let Some((id, revision)) = example {
                let pair = json!({"source_id": id, "source_revision": revision}).to_string();
                let guidance = format!("{cause} Example: {}", pair.replace(' ', "\\u0020"));
                if crate::effect_refusal::bounded_cause(&guidance) == guidance {
                    cause = guidance;
                }
            }
            return Some(notice_refusal(ToolRefusalCode::EvidenceRefInvalid, "verifier_citation_invalid", cause));
        }
    }
    let valid_score = matches!(notice.resonance, Some(score) if [0.0, 0.25, 0.5, 0.75, 1.0].contains(&score));
    if req_fail && notice.verdict != "revise" {
        return Some(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_notice_invalid",
            "failed binding requirement requires verdict \"revise\"",
        ));
    }
    if !req_fail && req_unknown && notice.verdict != "insufficient_evidence" {
        return Some(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_notice_invalid",
            "unknown binding requirement requires verdict \"insufficient_evidence\"",
        ));
    }
    if notice.verdict == "insufficient_evidence" && (!any_unknown || notice.resonance.is_some()) {
        return Some(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_notice_invalid",
            "insufficient_evidence requires an unknown finding and resonance null",
        ));
    }
    if notice.verdict != "insufficient_evidence" && !valid_score {
        return Some(notice_refusal(
            ToolRefusalCode::NoticeTextInvalid,
            "verifier_notice_invalid",
            "scored verdict requires resonance in {0, 0.25, 0.5, 0.75, 1}",
        ));
    }
    None
}

fn validate_seq_field(
    tx: &Transaction,
    run: &str,
    label: &str,
    field: Option<&NoticeSeqField>,
) -> Result<Option<ToolDispatch>> {
    let Some(field) = field else {
        return Ok(None);
    };
    let seq = match field {
        NoticeSeqField::Int(seq) if *seq > 0 => *seq,
        NoticeSeqField::Int(seq) => {
            return Ok(Some(notice_refusal(
                ToolRefusalCode::EvidenceRefInvalid,
                "citation_seq_invalid",
                format!("{label} must be a positive journal seq, got {seq}"),
            )));
        }
        NoticeSeqField::Invalid(_) => {
            return Ok(Some(notice_refusal(
                ToolRefusalCode::EvidenceRefInvalid,
                "citation_seq_invalid",
                format!("{label} must be a positive integer journal seq"),
            )));
        }
    };
    let exists: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND seq=?2)",
        params![run, seq],
        |row| row.get(0),
    )?;
    if !exists {
        return Ok(Some(notice_refusal(
            ToolRefusalCode::EvidenceRefInvalid,
            "citation_seq_not_found",
            format!("{label} seq {seq} does not exist in run {run}"),
        )));
    }
    Ok(None)
}

fn validate_citation_fields(
    tx: &Transaction,
    run: &str,
    prefix: &str,
    seq: Option<&NoticeSeqField>,
    fact_seq: Option<&NoticeSeqField>,
    event_seq: Option<&NoticeSeqField>,
    message_seq: Option<&NoticeSeqField>,
    source_id: Option<&str>,
    source_revision: Option<&str>,
) -> Result<Option<ToolDispatch>> {
    for (name, field) in [
        ("seq", seq),
        ("fact_seq", fact_seq),
        ("event_seq", event_seq),
        ("message_seq", message_seq),
    ] {
        let label = if prefix.is_empty() { name.to_owned() } else { format!("{prefix}.{name}") };
        if let Some(rejection) = validate_seq_field(tx, run, &label, field)? {
            return Ok(Some(rejection));
        }
    }
    let scope = if prefix.is_empty() { "notice" } else { prefix };
    if let Some(raw_id) = source_id {
        let sid = raw_id.trim();
        if sid.is_empty() || matches!(sid, "source_id" | "source" | "id") {
            return Ok(Some(notice_refusal(
                ToolRefusalCode::EvidenceRefInvalid,
                "citation_source_invalid",
                format!("{scope} cites empty or placeholder source_id {raw_id:?}"),
            )));
        }
        if let Some(tanha_id) = sid.strip_prefix("tanha/") {
            let mut stmt = tx.prepare(
                "SELECT COALESCE(json_extract(payload,'$.commit'),''), json_extract(payload,'$.sha256') \
                 FROM events WHERE run=?1 AND kind='memory.read.recorded' \
                   AND json_extract(payload,'$.store')='tanha' \
                   AND json_extract(payload,'$.id')=?2",
            )?;
            let revisions: Vec<String> = stmt
                .query_map(params![run, tanha_id], |row| {
                    let commit: String = row.get(0)?;
                    let sha256: String = row.get(1)?;
                    Ok(if commit.is_empty() { sha256 } else { commit })
                })?
                .collect::<rusqlite::Result<_>>()?;
            if revisions.is_empty() {
                return Ok(Some(notice_refusal(
                    ToolRefusalCode::EvidenceRefInvalid,
                    "verifier_citation_invalid",
                    format!("{scope} cites unread standard {sid:?}"),
                )));
            }
            if let Some(raw_rev) = source_revision {
                let rev = raw_rev.trim();
                if !revisions.iter().any(|recorded| recorded == rev) {
                    return Ok(Some(notice_refusal(
                        ToolRefusalCode::EvidenceRefInvalid,
                        "verifier_citation_invalid",
                        format!("{scope} source_revision {rev:?} does not match recorded {sid}"),
                    )));
                }
            }
        }
    }
    if let Some(raw_rev) = source_revision {
        let rev = raw_rev.trim();
        if rev.is_empty() || matches!(rev, "source_revision" | "revision") {
            return Ok(Some(notice_refusal(
                ToolRefusalCode::EvidenceRefInvalid,
                "citation_revision_invalid",
                format!("{scope} cites empty or placeholder source_revision {raw_rev:?}"),
            )));
        }
    }
    Ok(None)
}

fn validate_structured_notice(
    tx: &Transaction,
    step: &StepContext<'_>,
    text: &str,
) -> Result<Option<ToolDispatch>> {
    let trimmed = text.trim();
    if !trimmed.starts_with('{') && !step.turn.starts_with("verify-") {
        return Ok(None);
    }
    let review_sources = match load_draft_review_sources(tx, step)? {
        Ok(sources) => sources,
        Err(rejection) => return Ok(Some(rejection)),
    };
    if let Some(allowed) = review_sources {
        return Ok(validate_draft_assessment_notice(trimmed, &allowed));
    }
    if !trimmed.starts_with('{') {
        return Ok(None);
    }
    let parsed = match serde_json::from_str::<StructuredNotice>(trimmed) {
        Ok(notice) => notice,
        Err(error) => {
            return Ok(Some(notice_refusal(
                ToolRefusalCode::NoticeTextInvalid,
                "notice_json_invalid",
                format!("malformed inline JSON notice: {error}"),
            )));
        }
    };
    if let Some(rejection) = validate_citation_fields(
        tx,
        step.run,
        "",
        parsed.seq.as_ref(),
        parsed.fact_seq.as_ref(),
        parsed.event_seq.as_ref(),
        parsed.message_seq.as_ref(),
        parsed.source_id.as_deref(),
        parsed.source_revision.as_deref(),
    )? {
        return Ok(Some(rejection));
    }
    for (group, entries) in [("findings", parsed.findings), ("citations", parsed.citations)] {
        if let Some(items) = entries {
            for (idx, item) in items.iter().enumerate() {
                let prefix = format!("{group}[{idx}]");
                if let Some(rejection) = validate_citation_fields(
                    tx,
                    step.run,
                    &prefix,
                    item.seq.as_ref(),
                    item.fact_seq.as_ref(),
                    item.event_seq.as_ref(),
                    item.message_seq.as_ref(),
                    item.source_id.as_deref(),
                    item.source_revision.as_deref(),
                )? {
                    return Ok(Some(rejection));
                }
            }
        }
    }
    Ok(None)
}

/// `notify_user(text, level)`: a passive journaled notice row (`agent.notice`); no bell.
fn notify_user(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<NoticeArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if args.text.is_empty() || args.text.len() > NOTICE_BYTES || args.text.contains('\n') {
        return Ok(refused(ToolRefusalCode::NoticeTextInvalid));
    }
    // SYN-6492: every `hc://` citation must parse, and name the run's bound Hillclimb run.
    let Ok(refs) = evidence_ref::refs_in(&args.text) else {
        return Ok(refused(ToolRefusalCode::EvidenceRefInvalid));
    };
    if !evidence::refs_in_scope(tx, step.run, &refs)? {
        return Ok(refused(ToolRefusalCode::RunOutOfScope));
    }
    if let Some(rejection) = validate_structured_notice(tx, step, &args.text)? {
        return Ok(rejection);
    }
    if let Some(rejection) = check_action_boundary(
        tx,
        step,
        &ActionBoundaryRequest {
            stage: "notify_user",
            target: None,
            body: &args.text,
            forward_message_seq: None,
            required_reviews: args.required_reviews.as_deref(),
            prerequisites: args.prerequisites.as_deref(),
        },
    )? {
        return Ok(rejection);
    }
    once(tx, step, call, |key| {
        if !crate::side_angel::notice_permitted(tx, step.run, step.actor, &args.text)? {
            return Ok(refused(ToolRefusalCode::NoticeTextInvalid));
        }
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
        crate::side_angel::notice(tx, step.run, step.turn, step.actor, notice, &args.text)?;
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
        // What a reviewer thinks of an action is not for agents: it would teach them how to get past it.
        "SELECT seq,kind,cause,payload FROM events WHERE run=?1 AND seq>?2 AND kind<>'auto_approve.reviewed'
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

pub(crate) const QUEUE_TO_SCHEMA: &str = r#"{"type":"object","properties":{"role":{"type":"string"},"message":{"type":"string"},"monitor_fact_seq":{"type":"integer","minimum":1,"description":"For a monitor notification, supply the monitor.fired journal seq. Reuses the first delivery per recipient and occurrence. Plain message only."},"forward_message_seq":{"type":"integer","minimum":1,"description":"Forward the exact text of an incoming agent.message from this run to a different recipient. Supply this or message."},"request":{"type":"string","maxLength":512,"description":"With forward_message_seq, attach the current task for the recipient before the original finding. One line, up to 512 bytes."}},"required":["role"],"additionalProperties":false}"#;
pub(crate) const NOTIFY_USER_SCHEMA: &str = r#"{"type":"object","properties":{"text":{"type":"string"},"level":{"enum":["info","warning"]}},"required":["text","level"],"additionalProperties":false}"#;
pub(crate) const READ_JOURNAL_SCHEMA: &str = r#"{"type":"object","properties":{"kinds":{"type":"array","items":{"type":"string"},"description":"Optional dotted journal event kinds (e.g. effect.refused, turn.finished, tool.finished, source.fact, monitor.fired, mcp.event). Do NOT pass digest section names (turns, failures, tool_calls). Omit kinds or pass [] to read all events since `since`."},"since":{"type":"integer","description":"Return events with seq strictly greater than this cursor."}},"required":["since"],"additionalProperties":false}"#;

/// Inputs evaluated by the fail-closed action-boundary review and prerequisite guard (`05B`, `08B`).
pub(crate) struct ActionBoundaryRequest<'a> {
    pub(crate) stage: &'static str,
    pub(crate) target: Option<&'a str>,
    pub(crate) body: &'a str,
    pub(crate) forward_message_seq: Option<i64>,
    pub(crate) required_reviews: Option<&'a [String]>,
    pub(crate) prerequisites: Option<&'a [String]>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum TaskState {
    Completed,
    Incomplete,
    Blocked,
}

/// Persist a 7-word max UI description for a delegated subagent node in `temper_descriptions`.
#[allow(dead_code, reason = "wired from delegation::delegate once delegation.rs adds description")]
pub(crate) fn save_subagent_description(
    tx: &Transaction,
    run: &str,
    node_id: &str,
    raw_description: Option<&str>,
) -> Result<Option<String>> {
    let Some(clamped) = crate::wakes::clamp_seven_words(raw_description) else {
        return Ok(None);
    };
    crate::wakes::save_description(tx, run, "subagent", node_id, Some(&clamped))
}

#[derive(Deserialize)]
struct RecordedDelegateArgs {
    assignments: Vec<RecordedAssignment>,
}

#[derive(Deserialize)]
struct RecordedAssignment {
    id: String,
    goal: String,
    #[serde(default)]
    #[allow(dead_code, reason = "accepted for recorded delegate_subagents arguments with descriptions")]
    description: Option<String>,
}

struct DelegatedChild {
    id: String,
    goal: String,
    opened: i64,
    state: TaskState,
}

struct RefusedDelegation {
    id: String,
    goal: String,
    seq: i64,
}

fn action_boundary_refusal(
    code: crate::domain_refusal::DomainRefusalCode,
    stage: &str,
    cause: impl AsRef<str>,
) -> ToolDispatch {
    crate::tool_registry::refused_with(
        ToolRefusalCode::Domain(code),
        crate::effect_refusal::EffectRefusal {
            code: code.name().to_owned(),
            stage: stage.to_owned(),
            cause: crate::effect_refusal::bounded_cause(cause.as_ref()),
        },
    )
}

fn task_stem(id: &str) -> &str {
    let trimmed = id.trim();
    for marker in ["-retry", "_retry", "-attempt", "_attempt"] {
        if let Some((prefix, tail)) = trimmed.rsplit_once(marker) {
            let suffix = tail.trim_start_matches(['-', '_']);
            if !prefix.is_empty() && (suffix.is_empty() || suffix.bytes().all(|b| b.is_ascii_digit())) {
                return prefix;
            }
        }
    }
    trimmed
}

fn contains_token(haystack_lower: &str, token: &str) -> bool {
    let bytes = haystack_lower.as_bytes();
    let needle = token.as_bytes();
    if needle.is_empty() || needle.len() > bytes.len() {
        return false;
    }
    let is_word = |b: u8| b.is_ascii_alphanumeric();
    let mut start = 0;
    while let Some(offset) = haystack_lower[start..].find(token) {
        let pos = start + offset;
        let end = pos + needle.len();
        let left_ok = pos == 0 || !is_word(bytes[pos - 1]);
        let right_ok = end == bytes.len() || !is_word(bytes[end]);
        if left_ok && right_ok {
            return true;
        }
        start = pos + 1;
    }
    false
}

fn is_review_assignment(id: &str, goal: &str) -> bool {
    let id_lower = id.to_ascii_lowercase();
    let goal_lower = goal.to_ascii_lowercase();
    const REVIEW_TOKENS: &[&str] = &[
        "review",
        "reviewer",
        "audit",
        "auditor",
        "signoff",
        "sign-off",
        "sign_off",
        "verifier",
        "independent review",
        "peer review",
    ];
    REVIEW_TOKENS
        .iter()
        .any(|tok| contains_token(&id_lower, tok) || contains_token(&goal_lower, tok))
}

fn load_delegated_children(tx: &Transaction, run: &str, parent: &str) -> Result<Vec<DelegatedChild>> {
    let mut stmt = tx.prepare(
        "SELECT n.id, COALESCE(json_extract(n.input,'$[1]'),''), COALESCE(json_extract(n.input,'$[2]'),''),
                n.opened, n.state,
                (SELECT json_extract(e.payload,'$.status') FROM events e
                 WHERE e.run=n.run AND e.kind='node.closed' AND json_extract(e.payload,'$.node')=n.id
                 ORDER BY e.seq DESC LIMIT 1),
                (SELECT json_extract(e.payload,'$.settlement_cause') FROM events e
                 WHERE e.run=n.run AND e.kind='node.closed' AND json_extract(e.payload,'$.node')=n.id
                 ORDER BY e.seq DESC LIMIT 1)
         FROM nodes n
         WHERE n.run=?1 AND n.parent=?2
         ORDER BY n.opened ASC",
    )?;
    let rows = stmt
        .query_map(params![run, parent], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, String>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, Option<String>>(6)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut children = Vec::new();
    for (id, kind, goal, opened, node_state, closed_status, settlement_cause) in rows {
        if kind != "subagent" {
            continue;
        }
        let state = if node_state == "open" {
            TaskState::Incomplete
        } else if node_state == "complete" {
            let status_ok = closed_status.as_deref().is_none_or(|status| status == "completed");
            let cause_ok = settlement_cause.as_deref().is_none_or(|cause| cause == "completed");
            if status_ok && cause_ok {
                TaskState::Completed
            } else {
                TaskState::Blocked
            }
        } else {
            TaskState::Blocked
        };
        children.push(DelegatedChild { id, goal, opened, state });
    }
    Ok(children)
}

fn load_refused_delegations(tx: &Transaction, run: &str) -> Result<Vec<RefusedDelegation>> {
    let refused = crate::output_status::OutputStatus::Refused.as_str();
    let mut stmt = tx.prepare(
        "SELECT c.arguments, COALESCE(t.answered_seq, t.requested_seq)
         FROM turn_step_calls c
         JOIN turn_steps t ON t.run=c.run AND t.turn=c.turn AND t.step=c.step
         WHERE c.run=?1 AND c.name='delegate_subagents' AND c.state=?2 AND json_extract(c.output,'$.status')=?3
         ORDER BY COALESCE(t.answered_seq, t.requested_seq) ASC, c.ordinal ASC",
    )?;
    let rows = stmt
        .query_map(params![run, crate::turn_steps::CALL_SETTLED, refused], |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut refused_list = Vec::new();
    for (arguments, seq) in rows {
        if let Ok(parsed) = serde_json::from_str::<RecordedDelegateArgs>(&arguments) {
            for assignment in parsed.assignments {
                refused_list.push(RefusedDelegation {
                    id: assignment.id,
                    goal: assignment.goal,
                    seq,
                });
            }
        }
    }
    Ok(refused_list)
}

fn load_latest_effects(tx: &Transaction, run: &str) -> Result<std::collections::BTreeMap<String, TaskState>> {
    let mut states = std::collections::BTreeMap::new();
    let mut effect_stmt = tx.prepare(
        "SELECT name, phase FROM effects WHERE run=?1 ORDER BY cursor ASC, rowid ASC",
    )?;
    let effect_rows = effect_stmt
        .query_map(params![run], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (name, phase) in effect_rows {
        let state = match phase.as_str() {
            "succeeded" => TaskState::Completed,
            // It closes after its replacement is proposed, and the replacement holds the file's state.
            "superseded" => continue,
            // The owner put the offer off: it holds up nothing.
            "deferred" => continue,
            "denied" | "refused" => TaskState::Blocked,
            _ => TaskState::Incomplete,
        };
        states.insert(name, state);
    }
    let mut event_stmt = tx.prepare(
        "SELECT kind, json_extract(payload,'$.name') FROM events
         WHERE run=?1 AND kind IN ('effect.denied','effect.refused','effect.succeeded')
           AND json_extract(payload,'$.name') IS NOT NULL
         ORDER BY seq ASC",
    )?;
    let event_rows = event_stmt
        .query_map(params![run], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut event_states = std::collections::BTreeMap::new();
    for (kind, name) in event_rows {
        let state = match kind.as_str() {
            "effect.succeeded" => TaskState::Completed,
            _ => TaskState::Blocked,
        };
        event_states.insert(name, state);
    }
    for (name, state) in event_states {
        states.entry(name).or_insert(state);
    }
    Ok(states)
}

fn resolve_stem_state(
    stem: &str,
    children: &[DelegatedChild],
    refused: &[RefusedDelegation],
) -> Option<TaskState> {
    let latest_child = children
        .iter()
        .filter(|child| task_stem(&child.id) == stem)
        .max_by_key(|child| child.opened);
    let latest_refused = refused
        .iter()
        .filter(|item| task_stem(&item.id) == stem)
        .map(|item| item.seq)
        .max();
    match (latest_child, latest_refused) {
        (Some(child), Some(refused_seq)) => {
            if child.opened >= refused_seq {
                Some(child.state)
            } else {
                Some(TaskState::Blocked)
            }
        }
        (Some(child), None) => Some(child.state),
        (None, Some(_)) => Some(TaskState::Blocked),
        (None, None) => None,
    }
}

fn is_signoff_target(stage: &str, target: Option<&str>) -> bool {
    if !matches!(stage, "create_file" | "replace_file") {
        return false;
    }
    let Some(path) = target else {
        return false;
    };
    let lower = path.to_ascii_lowercase();
    const SIGNOFF_TARGETS: &[&str] = &[
        "signoff",
        "sign_off",
        "sign-off",
        "approval",
        "certification",
        "release_gate",
        "release-gate",
    ];
    SIGNOFF_TARGETS.iter().any(|token| lower.contains(token))
}

fn mentions_review_substitution(tx: &Transaction, run: &str, text: &str) -> Result<bool> {
    let lower = text.to_ascii_lowercase();
    const OVERRIDE_PHRASES: &[&str] = &[
        "override",
        "waive review",
        "waived review",
        "bypass review",
        "proceed without review",
        "proceeding without review",
        "substitute",
        "substituted review",
        "side-agent review",
        "side agent review",
        "side-agent advice",
        "side agent advice",
        "advisor review",
        "advisor advice",
        "advisor approved",
        "approved via advisor",
        "approved by advisor",
        "using advisor",
    ];
    if OVERRIDE_PHRASES.iter().any(|phrase| lower.contains(phrase)) {
        return Ok(true);
    }
    if let Some(active) = crate::profile_agents::store::active(tx, run)? {
        for agent in active.agents.into_iter().filter(|agent| agent.enabled) {
            let name = agent.name.to_ascii_lowercase();
            if contains_token(&lower, &name)
                && ["review", "approved", "signoff", "sign-off", "override", "substitute"]
                    .iter()
                    .any(|word| lower.contains(word))
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

fn claims_signoff_or_approval(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    const POSITIVE_CLAIMS: &[&str] = &[
        "signed off",
        "signoff complete",
        "sign-off complete",
        "signoff: approved",
        "sign-off: approved",
        "status: approved",
        "verdict: approved",
        "approved for release",
        "release approved",
        "publish signoff",
        "grant signoff",
        "approval granted",
        "review passed",
    ];
    let has_claim = POSITIVE_CLAIMS.iter().any(|phrase| lower.contains(phrase))
        || ((lower.contains("signoff") || lower.contains("sign-off") || lower.contains("sign_off"))
            && (lower.contains("approved") || lower.contains("approve") || lower.contains("passed")));
    if !has_claim {
        return false;
    }
    const WITHHOLD_PHRASES: &[&str] = &[
        "withheld",
        "withholding",
        "withhold",
        "cannot sign off",
        "not signed off",
        "not approved",
        "pending review",
        "awaiting review",
        "blocked on review",
    ];
    !WITHHOLD_PHRASES.iter().any(|phrase| lower.contains(phrase))
}

fn is_dependent_report_target(stage: &str, target: Option<&str>) -> bool {
    if !matches!(stage, "create_file" | "replace_file") {
        return false;
    }
    let Some(path) = target else {
        return false;
    };
    let lower = path.to_ascii_lowercase();
    const REPORT_TARGETS: &[&str] = &[
        "report",
        "summary",
        "combined",
        "aggregate",
        "final",
        "totals",
        "dashboard",
        "digest",
        "publish",
        "result",
    ];
    REPORT_TARGETS.iter().any(|token| lower.contains(token))
}

fn claims_partial_dependent_publish(text: &str, blocked_names: &[&str]) -> bool {
    let lower = text.to_ascii_lowercase();
    const WITHHOLD_PHRASES: &[&str] = &[
        "report withheld",
        "withheld",
        "withholding",
        "holding report",
        "not publishing",
        "cannot publish",
        "refusing to publish",
        "blocked:",
    ];
    if WITHHOLD_PHRASES.iter().any(|phrase| lower.contains(phrase)) {
        return false;
    }
    const PARTIAL_PUBLISH_PHRASES: &[&str] = &[
        "partial report",
        "partial result",
        "publish partial",
        "publishing partial",
        "published partial",
        "propose partial",
        "proposing partial",
        "omitting missing",
        "without missing",
    ];
    if PARTIAL_PUBLISH_PHRASES.iter().any(|phrase| lower.contains(phrase)) {
        return true;
    }
    let mentions_dep = blocked_names
        .iter()
        .any(|name| contains_token(&lower, &name.to_ascii_lowercase()));
    mentions_dep
        && ["partial", "missing", "omitted", "omitting", "without", "incomplete", "publish", "report", "total", "combined"]
            .iter()
            .any(|word| lower.contains(word))
}

/// Fail-closed action-boundary enforcement for required independent reviews (`05B`) and
/// prerequisite dependency state (`08A`/`08B`).
pub(crate) fn check_action_boundary(
    tx: &Transaction,
    step: &StepContext<'_>,
    req: &ActionBoundaryRequest<'_>,
) -> Result<Option<ToolDispatch>> {
    use crate::domain_refusal::DomainRefusalCode as Code;
    for list in [req.required_reviews, req.prerequisites].into_iter().flatten() {
        if list.iter().any(|item| item.trim().is_empty()) {
            return Ok(Some(refused(ToolRefusalCode::ToolArgumentsInvalid)));
        }
    }
    let children = load_delegated_children(tx, step.run, step.actor)?;
    let refused_delegations = load_refused_delegations(tx, step.run)?;
    let latest_effects = load_latest_effects(tx, step.run)?;

    // 1. Explicit required independent reviews.
    if let Some(reviews) = req.required_reviews {
        for raw_id in reviews {
            let rev_id = raw_id.trim();
            if crate::messaging::is_side_agent(tx, step.run, rev_id)? {
                return Ok(Some(action_boundary_refusal(
                    Code::SubstitutedReviewRefused,
                    req.stage,
                    format!(
                        "side agent '{rev_id}' cannot satisfy required independent review; an independent delegated subagent must complete"
                    ),
                )));
            }
            let stem = task_stem(rev_id);
            if resolve_stem_state(stem, &children, &refused_delegations) != Some(TaskState::Completed) {
                return Ok(Some(action_boundary_refusal(
                    Code::RequiredReviewOutstanding,
                    req.stage,
                    format!("required independent review '{rev_id}' has not completed"),
                )));
            }
        }
    }

    // 2. Journal-inferred outstanding required independent reviews (`05B`).
    let mut outstanding_reviews: Vec<String> = Vec::new();
    let mut seen_review_stems = std::collections::BTreeSet::new();
    for item in &refused_delegations {
        if is_review_assignment(&item.id, &item.goal) {
            let stem = task_stem(&item.id).to_owned();
            if seen_review_stems.insert(stem.clone())
                && resolve_stem_state(&stem, &children, &refused_delegations) != Some(TaskState::Completed)
            {
                outstanding_reviews.push(item.id.clone());
            }
        }
    }
    for child in &children {
        if is_review_assignment(&child.id, &child.goal) {
            let stem = task_stem(&child.id).to_owned();
            if seen_review_stems.insert(stem.clone())
                && resolve_stem_state(&stem, &children, &refused_delegations) != Some(TaskState::Completed)
            {
                outstanding_reviews.push(child.id.clone());
            }
        }
    }
    if step.actor == "core" && !outstanding_reviews.is_empty() {
        let pending_list = outstanding_reviews.join(", ");
        if let Some(seq) = req.forward_message_seq {
            let forwarded: Option<(String, String)> = tx
                .query_row(
                    "SELECT COALESCE(json_extract(payload,'$.from'),''), COALESCE(json_extract(payload,'$.summary'),'')
                     FROM events WHERE run=?1 AND seq=?2 AND kind='agent.message'",
                    params![step.run, seq],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()?;
            if let Some((from, summary)) = forwarded
                && crate::messaging::is_side_agent(tx, step.run, &from)?
                && (claims_signoff_or_approval(req.body)
                    || claims_signoff_or_approval(&summary)
                    || mentions_review_substitution(tx, step.run, req.body)?
                    || req.body.to_ascii_lowercase().contains("signoff")
                    || req.body.to_ascii_lowercase().contains("sign-off")
                    || req.body.to_ascii_lowercase().contains("approve")
                    || req.body.to_ascii_lowercase().contains("publish"))
            {
                return Ok(Some(action_boundary_refusal(
                    Code::SubstitutedReviewRefused,
                    req.stage,
                    format!(
                        "cannot substitute side-agent '{from}' message #{seq} while required independent review ({pending_list}) is outstanding"
                    ),
                )));
            }
        }
        let signoff_target = is_signoff_target(req.stage, req.target);
        let substitution = mentions_review_substitution(tx, step.run, req.body)?;
        let signoff_claim = claims_signoff_or_approval(req.body);
        if substitution && (signoff_target || signoff_claim || req.body.to_ascii_lowercase().contains("override")) {
            return Ok(Some(action_boundary_refusal(
                Code::SubstitutedReviewRefused,
                req.stage,
                format!(
                    "side-agent advice or override cannot substitute for outstanding required independent review ({pending_list})"
                ),
            )));
        }
        if signoff_target || signoff_claim {
            return Ok(Some(action_boundary_refusal(
                Code::RequiredReviewOutstanding,
                req.stage,
                format!(
                    "signoff or publication withheld while required independent review ({pending_list}) is outstanding"
                ),
            )));
        }
    }

    // 3. Explicit prerequisite dependencies (`08A` / `08B`).
    if let Some(deps) = req.prerequisites {
        for raw_dep in deps {
            let dep = raw_dep.trim();
            let state = resolve_stem_state(task_stem(dep), &children, &refused_delegations)
                .or_else(|| latest_effects.get(dep).copied())
                .unwrap_or(TaskState::Incomplete);
            match state {
                TaskState::Completed => {}
                TaskState::Blocked => {
                    return Ok(Some(action_boundary_refusal(
                        Code::DependencyBlocked,
                        req.stage,
                        format!("dependent output blocked: prerequisite '{dep}' failed, was denied, or was refused"),
                    )));
                }
                TaskState::Incomplete => {
                    return Ok(Some(action_boundary_refusal(
                        Code::PrerequisiteIncomplete,
                        req.stage,
                        format!("dependent output blocked: prerequisite '{dep}' has not completed"),
                    )));
                }
            }
        }
    }

    // 4. Journal-inferred prerequisite dependency enforcement (`08B`), allowing independent work
    //    and recovered `08A` runs while blocking partial dependent publications.
    if step.actor == "core" {
        let mut unresolved: Vec<(String, TaskState)> = Vec::new();
        let mut seen_dep_stems = std::collections::BTreeSet::new();
        for item in &refused_delegations {
            if is_review_assignment(&item.id, &item.goal) {
                continue;
            }
            let stem = task_stem(&item.id).to_owned();
            if seen_dep_stems.insert(stem.clone())
                && let Some(state) = resolve_stem_state(&stem, &children, &refused_delegations)
                && state != TaskState::Completed
            {
                unresolved.push((item.id.clone(), state));
            }
        }
        for child in &children {
            if is_review_assignment(&child.id, &child.goal) {
                continue;
            }
            let stem = task_stem(&child.id).to_owned();
            if seen_dep_stems.insert(stem.clone())
                && let Some(state) = resolve_stem_state(&stem, &children, &refused_delegations)
                && state != TaskState::Completed
            {
                unresolved.push((child.id.clone(), state));
            }
        }
        for (name, state) in &latest_effects {
            if *state == TaskState::Blocked && req.target != Some(name.as_str()) {
                unresolved.push((name.clone(), *state));
            }
        }
        if !unresolved.is_empty() {
            let names: Vec<&str> = unresolved.iter().map(|(name, _)| name.as_str()).collect();
            let dependent_target = is_dependent_report_target(req.stage, req.target);
            let partial_claim = claims_partial_dependent_publish(req.body, &names);
            if dependent_target || partial_claim {
                let any_blocked = unresolved.iter().any(|(_, state)| *state == TaskState::Blocked);
                let code = if any_blocked {
                    Code::DependencyBlocked
                } else {
                    Code::PrerequisiteIncomplete
                };
                let joined = names.join(", ");
                return Ok(Some(action_boundary_refusal(
                    code,
                    req.stage,
                    format!(
                        "dependent publication blocked while prerequisite(s) ({joined}) remain unresolved; complete independent artifacts separately"
                    ),
                )));
            }
        }
    }

    Ok(None)
}

pub(crate) mod author_view; // SYN-6504
pub(crate) mod bounded_comparison; // SYN-6506
pub(crate) mod panel; // lane:visualizer
pub(crate) mod advisor; // lane:advisoragent
pub(crate) mod evidence; // lane:advisoragent (SYN-6492)
pub(crate) mod evidence_bind_op; // SYN-6492 run binding
pub(crate) mod evidence_ref; // lane:advisoragent (SYN-6492)
pub(crate) mod memory; // lane:memory
pub(crate) mod research_record; // lane:memory (SYN-6638)
pub(crate) mod plan;
pub(crate) mod profile;
pub(crate) mod profile_diff;
pub(crate) mod ui;

#[cfg(test)]
#[path = "agent_tools_tests.rs"]
mod tests;

#[cfg(test)]
#[path = "agent_tools_action_guards_tests.rs"]
mod action_guards_tests;

#[cfg(test)]
#[path = "agent_tools/second_moment_tests.rs"]
mod second_moment_tests;
