//! The one Temper tool registry: Shoal function-tool definitions and their dispatch.
//!
//! Contract: `docs/engine-v2/TEMPER_TOOL_LOOP.md` section 3. Edition gating happens once, when
//! the registry is built. Workspace reads run directly against the bound workspace; writes become
//! effect proposals whose id is derived from `(identity, step, call_id)`, so a replayed step
//! proposes the same effect and never lands a write twice.
// The step loop in `turn_actor.rs` (lane L1b) is the first caller.
#![cfg_attr(not(test), allow(dead_code))]

use crate::domain_refusal::DomainRefusalCode;
use crate::effect_delivery::{DeliveryReceipt, ProposalOrigin};
use crate::fault::{CheckValue, Refusal, RefusalCode};
use crate::files::{Action, ByteRange, READ_BYTES_MAX, RANGE_LIMIT_MIN};
use crate::journal::ProposalInput;
use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};
use sha2::{Digest, Sha256};

mod read_file_range;
use read_file_range::RangeOutput;

/// Which tool families a registry advertises.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ToolSurface {
    /// Public edition: workspace tools only.
    Workspace,
    /// Beta edition: workspace tools plus agent tools.
    WorkspaceAndAgent,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ToolKind {
    Workspace,
    Agent,
    /// MCP bridge tools (`mcp_bridge`): every edition, offered only to granted role classes.
    Mcp,
}

/// One registered tool.
struct ToolSpec {
    name: &'static str,
    description: &'static str,
    kind: ToolKind,
    /// JSON Schema text; `definitions` embeds it verbatim.
    parameters: &'static str,
}

/// A typed tool refusal; the model sees its code as the call's output.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolRefusalCode {
    /// Arguments are not valid JSON for the tool's schema (unknown fields included).
    ToolArgumentsInvalid,
    /// The caller's role class has no `[temper.tools.<class>]` grant for this agent tool.
    ToolNotGranted,
    /// `resolve_handoff` named a number that has no open recommendation (`handoff_disposition::open`).
    HandoffNotOpen,
    /// `queue_to` was to forward a number that is no message delivered to the caller.
    MessageNotDelivered,
    /// A `notify_user` text is empty, multi-line, or over the message bound.
    NoticeTextInvalid,
    /// An `hc://` evidence citation (in a notice, or `hillclimb_evidence`'s `ref`) does not parse
    /// (`agent_tools/evidence_ref.rs` `EvidenceRefError`).
    EvidenceRefInvalid,
    /// The cited or requested Hillclimb run is not the run this Synth Code run is bound to
    /// (Hillclimb MCP `run_out_of_scope`), or no run is bound.
    RunOutOfScope,
    /// §0.1: the caller's agent entry does not grant this `agent_*` change (self only unless
    /// `revise_others`; callers without an entry change nothing).
    AgentChangeNotGranted,
    /// An approved agent profile change failed validation when staged. // lane:approve
    AgentProfileRefused,
    /// An approved probe monitor could not be stored (taken id, cap, gone, not owner). // lane:probes
    MonitorProbeRefused,
    /// An approved memory adoption's body is not a memory intent (`memory_effect::deliver`).
    MemoryAdoptRefused,
    /// An approved capacity expansion card could not be applied (`capacity::deliver`).
    CapacityExpandRefused,
    /// `memory_read` names a source whose pack is not enabled in this run.
    MemoryPackDisabled,
    /// A `research_record_*` tool call was refused by store containment, runtime bounds, or schema/log validation (SYN-6638).
    ResearchRecordRefused,
    /// A `temper_automation` tool call was refused, or an approved change could not be applied (SUB-635..640).
    TemperAutomationRefused,
    /// A `security_change` was refused, or an allowed one could not be made (SUB-1523).
    SecurityChangeRefused,
    /// An `outside_write` was refused before a card was made (SUB-1527).
    OutsideWriteRefused,
    /// This session runs in a box, and the tool works on the Mac (SUB-1536).
    ToolNotInBox,
    /// A tool of the box did not do what was asked; nothing ran on the Mac in its place.
    BoxRefused,
    /// `enable_pack` named a pack outside the bundled backend packs.
    PackUnknown,
    /// `enable_pack` named a pack not shipped in this edition or release scope.
    PackUnavailable,
    /// The owner denied this `enable_pack` offer and has not written since (`pack_offer`).
    PackOfferDeclined,
    /// The owner answered Later to this `enable_pack` offer, and nothing asks for it again (`pack_offer`).
    PackOfferDeferred,
    /// A pack-backed action was called before its pack was enabled and materialized.
    PackNotEnabled,
    /// `read_guide` named no shipped guide; the refusal's cause lists the valid names.
    GuideUnknown,
    /// `read_guide` named an operator guide (owner commands core is not offered); the cause
    /// names the guide's audience and lists the agent guides core can read.
    GuideOperatorOnly,
    /// The tool is advertised but this runtime cannot execute it yet.
    ToolUnavailable,
    /// `set_workflow_status` asked for `wake_on_settled`, which no Temper path schedules yet.
    MonitorWakeUnavailable,
    ResearchLaunchAlreadyExists,
    /// The tool is not advertised by this registry.
    UnknownTool,
    UiUnavailable,
    UiControlDisabled,
    UiRevisionConflict,
    UiTurnLimit,
    UiPanelLimit,
    UiPillLimit,
    UiPanelClosed,
    UiTargetUnknown,
    UiUndoEmpty,
    UiGroupInvalid,
    UiConfirmationPending,
    /// The target exists but its bytes are not UTF-8 text.
    TargetNotUtf8,
    /// Delivery refused the approved operation without a recorded domain code.
    EffectDeliveryRefused,
    PluginUnavailable,
    PluginBindingChanged,
    PluginArgumentsOutOfScope,
    /// The research adapter refused the approved effect; the output's `refusal` says why. // lane:refusecause
    ResearchEffectRefused,
    /// `read_file` named a `.env` / `.env.*` file: credentials cross by name only (`credential_list`). // lane:scriptlaunch
    CredentialFileRefused,
    /// `script_result` named a stream no `script_launch` of this run registered. // lane:scriptlaunch
    ScriptResultUnknownStream,
    /// `command_result` named a job no `command_run` of this run started. // SYN-6713
    CommandResultUnknownJob,
    /// A workspace or effect refusal from the file or effect authority.
    #[serde(untagged)]
    Domain(DomainRefusalCode),
    /// A typed MCP host refusal (MCP_PLAN.md §8). // lane:mcpbridge
    #[serde(untagged)]
    Mcp(crate::mcp_bridge::host::McpRefusalCode),
}

/// The registry's answer to one `function_call`.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ToolDispatch {
    /// The call settled now; `output_json` is the `function_call_output` payload.
    Completed { output_json: String },
    /// The call proposed an effect that waits for owner approval.
    AwaitingApproval { effect_id: String, digest: String },
    /// The call's host request is journaled with `digest`; the step loop runs the MCP host
    /// outside the transaction and settles the call (`mcp_bridge::run_host_step`).
    AwaitingHost { digest: String },
    /// The call was refused; nothing was proposed or performed.
    Refused { code: ToolRefusalCode },
    /// The call was refused with a structured explanation; nothing was proposed or performed.
    RefusedWith {
        code: ToolRefusalCode,
        refusal: crate::effect_refusal::EffectRefusal,
    },
}

impl ToolDispatch {
    /// The `function_call_output` payload for a dispatch that settled immediately.
    pub(crate) fn settled_output(&self) -> Option<String> {
        match self {
            Self::Completed { output_json } => Some(output_json.clone()),
            Self::Refused { code } => Some(ToolOutput::Refused { code: *code, refusal: None }.encode()), // lane:refusecause
            Self::RefusedWith { code, refusal } => Some(
                ToolOutput::Refused {
                    code: *code,
                    refusal: Some(refusal.clone()),
                }
                .encode(),
            ),
            Self::AwaitingApproval { .. } | Self::AwaitingHost { .. } => None,
        }
    }
}

/// The `function_call_output` payload shape the model sees.
#[derive(Debug, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum ToolOutput {
    Complete {
        #[serde(skip_serializing_if = "Option::is_none")]
        output: Option<Box<RawValue>>,
    },
    Denied,
    /// The owner answered Later (`pack_offer`).
    Deferred,
    /// The effect's outcome is in doubt; delivery recovery owns the answer.
    Unknown,
    Refused {
        code: ToolRefusalCode,
        #[serde(skip_serializing_if = "Option::is_none")] refusal: Option<crate::effect_refusal::EffectRefusal>, // lane:refusecause
    },
}

impl ToolOutput {
    pub(crate) fn encode(&self) -> String {
        serde_json::to_string(self).unwrap_or_else(|_| r#"{"status":"unknown"}"#.to_owned())
    }
}

/// Map a settled effect delivery to its `function_call_output`; `None` while still approved.
pub(crate) fn effect_output(receipt: &DeliveryReceipt) -> Result<Option<String>> {
    let output = match receipt {
        DeliveryReceipt::Approved { .. } => return Ok(None),
        DeliveryReceipt::Complete { output, .. } => ToolOutput::Complete {
            output: output.as_ref().map(to_raw_value).transpose()?,
        },
        DeliveryReceipt::Denied { .. } => ToolOutput::Denied,
        DeliveryReceipt::Deferred { .. } => ToolOutput::Deferred,
        DeliveryReceipt::Unknown { .. } => ToolOutput::Unknown,
    };
    Ok(Some(output.encode()))
}

/// Keep the authority's typed code while the original error is still available.
pub(crate) fn effect_refusal_code(error: &anyhow::Error) -> ToolRefusalCode {
    domain_code(error).unwrap_or(ToolRefusalCode::EffectDeliveryRefused)
}

/// The step a call belongs to.
pub(crate) struct StepContext<'a> {
    pub(crate) run: &'a str,
    /// `<journal>/<run>/<turn>` (`StepKey::identity`), the step loop's request identity.
    pub(crate) identity: &'a str,
    pub(crate) step: u32,
    pub(crate) turn: &'a str,
    pub(crate) actor: &'a str,
    /// The journal sequence of the `step.answered` fact that carried the call.
    pub(crate) cause: i64,
}

/// One `function_call` item from a step receipt.
pub(crate) struct ToolCall<'a> {
    pub(crate) call_id: &'a str,
    pub(crate) name: &'a str,
    pub(crate) arguments: &'a str,
}

/// `sha256(identity \x1f step \x1f call_id)`: a replayed step proposes the same effect.
pub(crate) fn effect_id(identity: &str, step: u32, call_id: &str) -> String {
    let mut hash = Sha256::new();
    hash.update(identity.as_bytes());
    hash.update([0x1f]);
    hash.update(step.to_string().as_bytes());
    hash.update([0x1f]);
    hash.update(call_id.as_bytes());
    format!("{:x}", hash.finalize())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PathArgs {
    path: String,
}

/// Strict tool schemas send null for unused selectors. Older callers may omit them.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadArgs {
    path: String,
    #[serde(default)]
    offset: Option<u64>,
    #[serde(default)]
    limit: Option<u64>,
    #[serde(default)]
    json_index: Option<u64>,
}

enum ReadMode {
    Whole,
    Range(ByteRange),
    JsonIndex(u64),
}

impl ReadArgs {
    fn mode(&self) -> Result<ReadMode, ToolRefusalCode> {
        let ranged = self.offset.is_some() || self.limit.is_some();
        if let Some(index) = self.json_index {
            if ranged {
                return Err(ToolRefusalCode::ToolArgumentsInvalid);
            }
            return Ok(ReadMode::JsonIndex(index));
        }
        if !ranged {
            return Ok(ReadMode::Whole);
        }
        let limit = self.limit.map_or(READ_BYTES_MAX, |limit| {
            usize::try_from(limit).unwrap_or(usize::MAX).clamp(RANGE_LIMIT_MIN, READ_BYTES_MAX)
        });
        Ok(ReadMode::Range(ByteRange { offset: self.offset.unwrap_or(0), limit }))
    }
}

/// Only the `path` of a path tool's arguments, for gates that inspect it before dispatch.
#[derive(Deserialize)]
struct PathField {
    path: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CreateArgs {
    path: String,
    content: String,
    #[serde(default)]
    required_reviews: Option<Vec<String>>,
    #[serde(default)]
    prerequisites: Option<Vec<String>>,
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum ReplaceArgs {
    Content {
        path: String,
        content: String,
        before: String,
        /// The model means to discard most of the file; skips the fragment guard.
        #[serde(default)]
        rewrite: Option<bool>,
        #[serde(default)]
        required_reviews: Option<Vec<String>>,
        #[serde(default)]
        prerequisites: Option<Vec<String>>,
    },
    Restore { path: String, restore_sha256: String, before: String },
}

/// Files shorter than this many non-blank lines are never treated as replaced by a fragment.
const REPLACE_FRAGMENT_MIN_LINES: usize = 20;
/// A replacement keeping fewer than one in this many of the file's non-blank lines is a fragment.
const REPLACE_FRAGMENT_KEEP_DIVISOR: usize = 4;

/// A `replace_file` whose content keeps almost none of the current file: a model that sent
/// only its changed lines would wipe the file on approval (dspy-live-1209b `compile.py`, 4 of
/// 62 lines kept, presented as "a one-line change"). Refused with the counts, before any card.
/// Only judged against the revision the model read: a stale or invalid `before` is left to
/// `propose`, whose revision refusal tells the model to read the file again.
fn replace_fragment(db: &Connection, run: &str, path: &str, content: &str, before: &str) -> Option<crate::effect_refusal::EffectRefusal> {
    let current = crate::extra_folder::read(db, run, path).ok().filter(|current| current.sha256 == before)?;
    let old: Vec<&str> = current.content.lines().map(str::trim_end).filter(|line| !line.is_empty()).collect();
    if old.len() < REPLACE_FRAGMENT_MIN_LINES {
        return None;
    }
    let new: std::collections::HashSet<&str> = content.lines().map(str::trim_end).collect();
    let kept = old.iter().filter(|line| new.contains(*line)).count();
    (kept * REPLACE_FRAGMENT_KEEP_DIVISOR < old.len()).then(|| crate::effect_refusal::EffectRefusal {
        code: "replace_file_fragment".to_owned(),
        stage: "tool_dispatch".to_owned(),
        cause: format!(
            "content becomes the whole of {path}, and it keeps {kept} of the file's {} non-blank lines. \
             Send the complete new file with every line you keep; set rewrite to true only to discard the rest on purpose.",
            old.len()
        ),
    })
}

/// One Responses function-tool definition.
#[derive(Debug, Serialize)]
pub(crate) struct FunctionTool {
    #[serde(rename = "type")]
    pub(crate) kind: &'static str,
    pub(crate) name: &'static str,
    pub(crate) description: &'static str,
    pub(crate) parameters: &'static RawValue,
    pub(crate) strict: bool,
}

/// Edition-gated tool definitions and dispatch.
#[derive(Clone)]
pub(crate) struct ToolRegistry {
    tools: Vec<&'static ToolSpec>,
    terminals: Option<crate::surface::agent_ui::Terminals>,
    mcp_host: crate::mcp_bridge::HostSource,
}

impl ToolRegistry {
    /// The registry the compiled edition offers.
    pub(crate) fn for_edition() -> Self {
        // lane:pubedition: public too when the release bundles the subagents pack; per-run gate in agent_tools::granted.
        if crate::edition::offered_to_some_run(crate::edition::EditionFeature::Subagents) {
            Self::new(ToolSurface::WorkspaceAndAgent)
        } else {
            Self::new(ToolSurface::Workspace)
        }
    }

    /// Agent tools are advertised only once they dispatch; the rest stay unadvertised
    /// rather than offered and always refused.
    pub(crate) fn new(surface: ToolSurface) -> Self {
        let tools = TOOLS
            .iter()
            .filter(|tool| match tool.kind {
                ToolKind::Workspace => true,
                // lane:mcpbridge: the edition gate; per-run grants filter further in step_definitions.
                ToolKind::Mcp => crate::edition::offered_to_some_run(crate::edition::EditionFeature::Mcp),
                ToolKind::Agent => {
                    surface == ToolSurface::WorkspaceAndAgent
                        && crate::agent_tools::AgentTool::from_name(tool.name).is_some_and(|t| t.dispatches())
                }
            })
            .collect();
        Self { tools, terminals: None, mcp_host: crate::mcp_bridge::HostSource::Provider }
    }

    /// The same registry with an explicit MCP host (tests run a fake host script).
    #[cfg(test)]
    pub(crate) fn with_mcp_host(self, host: crate::mcp_bridge::host::McpHost) -> Self {
        Self { mcp_host: crate::mcp_bridge::HostSource::Explicit(host), ..self }
    }

    pub(crate) fn mcp_host(&self) -> &crate::mcp_bridge::HostSource {
        &self.mcp_host
    }

    pub(crate) fn with_terminals(terminals: crate::surface::agent_ui::Terminals) -> Self {
        Self { terminals: Some(terminals), ..Self::for_edition() }
    }

    pub(crate) fn step_definitions(
        &self,
        tx: &Transaction,
        key: &crate::turn_steps::StepKey<'_>,
        actor: &str,
    ) -> Result<Vec<FunctionTool>> {
        if let Some(tools) = crate::agent_box::tools::definitions(tx, key.run, actor)? {
            return Ok(tools);
        }
        let granted = crate::agent_tools::effective(tx, key.run, actor)?;
        let mut tools: Vec<FunctionTool> = self
            .definitions()?
            .into_iter()
            .filter(|tool| self.kind(tool.name) == Some(ToolKind::Workspace) || granted.iter().any(|g| g == tool.name))
            .collect();
        tools.extend(self.lane_definitions(&granted)?);
        // An agent that is offered this call files a disposition for any number it can see.
        let resolve = crate::handoff_disposition::RESOLVE.name;
        if tools.iter().any(|tool| tool.name == resolve)
            && crate::handoff_disposition::open(tx, key.run, &crate::step_inbox::delivered(tx, key)?)?.is_empty()
        {
            tools.retain(|tool| tool.name != resolve);
        }
        if crate::research_actions::is_core(tx, key)? {
            if let Some(queue) = tools.iter_mut().find(|tool| tool.name == "queue_to")
                && crate::profile_agents::store::active(tx, key.run)?.is_some_and(|set|
                    set.agents.iter().any(|entry| entry.enabled && entry.name == "visualizer"))
            {
                queue.description = "Queue a message to a permitted role; sending to an enabled side agent queues the message and wakes it. Visualizer is enabled: for a persistent monitored panel, send role visualizer the exact registered source ID, declared view ID and freshness requirement. Confirm the panel_update receipt before reporting it ready. For an incoming Advisor panel request, use forward_message_seq with its agent.message sequence to preserve every citation, and attach the current question in request.";
            }
            if cfg!(feature = "public-edition") {
                tools.extend(crate::core_plugin::definitions()?);
            }
            tools.extend(crate::research_actions::definitions()?);
            tools.extend(crate::campaign_read::definition(tx, key.run)?); // lane:hcread
            tools.push(crate::automations::tool::definition()?);
            tools.push(crate::security_change::definition()?);
            tools.push(crate::outside_write::definition()?);
            crate::tool_groups::offer(tx, key, &mut tools)?;
        } else if crate::command_run::actor_allowed(tx, key.run, actor)? {
            tools.extend(crate::command_run::subagent_definitions()?);
        }
        if let Some(terminals) = &self.terminals
            && let Some(full) = terminals.tools_for(tx, key)?
        {
            if full && actor == "core"
                && crate::surface::agent_ui::portal_enabled(tx, key.run, key.turn)?
            {
                tools.push(FunctionTool {
                    kind: "function", name: "portal", strict: true,
                    description: include_str!("surface/portal_tool.txt"),
                    parameters: serde_json::from_str(r#"{"type":"object","properties":{"request_json":{"type":"string"}},"required":["request_json"],"additionalProperties":false}"#)?,
                });
            }
            let (description, schema) = if full {
                ("Observe before changing attached terminal presentation. The panel action displays a source view without monitors. For a persistent monitored view, request the exact source and view from Visualizer via queue_to and confirm its panel_update receipt. Also supports notice, checklist, pill, layout, expand, follow, focus and group.",
                 include_str!("surface/agent_ui.schema.json"))
            } else {
                ("Observe the agent UI revision, post an agent notice, or update your task checklist. Observe before changing state.",
                 include_str!("surface/agent_ui_legacy.schema.json"))
            };
            let swift = crate::surface::agent_ui::swift_enabled(tx, key.run, key.turn)?;
            if swift && !full && actor != "core" {
                return Ok(tools);
            }
            let (description, parameters) = if swift && actor == "core" {
                static SCHEMA: std::sync::OnceLock<Box<RawValue>> = std::sync::OnceLock::new();
                static MAC_SCHEMA: std::sync::OnceLock<Box<RawValue>> = std::sync::OnceLock::new();
                let cache = if full { &SCHEMA } else { &MAC_SCHEMA };
                if cache.get().is_none() {
                    let mut ui: serde_json::Value = serde_json::from_str(schema)?;
                    let variants = ui["properties"]["request"]["anyOf"].as_array_mut()
                        .ok_or_else(|| anyhow::anyhow!("agent_ui_request_schema"))?;
                    variants.push(serde_json::from_str(include_str!("surface/inline_view.schema.json"))?);
                    if !full {
                        variants.retain(|v| matches!(v["properties"]["action"]["enum"][0].as_str(), Some("observe" | "inline_view")));
                    }
                    variants.push(serde_json::from_str(include_str!("surface/swift_panel.schema.json"))?);
                    let _ = cache.set(to_raw_value(&ui)?);
                }
                if let Some(queue) = tools.iter_mut().find(|tool| tool.name == "queue_to"
                    && tool.description.contains("Visualizer is enabled"))
                {
                    queue.description = "Queue a message to a permitted role and wake it. For a persistent monitored view, send role visualizer the exact registered source ID, declared view ID and freshness requirement. Confirm its panel_update receipt. Preserve Advisor citations via forward_message_seq. For general Mac panels use ui.swift_panel directly.";
                }
                let description = if !full {
                    "Observe first. Use action swift_panel directly to create Mac charts, metrics or tables. Update by sending the full panel again with the same id and latest revision. Null removes it. A table may add up to 4 named columns. The receipt says when it is saved and names the terminal command that opens it. Action inline_view puts a small live chart, table or progress view of a data_sources stream into the conversation at this step; it updates itself and stays with its last values. Observe lists the streams and their fields."
                } else {
                    "Observe before mutating the owner UI. Use action swift_panel directly for general Mac panels, charts, metrics and tables. Create with a stable id and replace data with the same id. No source, Glyph or visualizer required. Null panel removes it. A table may add up to 4 named columns. The receipt says when it is saved and names the terminal command that opens it. The panel action displays a registered source view without monitors. For a persistent monitored view, request the exact source and view from Visualizer via queue_to and confirm its panel_update receipt. Also supports notice, checklist, pill, layout, expand, follow, focus and group. Action inline_view puts a small live chart, table or progress view of a data_sources stream into the conversation at this step; it updates itself and stays with its last values. Observe lists the streams and their fields."
                };
                (description, cache.get().ok_or_else(|| anyhow::anyhow!("agent_ui_schema"))?.as_ref())
            } else {
                (description, serde_json::from_str(schema)?)
            };
            tools.push(FunctionTool {
                kind: "function", name: "ui", strict: true,
                description,
                parameters,
            });
        }
        Ok(tools)
    }

    /// The side step's effective tools (`agent_tools::side_tools`) that this registry advertises
    /// (agent, MCP and lane tools, and the read-only workspace tools when the class grant and the
    /// entry both name them);
    /// a side step uses tools only when this is non-empty, and then only these.
    pub(crate) fn side_definitions(&self, tx: &Transaction, run: &str, actor: &str) -> Result<Vec<FunctionTool>> {
        if let Some(tools) = crate::agent_box::tools::definitions(tx, run, actor)? {
            return Ok(tools);
        }
        let granted = crate::agent_tools::side_tools(tx, run, actor)?;
        Ok(self
            .definitions()?
            .into_iter()
            .filter(|tool| {
                let offered = matches!(self.kind(tool.name), Some(ToolKind::Agent | ToolKind::Mcp)) || is_side_read_tool(tool.name);
                offered && granted.iter().any(|g| g == tool.name)
            })
            .chain(self.lane_definitions(&granted)?)
            .collect())
    }

    /// Whether this registry surface admits lane tool `name`: monitor tools are available on
    /// every surface whenever granted (including public runs with `subagents` off); other lane
    /// tools require `ToolKind::Agent` on the registry surface.
    /// No surface admits a swarm tool while swarms are off, whatever a policy file grants.
    fn offers_lane_tool(&self, name: &str) -> bool {
        if crate::swarms::is_swarm_tool(name) {
            return crate::swarms::offered();
        }
        crate::monitors::tools::is_monitor_tool(name)
            || self.tools.iter().any(|tool| tool.kind == ToolKind::Agent)
    }

    /// Granted tools other lanes registered in `agent_tools::LANE_TOOLS`.
    fn lane_definitions(&self, granted: &[String]) -> Result<Vec<FunctionTool>> {
        crate::agent_tools::LANE_TOOLS
            .iter()
            .filter(|tool| self.offers_lane_tool(tool.name) && granted.iter().any(|g| g == tool.name))
            .map(|tool| {
                Ok(FunctionTool {
                    kind: "function",
                    name: tool.name,
                    description: tool.description,
                    parameters: serde_json::from_str(tool.parameters)
                        .with_context(|| format!("tool_schema_invalid tool={}", tool.name))?,
                    strict: true,
                })
            })
            .collect()
    }

    fn kind(&self, name: &str) -> Option<ToolKind> {
        self.tools.iter().find(|tool| tool.name == name).map(|tool| tool.kind)
    }

    /// The Responses `tools[]` array.
    pub(crate) fn definitions(&self) -> Result<Vec<FunctionTool>> {
        self.tools
            .iter()
            .map(|tool| {
                Ok(FunctionTool {
                    kind: "function",
                    name: tool.name,
                    description: tool.description,
                    parameters: serde_json::from_str(tool.parameters)
                        .with_context(|| format!("tool_schema_invalid tool={}", tool.name))?,
                    strict: true,
                })
            })
            .collect()
    }

    /// Dispatch one call. `Err` is an engine fault; every model-caused failure is `Refused`.
    pub(crate) fn dispatch(
        &self,
        transaction: &Transaction,
        step: &StepContext<'_>,
        call: &ToolCall<'_>,
    ) -> Result<ToolDispatch> {
        // First, so that no tool below ever runs in such a session.
        if let Some(dispatch) = crate::agent_box::tools::dispatch(transaction, step, call)? {
            return Ok(dispatch);
        }
        if let Some(refusal) = crate::session_label::before(transaction, step, call)? {
            return Ok(refused_with(ToolRefusalCode::Domain(DomainRefusalCode::OffLimits), refusal));
        }
        if call.name == crate::guides::TOOL {
            if step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return crate::guides::read(transaction, step, call.arguments);
        }
        if call.name == crate::tool_groups::TOOL {
            if step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return crate::tool_groups::dispatch(call.arguments);
        }
        if call.name == crate::script_launch::CREDENTIAL_LIST { // lane:scriptlaunch
            if step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::script_launch::credential_list(transaction, call.arguments));
        }
        if call.name == crate::command_run::TOOL { // SYN-6712: hidden until delivery runs the job
            if !crate::command_run::ADVERTISED {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::command_run::propose(transaction, step, call));
        }
        if call.name == crate::command_result::TOOL { // SYN-6713: the read side of command_run
            if !crate::command_run::ADVERTISED || !crate::command_run::actor_allowed(transaction, step.run, step.actor)? {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::command_result::read(transaction, step.run, step.cause, call.arguments));
        }
        if call.name == crate::grade_record::TOOL { // SYN-6714: Core records each measurement it ran
            if !crate::command_run::ADVERTISED || step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::grade_record::record(transaction, step, call.arguments));
        }
        if call.name == crate::script_result::TOOL { // lane:scriptlaunch
            if step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::script_result::read(transaction, step.run, call.arguments));
        }
        if let Some(action) = crate::research_actions::for_tool(call.name) {
            if step.actor != "core" {
                return Ok(refused(ToolRefusalCode::UnknownTool));
            }
            return recover_refusal(crate::research_actions::propose(transaction, step, call, action));
        }
        if call.name == crate::campaign_read::NAME { return recover_refusal(crate::campaign_read::dispatch(transaction, step, call)); } // lane:hcread
        if matches!(call.name, crate::core_plugin::DISCOVER | crate::core_plugin::READ) {
            return recover_refusal(crate::mcp_bridge::dispatch_plugin(transaction, step, call));
        }
        if crate::mcp_bridge::is_bridge_tool(call.name) {
            return recover_refusal(crate::mcp_bridge::dispatch(transaction, step, call)); // lane:mcpbridge
        }
        if call.name == crate::security_change::TOOL {
            return recover_refusal(crate::security_change::dispatch(transaction, step, call));
        }
        if call.name == crate::outside_write::TOOL {
            return recover_refusal(crate::outside_write::dispatch(transaction, step, call));
        }
        if call.name == crate::automations::tool::TOOL_NAME {
            return recover_refusal(crate::automations::tool::dispatch(transaction, step, call));
        }
        if call.name == "portal" {
            if let Some(terminals) = &self.terminals {
                return crate::surface::agent_ui::portal_dispatch(terminals, transaction, step, call);
            }
            return Ok(refused(ToolRefusalCode::UiUnavailable));
        }
        if call.name == "ui" {
            if let Some(terminals) = &self.terminals {
                return crate::surface::agent_ui::dispatch(terminals, transaction, step, call);
            }
            return Ok(refused(ToolRefusalCode::UiUnavailable));
        }
        let lane = crate::agent_tools::LANE_TOOLS.iter().any(|tool| tool.name == call.name);
        if lane && self.offers_lane_tool(call.name) {
            if let Some(code) = crate::agent_tools::check_grant(transaction, step, call.name)? {
                return Ok(refused(code));
            }
            if let Some(result) = crate::agent_tools::dispatch(transaction, step, call) {
                return recover_refusal(result);
            }
        }
        let Some(tool) = self.tools.iter().find(|tool| tool.name == call.name) else {
            return Ok(refused(ToolRefusalCode::UnknownTool));
        };
        if tool.kind == ToolKind::Agent {
            // One grant check for every agent tool: `[temper.tools.<class>]` and the agent's own list.
            if let Some(code) = crate::agent_tools::check_grant(transaction, step, call.name)? {
                return Ok(refused(code));
            }
            if let Some(result) = crate::agent_tools::dispatch(transaction, step, call) {
                return recover_refusal(result);
            }
        }
        let outcome = match (tool.kind, tool.name) {
            (_, "delegate_subagents") => parse(call.arguments)
                .map(|args| crate::delegation::delegate(transaction, step, call, args)),
            (_, "set_workflow_status") => parse(call.arguments).map(|args| crate::agent_tools::ui::set_workflow_status(transaction, step, call, args)), // lane:uitools
            (_, "hide_monitor") => parse(call.arguments).map(|args| crate::agent_tools::ui::hide_monitor(transaction, step, call, args)), // lane:uitools
            (_, "open_side_agent_panel") => parse(call.arguments).map(|args| crate::agent_tools::ui::open_side_agent_panel(transaction, step, call, args)), // lane:uitools
            (ToolKind::Agent, _) => return Ok(refused(ToolRefusalCode::ToolUnavailable)),
            (_, "read_file") => parse(call.arguments).map(|args: ReadArgs| {
                crate::plugin_revocation::check_read(transaction, step.run, &args.path)?;
                match read_file(&args)? {
                    refused @ ToolDispatch::RefusedWith { code: ToolRefusalCode::CredentialFileRefused, .. } => {
                        crate::credential_read::ask_or_refuse(transaction, step, call, &args.path, refused)
                    }
                    read => Ok(read),
                }
            }),
            (_, "count_bytes") => parse(call.arguments).map(|args: PathArgs| {
                crate::plugin_revocation::check_read(transaction, step.run, &args.path)?;
                count_bytes(&args.path)
            }),
            (_, "create_file") => parse(call.arguments).map(|args: CreateArgs| {
                create_file(transaction, step, call, args)
            }),
            (_, "replace_file") => parse(call.arguments).map(|args| replace_file(transaction, step, call, args)),
            (_, name) => anyhow::bail!("tool_registry_missing_dispatch tool={name}"),
        };
        match outcome {
            Ok(result) => recover_refusal(result),
            Err(code) => Ok(refused(code)),
        }
    }
}

/// The workspace tools a side step may run: read-only ones. The shipped policy gives them to
/// Advisor alone; the person's own policy may give them to the class, for an agent whose entry
/// lists them. Paths are workspace-relative and sensitive files stay closed. Writes stay core's.
const SIDE_READ_TOOLS: [&str; 2] = ["read_file", "count_bytes"];

pub(crate) fn is_side_read_tool(name: &str) -> bool {
    SIDE_READ_TOOLS.contains(&name)
}

/// Whether a path tool's arguments name an absolute path, or are not a path object at all
/// (an unparseable call is treated as absolute, so it is refused, never dispatched).
pub(crate) fn names_absolute_path(arguments: &str) -> bool {
    serde_json::from_str::<PathField>(arguments).map_or(true, |args| args.path.starts_with('/'))
}

/// Every tool name the registry can dispatch or advertise, any edition: the profile's tool
/// catalog, so agent entries naming anything else are refused.
pub(crate) fn catalog_names() -> impl Iterator<Item = &'static str> {
    TOOLS
        .iter()
        .map(|tool| tool.name)
        .chain(crate::agent_tools::LANE_TOOLS.iter().map(|tool| tool.name))
        .chain(crate::side_angel::EVIDENCE_TOOLS)
        .chain([crate::side_angel::QUESTION_TOOL, crate::automations::tool::TOOL_NAME])
}

#[cfg(test)]
#[path = "tool_registry_catalog_tests.rs"]
mod catalog_tests;

#[cfg(test)]
#[path = "strict_tool_tests.rs"]
mod strict_tool_tests;

pub(crate) fn refused(code: ToolRefusalCode) -> ToolDispatch {
    ToolDispatch::Refused { code }
}

pub(crate) fn refused_with(
    code: ToolRefusalCode,
    refusal: crate::effect_refusal::EffectRefusal,
) -> ToolDispatch {
    ToolDispatch::RefusedWith { code, refusal }
}

fn parse<T: DeserializeOwned>(arguments: &str) -> Result<T, ToolRefusalCode> {
    serde_json::from_str(arguments).map_err(|_| ToolRefusalCode::ToolArgumentsInvalid)
}

/// The typed code of an effect authority or MCP host refusal, if `error` carries one.
pub(crate) fn effect_domain_code(error: &anyhow::Error) -> Option<ToolRefusalCode> {
    domain_code(error)
}

fn domain_code(error: &anyhow::Error) -> Option<ToolRefusalCode> {
    if let Some(refusal) = error.downcast_ref::<crate::mcp_bridge::host::HostRefusal>() {
        return Some(ToolRefusalCode::Mcp(refusal.code)); // lane:mcpbridge
    }
    if error.downcast_ref::<std::string::FromUtf8Error>().is_some() {
        return Some(ToolRefusalCode::TargetNotUtf8);
    }
    match error.downcast_ref::<Refusal>()?.code {
        RefusalCode::Domain(code) => Some(ToolRefusalCode::Domain(code)),
        _ => None,
    }
}

/// Typed domain refusals become model-visible refusals; anything else stays an engine fault.
fn recover_refusal(result: Result<ToolDispatch>) -> Result<ToolDispatch> {
    result.or_else(|error| domain_code(&error).map(refused).ok_or(error))
}

#[derive(Serialize)]
struct ReadOutput<'a> {
    path: &'a str,
    sha256: String,
    content: String,
}

#[derive(Serialize)]
struct JsonIndexOutput<'a> {
    path: &'a str,
    sha256: String,
    file_bytes: u64,
    json_index: u64,
    content: &'a str,
}

fn json_index_output(path: &str, index: u64, read: crate::files::JsonRead) -> Result<ToolDispatch> {
    complete(&JsonIndexOutput {
        path,
        sha256: read.sha256,
        file_bytes: read.file_bytes,
        json_index: index,
        content: read.content.get(),
    })
}

/// The file's size when ERROR is a read cap refusing a file as too large.
fn too_large(error: &anyhow::Error) -> Option<u64> {
    let refusal = error.downcast_ref::<Refusal>()?;
    match (&refusal.code, refusal.failed_check, &refusal.actual) {
        (
            RefusalCode::Domain(DomainRefusalCode::BoundedRegularFileRequired),
            "file_bytes_lte",
            CheckValue::Count(bytes),
        ) => Some(*bytes),
        _ => None,
    }
}

/// A too-large read, refused with its size and how to read part of it (SYN-6688).
fn too_large_refusal(bytes: u64) -> ToolDispatch {
    let range_max = engine_core::limits::READ_RANGE_FILE_BYTES_MAX;
    let cause = if bytes > range_max as u64 {
        format!("file is {bytes} bytes, over the {range_max}-byte limit for any read_file call")
    } else {
        format!(
            "file is {bytes} bytes; one read_file call returns at most {READ_BYTES_MAX} bytes. \
             Use offset and limit in bytes for a slice, or set limit to null with a byte offset to fill a page. \
             Continue only while next_offset is non-null. \
             For a JSON array, pass json_index with offset and limit null to read one item"
        )
    };
    let code = DomainRefusalCode::BoundedRegularFileRequired;
    refused_with(
        ToolRefusalCode::Domain(code),
        crate::effect_refusal::EffectRefusal {
            code: code.label().to_owned(),
            stage: "admission".to_owned(),
            cause: crate::effect_refusal::bounded_cause(&cause),
        },
    )
}

/// Refuse a too-large read with its size; pass every other error through.
fn or_too_large(result: Result<ToolDispatch>) -> Result<ToolDispatch> {
    result.or_else(|error| too_large(&error).map(too_large_refusal).ok_or(error))
}

#[derive(Serialize)]
struct CountOutput<'a> {
    path: &'a str,
    bytes: usize,
    sha256: String,
}

pub(crate) fn complete(output: &impl Serialize) -> Result<ToolDispatch> {
    Ok(ToolDispatch::Completed {
        output_json: ToolOutput::Complete {
            output: Some(to_raw_value(output)?),
        }
        .encode(),
    })
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ExternalReadTool {
    ReadFile,
    CountBytes,
}

/// The body of a `read_external` card: one credential file (`credential_read`), or any outside file
/// in a journal from before SYN-6688.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ExternalReadBody {
    pub(crate) tool: ExternalReadTool,
    pub(crate) requested_path: String,
    pub(crate) path: String,
    pub(crate) bytes: usize,
    pub(crate) sha256: String,
    pub(crate) summary: Box<RawValue>,
}

/// The credential refusal for the path Core named or for the file it resolves to, so a
/// symlink to a credential file is refused like the file itself.
/// The folder the person put off limits speaks first: its answer cannot be a card for one file.
fn closed_refusal(requested: &str, resolved: Option<&str>) -> Option<ToolDispatch> {
    off_limits(resolved.unwrap_or(requested)).or_else(|| this_mac_only(resolved.unwrap_or(requested))).or_else(|| {
        crate::credential_files::refusal(requested)
            .or_else(|| resolved.and_then(crate::credential_files::refusal))
            .map(|refusal| refused_with(ToolRefusalCode::CredentialFileRefused, refusal))
    })
}

/// The refusal for reading PATH when it is a `SECURITY.md` with lines that stay on this Mac. A part of
/// such a line would leave unseen; the rest of the file is in every turn already.
fn this_mac_only(path: &str) -> Option<ToolDispatch> {
    let workspace = std::env::current_dir().ok();
    crate::turn_context::security_md::keeps_lines(workspace.as_deref(), std::path::Path::new(path)).then(|| {
        refused_with(
            ToolRefusalCode::Domain(DomainRefusalCode::SecurityPreferencesProtected),
            crate::effect_refusal::EffectRefusal {
                code: "security_preferences_protected".to_owned(),
                stage: "read".to_owned(),
                cause: "This file has lines that stay on this Mac. What agents may know of it is in your instructions".to_owned(),
            },
        )
    })
}

/// The refusal for PATH, to read or to write, when the person put its folder off limits.
fn off_limits(path: &str) -> Option<ToolDispatch> {
    crate::off_limits::refused(std::path::Path::new(path))
        .map(|refusal| refused_with(ToolRefusalCode::Domain(DomainRefusalCode::OffLimits), refusal))
}

/// Read a whole file, byte range, or JSON array entry. An outside path is read directly, with no
/// approval card: the owner's 2026-12-10 ruling follows Codex's default, where reading needs no
/// approval and writes do. A credential file is refused here; `credential_read` may ask the owner.
fn read_file(args: &ReadArgs) -> Result<ToolDispatch> {
    let path = args.path.as_str();
    if let Some(refused) = closed_refusal(path, None) {
        return Ok(refused);
    }
    let mode = match args.mode() {
        Ok(mode) => mode,
        Err(code) => return Ok(refused(code)),
    };
    if !path.starts_with('/') {
        crate::files::refuse_notebook(std::path::Path::new(path))?;
        return read_workspace(path, path, mode);
    }
    match crate::files::resolve_external(path)? {
        crate::files::ExternalReadTarget::InsideWorkspace(rel) => match closed_refusal(path, Some(&rel)) {
            Some(refused) => Ok(refused),
            None => read_workspace(path, &rel, mode),
        },
        crate::files::ExternalReadTarget::OutsideWorkspace(canonical) => {
            if let Some(refused) = closed_refusal(path, Some(&canonical)) {
                return Ok(refused);
            }
            or_too_large(match mode {
                ReadMode::Range(range) => crate::files::read_external_range(&canonical, range)
                    .and_then(|read| complete(&RangeOutput::new(path, read, range.limit))),
                ReadMode::JsonIndex(index) => crate::files::read_external_json_index(&canonical, index)
                    .and_then(|read| json_index_output(path, index, read)),
                ReadMode::Whole => crate::files::read_external(&canonical).and_then(|file| {
                    complete(&ReadOutput {
                        path,
                        sha256: file.sha256,
                        content: file.content,
                    })
                }),
            })
        }
    }
}

/// Read workspace file NAME, reporting it under the path Core asked for.
fn read_workspace(shown: &str, name: &str, mode: ReadMode) -> Result<ToolDispatch> {
    or_too_large(match mode {
        ReadMode::Range(range) => crate::files::read_range(name, range)
            .and_then(|read| complete(&RangeOutput::new(shown, read, range.limit))),
        ReadMode::JsonIndex(index) => crate::files::read_json_index(name, index)
            .and_then(|read| json_index_output(shown, index, read)),
        ReadMode::Whole => crate::files::read(name).and_then(|file| {
            complete(&ReadOutput {
                path: shown,
                sha256: file.sha256,
                content: file.content,
            })
        }),
    })
}

/// Count a file's bytes; like `read_file`, a path outside the workspace needs no approval.
fn count_bytes(path: &str) -> Result<ToolDispatch> {
    if let Some(refused) = closed_refusal(path, None) {
        return Ok(refused);
    }
    let (sha256, bytes) = if path.starts_with('/') {
        match crate::files::resolve_external(path)? {
            crate::files::ExternalReadTarget::InsideWorkspace(rel) => {
                if let Some(refused) = closed_refusal(path, Some(&rel)) {
                    return Ok(refused);
                }
                let file = crate::files::read(&rel)?;
                (file.sha256, file.content.len())
            }
            crate::files::ExternalReadTarget::OutsideWorkspace(canonical) => {
                if let Some(refused) = closed_refusal(path, Some(&canonical)) {
                    return Ok(refused);
                }
                let file = crate::files::read_external(&canonical)?;
                (file.sha256, file.content.len())
            }
        }
    } else {
        crate::files::refuse_notebook(std::path::Path::new(path))?;
        let file = crate::files::read(path)?;
        (file.sha256, file.content.len())
    };
    complete(&CountOutput { path, bytes, sha256 })
}

/// Deliver an approved `Action::ReadExternal` effect by
/// re-reading the exact canonical file and verifying its SHA-256 still matches the proposal.
pub(crate) fn deliver_external_read(body: &str) -> Result<Box<RawValue>> {
    let body: ExternalReadBody = serde_json::from_str(body).context("external_read_body_invalid")?;
    let file = crate::files::read_external_pinned(&body.path, &body.sha256)?;
    let encoded = match body.tool {
        ExternalReadTool::ReadFile => to_raw_value(&ReadOutput {
            path: &body.requested_path,
            sha256: file.sha256,
            content: file.content,
        })?,
        ExternalReadTool::CountBytes => to_raw_value(&CountOutput {
            path: &body.requested_path,
            bytes: file.content.len(),
            sha256: file.sha256,
        })?,
    };
    Ok(encoded)
}

/// A write outside the project that no folder of the person covers.
fn outside_refused(refusal: crate::effect_refusal::EffectRefusal) -> ToolDispatch {
    let code = match refusal.code.as_str() {
        "hidden_target_refused" => ToolRefusalCode::Domain(DomainRefusalCode::HiddenTargetRefused),
        "credential_file_refused" => ToolRefusalCode::CredentialFileRefused,
        _ => ToolRefusalCode::Domain(DomainRefusalCode::InvalidTarget),
    };
    refused_with(code, refusal)
}

fn create_file(
    transaction: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    mut args: CreateArgs,
) -> Result<ToolDispatch> {
    args.path = match crate::extra_folder::target(transaction, step.run, step.actor, &args.path)? {
        Ok(path) => path,
        Err(refusal) => return Ok(outside_refused(refusal)),
    };
    if let Some(refused) = off_limits(&args.path) {
        return Ok(refused);
    }
    if let Some(rejection) = crate::agent_tools::check_action_boundary(
        transaction,
        step,
        &crate::agent_tools::ActionBoundaryRequest {
            stage: "create_file",
            target: Some(&args.path),
            body: &args.content,
            forward_message_seq: None,
            required_reviews: args.required_reviews.as_deref(),
            prerequisites: args.prerequisites.as_deref(),
        },
    )? {
        return Ok(rejection);
    }
    if let Some(refusal) = crate::hidden_text::in_file(&args.path, &args.content, "") {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    propose(transaction, step, call, Action::Create, args.path, args.content, None)
}

fn replace_file(
    transaction: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    mut args: ReplaceArgs,
) -> Result<ToolDispatch> {
    let (ReplaceArgs::Content { path, .. } | ReplaceArgs::Restore { path, .. }) = &mut args;
    match crate::extra_folder::target(transaction, step.run, step.actor, path)? {
        Ok(real) => *path = real,
        Err(refusal) => return Ok(outside_refused(refusal)),
    }
    if let Some(refused) = off_limits(path) {
        return Ok(refused);
    }
    let (path, content, before) = match args {
        ReplaceArgs::Content {
            path,
            content,
            before,
            rewrite,
            required_reviews,
            prerequisites,
        } => {
            if let Some(rejection) = crate::agent_tools::check_action_boundary(
                transaction,
                step,
                &crate::agent_tools::ActionBoundaryRequest {
                    stage: "replace_file",
                    target: Some(&path),
                    body: &content,
                    forward_message_seq: None,
                    required_reviews: required_reviews.as_deref(),
                    prerequisites: prerequisites.as_deref(),
                },
            )? {
                return Ok(rejection);
            }
            // A file that cannot be read refuses at the proposal, which reads it again.
            if let Ok(current) = crate::extra_folder::read(transaction, step.run, &path)
                && let Some(refusal) = crate::hidden_text::in_file(&path, &content, &current.content)
            {
                return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
            }
            if rewrite != Some(true) && let Some(refusal) = replace_fragment(transaction, step.run, &path, &content, &before) {
                return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
            }
            (path, content, before)
        }
        ReplaceArgs::Restore { path, restore_sha256, before } => {
            if !crate::research_actions::hex_digest(&restore_sha256, 64) {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            // SYN-6694: a stored pre-image or applied content; refused if changed outside the run.
            let history = crate::file_restore::load(transaction, step.run, &path)?;
            match crate::file_restore::plan(&history, &before, &restore_sha256) {
                Ok(content) => (path, content, before),
                Err(refusal) => {
                    let code = ToolRefusalCode::Domain(refusal.code());
                    return Ok(refused_with(code, refusal.effect_refusal(&path)));
                }
            }
        }
    };
    propose(transaction, step, call, Action::Replace, path, content, Some(before))
}

fn propose(
    transaction: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    action: Action,
    name: String,
    content: String,
    before: Option<String>,
) -> Result<ToolDispatch> {
    let effect = effect_id(step.identity, step.step, call.call_id);
    let receipt = crate::effect_delivery::propose(
        transaction,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn {
                id: step.turn,
                actor: step.actor,
            },
            action,
            before,
            effect,
            name,
            content,
        },
    )
    .context("tool_registry_propose")?;
    Ok(ToolDispatch::AwaitingApproval {
        effect_id: receipt.effect,
        digest: receipt.digest,
    })
}

const PATH_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"}},"required":["path"],"additionalProperties":false}"#;
const READ_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"},"offset":{"type":["integer","null"],"description":"For the whole file, set offset, limit and json_index to null. A byte offset of 0 starts a range. Use next_offset to continue."},"limit":{"type":["integer","null"],"description":"Maximum bytes for a targeted slice. With a byte offset, null fills a page up to the read cap."},"json_index":{"type":["integer","null"],"minimum":0,"description":"Zero-based index of an item in a top-level JSON array. Set offset and limit to null."}},"required":["path","offset","limit","json_index"],"additionalProperties":false}"#;
const CREATE_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path","content"],"additionalProperties":false}"#;
const REPLACE_SCHEMA: &str = r#"{"type":"object","oneOf":[{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string","description":"The complete new file. Every line not in content is deleted."},"before":{"type":"string"},"rewrite":{"type":["boolean","null"],"description":"true only when you mean to discard most of the existing file; otherwise null."}},"required":["path","content","before","rewrite"],"additionalProperties":false},{"type":"object","properties":{"path":{"type":"string"},"restore_sha256":{"type":"string"},"before":{"type":"string"}},"required":["path","restore_sha256","before"],"additionalProperties":false}]}"#;
const DELEGATE_SCHEMA: &str = r#"{"type":"object","properties":{"assignments":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","properties":{"id":{"type":"string"},"goal":{"type":"string"},"description":{"type":["string","null"],"description":"Short UI label (7 words max, e.g. 'Inspect compile error in module'), or null."}},"required":["id","goal","description"],"additionalProperties":false}}},"required":["assignments"],"additionalProperties":false}"#;
const STATUS_SCHEMA: &str = r#"{"type":"object","properties":{"status":{"type":["object","null"],"properties":{"text":{"type":"string"},"state":{"enum":["running","waiting","done","blocked"]},"watch":{"type":"array","items":{"type":"string"}},"wake_on_settled":{"type":"boolean"}},"required":["text","state","watch","wake_on_settled"],"additionalProperties":false}},"required":["status"],"additionalProperties":false}"#;
const EMPTY_SCHEMA: &str = r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#;
const VIEW_SCHEMA: &str = r#"{"type":"object","oneOf":[{"type":"object","properties":{"action":{"const":"observe"},"args":{"type":"object","properties":{"turn":{"type":"string"}},"required":[],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"group_activity"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"turn":{"type":"string"},"tool_id":{"type":"string"},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","turn","tool_id","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"group_tools"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"turn":{"type":"string"},"tool_ids":{"type":"array","items":{"type":"string"},"minItems":2,"maxItems":32,"uniqueItems":true},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","turn","tool_ids","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"ungroup_activity"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false}]}"#;

#[cfg(test)] #[path = "tool_registry_view_limits.rs"] mod view_limits; // lane:tui8
// Agent tools advertise only when `AgentTool::dispatches` (agent_tools.rs); lane tools
// register through `agent_tools::LANE_TOOLS`.
static TOOLS: [ToolSpec; 16] = [ // lane:mcprun (+1)
    ToolSpec {
        name: "read_file",
        description: "Read a UTF-8 file by workspace-relative or absolute path. If you need the whole file and it fits one read, set offset, limit and json_index to null. To scan, start with offset=0 and limit=null to fill a page. For a targeted slice, set offset and limit in bytes. Continue only while next_offset is non-null. Use next_limit when supplied to read the rest in one call. For one item in a top-level JSON array, set a zero-based json_index with offset and limit null. The sha256 revision covers the whole file.",
        kind: ToolKind::Workspace,
        parameters: READ_SCHEMA,
    },
    ToolSpec {
        name: "count_bytes",
        description: "Count the bytes of a UTF-8 file by workspace-relative or absolute path (at most 24 KiB).",
        kind: ToolKind::Workspace,
        parameters: PATH_SCHEMA,
    },
    ToolSpec {
        name: "create_file",
        description: "Propose creating a new workspace file. The owner approves or denies it.",
        kind: ToolKind::Workspace,
        parameters: CREATE_SCHEMA,
    },
    ToolSpec {
        name: "replace_file",
        description: "Propose replacing a workspace file. Pass content, or restore_sha256 to undo: the sha256 of the file before any of this run's applied edits of the same path, or of content one of them wrote. content becomes the whole file: send every line you keep, not only the changed ones. before is the current sha256: from read_file, or from the result of your own last edit. The owner approves either mode.",
        kind: ToolKind::Workspace,
        parameters: REPLACE_SCHEMA,
    },
    ToolSpec {
        name: "delegate_subagents",
        description: "Queue independent assignments with the relevant inputs and requested result. Continue independent work or end your turn to await results in your inbox. If capacity is full and parallel independent work justifies more concurrent slots, call expand_subagent_capacity to ask the owner.",
        kind: ToolKind::Agent,
        parameters: DELEGATE_SCHEMA,
    },
    ToolSpec {
        name: "set_workflow_status",
        description: "Pin or update the monitor above the input. Set watch to the assignment IDs.",
        kind: ToolKind::Agent,
        parameters: STATUS_SCHEMA,
    },
    ToolSpec {
        name: "hide_monitor",
        description: "Hide the pinned monitor above the input and stop watching its assignments.",
        kind: ToolKind::Agent,
        parameters: EMPTY_SCHEMA,
    },
    ToolSpec {
        name: "open_side_agent_panel",
        description: "Open the read-only side-agent activity panel.",
        kind: ToolKind::Agent,
        parameters: EMPTY_SCHEMA,
    },
    ToolSpec {
        name: "ui_manage",
        description: "Observe the revision and exact eligible tool IDs for a Core turn. Group linked delegated activity or explicit completed routine tools. Use the observed revision as expected_revision.",
        kind: ToolKind::Agent,
        parameters: VIEW_SCHEMA,
    },
    ToolSpec {
        name: "queue_to",
        description: "Queue a short message to a permitted recipient by role ID. The recipient reads it on its next turn.",
        kind: ToolKind::Agent,
        parameters: crate::agent_tools::QUEUE_TO_SCHEMA,
    },
    ToolSpec {
        name: "notify_user",
        description: "Post a single-line notice for the owner. Use only when a human is needed.",
        kind: ToolKind::Agent,
        parameters: crate::agent_tools::NOTIFY_USER_SCHEMA,
    },
    ToolSpec {
        name: "read_journal",
        description: "Read run facts after seq since, optionally filtered by dotted journal event kinds (e.g. effect.refused, turn.finished, tool.finished, source.fact, monitor.fired, mcp.event). Do NOT pass digest section names (turns, failures, tool_calls); omit kinds or pass [] to read all events since `since`. Bounded and read-only; page with since.",
        kind: ToolKind::Agent,
        parameters: crate::agent_tools::READ_JOURNAL_SCHEMA,
    },
    ToolSpec { // lane:mcpbridge
        name: crate::mcp_bridge::SEARCH,
        description: "Search the tools of the MCP servers enabled in this workspace. server null searches every enabled server. Returns tool names, one-line descriptions, read/write class and each server's instructions.",
        kind: ToolKind::Mcp,
        parameters: crate::mcp_bridge::SEARCH_SCHEMA,
    },
    ToolSpec { // lane:mcpbridge
        name: crate::mcp_bridge::DESCRIBE,
        description: "Describe one MCP tool: its full input schema, annotations and read/write class.",
        kind: ToolKind::Mcp,
        parameters: crate::mcp_bridge::DESCRIBE_SCHEMA,
    },
    ToolSpec { // lane:mcpbridge
        name: crate::mcp_bridge::CALL,
        description: "Call one MCP tool. arguments_json is the tool's arguments as one JSON object string. Reads run now; writes are proposed to the owner and run only after approval.",
        kind: ToolKind::Mcp,
        parameters: crate::mcp_bridge::CALL_SCHEMA,
    },
    ToolSpec { // lane:mcprun
        name: crate::mcp_bridge::RUN,
        description: "Run a short read-only Python script against one MCP server. In the script, the server's read tools are functions named server.tool(**arguments), e.g. linear.list_issues(team=\"SYN\", limit=50); a failed call raises McpToolError. Each function returns the tool's result parsed from its JSON text (usually a dict such as {\"issues\": [...], \"hasNextPage\": true}), else the text itself. Do the whole task in one script: handle the result's shape in code instead of probing it with an extra run. The script has no network, files or credentials. Only its printed stdout returns to you, so print a summary, not raw results. Writes are refused: use mcp_call for them.",
        kind: ToolKind::Mcp,
        parameters: crate::mcp_bridge::RUN_SCHEMA,
    },
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::append_test_fact;
    use std::path::PathBuf;

    #[expect(
        clippy::disallowed_types,
        reason = "tests read tool replies and fixtures at the JSON wire boundary"
    )]
    type WireJson = serde_json::Value;

    #[derive(Serialize)]
    struct Empty {}

    const RUN: &str = "tool-run";
    const IDENTITY: &str = "tool-run/turn-1";

    struct Journal {
        dir: PathBuf,
        db: Connection,
        cause: i64,
    }

    impl Drop for Journal {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn journal(label: &str) -> Result<Journal> {
        let dir = std::env::temp_dir().join(format!(
            "tool-registry-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        tx.commit()?;
        Ok(Journal { dir, db, cause })
    }

    fn step(cause: i64) -> StepContext<'static> {
        StepContext {
            run: RUN,
            identity: IDENTITY,
            step: 0,
            turn: "turn-1",
            actor: "core",
            cause,
        }
    }

    fn call<'a>(name: &'a str, arguments: &'a str) -> ToolCall<'a> {
        ToolCall {
            call_id: "c1",
            name,
            arguments,
        }
    }

    fn dispatch(registry: &ToolRegistry, name: &str, arguments: &str) -> Result<ToolDispatch> {
        let mut journal = journal(name)?;
        let tx = journal.db.transaction()?;
        let result = registry.dispatch(&tx, &step(journal.cause), &call(name, arguments))?;
        tx.commit()?;
        Ok(result)
    }

    /// The same call from a step that the journal holds with RECEIPT.
    fn dispatch_from(receipt: Option<&str>, registry: &ToolRegistry, name: &str, arguments: &str) -> Result<ToolDispatch> {
        let mut journal = journal(name)?;
        let tx = journal.db.transaction()?;
        let context = step(journal.cause);
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,receipt)
             VALUES(?1,?2,?3,'digest','key',?4,1,?5)",
            rusqlite::params![context.run, context.turn, context.step, crate::turn_steps::StepState::Answered.as_str(), receipt],
        )?;
        let result = registry.dispatch(&tx, &context, &call(name, arguments))?;
        tx.commit()?;
        Ok(result)
    }

    fn names(registry: &ToolRegistry) -> Result<Vec<&'static str>> {
        Ok(registry.definitions()?.iter().map(|tool| tool.name).collect())
    }

    #[test]
    fn a_policy_file_cannot_grant_a_swarm_tool_while_swarms_are_off() -> Result<()> {
        let swarm = [crate::swarms::LAUNCH_TOOL, crate::swarms::STATUS_TOOL, crate::swarms::CANCEL_TOOL];
        let mut journal = journal("swarm-grant")?;
        std::fs::write(
            journal.dir.join("synth-code.toml"),
            format!("[temper.permissions.core]\nqueue = []\n\n[temper.tools.core]\nallow = {swarm:?}\n"),
        )?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let granted = crate::agent_tools::granted(&tx, RUN, "core")?;
        let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        let offered = registry.lane_definitions(&granted)?;
        for name in swarm {
            assert!(granted.iter().any(|tool| tool == name), "the file grants {name}");
            assert!(!offered.iter().any(|tool| tool.name == name), "{name} is offered");
            let answer = registry.dispatch(&tx, &context, &call(name, r#"{"swarm_id":null,"limit":null}"#))?;
            assert_eq!(answer, refused(ToolRefusalCode::UnknownTool), "{name}");
        }
        Ok(())
    }

    /// SYN-6628: core's `read_guide` returns an agent guide's whole body and records a `read`
    /// row on its turn; an operator guide refuses `guide_operator_only` naming its audience and
    /// records nothing; an unknown name refuses with the agent guide names; other actors never
    /// see the tool.
    #[test]
    fn read_guide_returns_the_full_guide_and_records_the_read() -> Result<()> {
        let registry = ToolRegistry::for_edition();
        let mut journal = journal("read-guide")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let views = crate::guides::find("glyph-views").context("glyph-views guide")?;
        assert_eq!(views.audience(), Some(crate::guides::Audience::Agent));
        let ToolDispatch::Completed { output_json } = registry.dispatch(&tx, &context, &call("read_guide", r#"{"name":"glyph-views"}"#))? else {
            anyhow::bail!("read_guide must complete");
        };
        let output: serde_json::Value = serde_json::from_str(&output_json)?;
        let content = output.pointer("/output/content").and_then(|value| value.as_str()).context("content")?;
        assert_eq!(content, views.body, "the whole body, uncut");
        let rows = |tx: &Transaction| -> Result<Vec<(String, String, String)>> {
            Ok(tx
                .prepare("SELECT kind,path,state FROM turn_context_docs WHERE run=?1 AND turn=?2")?
                .query_map(rusqlite::params![RUN, context.turn], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
                .collect::<rusqlite::Result<_>>()?)
        };
        let read = [("guide".to_owned(), views.path.to_owned(), "read".to_owned())];
        assert_eq!(rows(&tx)?, read);
        let jobs = crate::guides::find("jobs").context("jobs guide")?;
        assert_eq!(jobs.audience(), Some(crate::guides::Audience::Operator));
        let ToolDispatch::RefusedWith { code, refusal } = registry.dispatch(&tx, &context, &call("read_guide", r#"{"name":"jobs"}"#))? else {
            anyhow::bail!("an operator guide must refuse with a cause");
        };
        assert_eq!((code, refusal.code.as_str()), (ToolRefusalCode::GuideOperatorOnly, "guide_operator_only"));
        assert!(refusal.cause.contains("guide jobs has audience operator"), "{}", refusal.cause);
        assert!(refusal.cause.contains("glyph-views"), "the cause lists readable guides: {}", refusal.cause);
        assert_eq!(rows(&tx)?, read, "a refused operator guide records no read");
        let ToolDispatch::RefusedWith { code, refusal } = registry.dispatch(&tx, &context, &call("read_guide", r#"{"name":"nope"}"#))? else {
            anyhow::bail!("an unknown guide must refuse with a cause");
        };
        assert_eq!((code, refusal.code.as_str()), (ToolRefusalCode::GuideUnknown, "guide_unknown"));
        assert!(refusal.cause.contains("glyph-views") && !refusal.cause.contains("jobs"), "{}", refusal.cause);
        assert_eq!(
            registry.dispatch(&tx, &context, &call("read_guide", r#"{"guide":"glyph-views"}"#))?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        let side = StepContext { actor: "advisor", ..step(journal.cause) };
        assert_eq!(
            registry.dispatch(&tx, &side, &call("read_guide", r#"{"name":"glyph-views"}"#))?,
            refused(ToolRefusalCode::UnknownTool)
        );
        Ok(())
    }

    /// SYN-6628: every tool an agent guide tells core to call is one core is offered, on every
    /// registry surface the guide ships on: guides every edition ships are checked against the
    /// public workspace-only surface and the compiled edition's, beta-only guides against the
    /// compiled edition's. The run leaves `subagents` off (the public default), the narrowest
    /// grant. `ui` (attached terminal) and `hillclimb_results` (hillclimb ready) are core tools
    /// offered conditionally; pack `[tool]` verbs (`*_manage`) are never core tools.
    #[test]
    fn agent_guide_tools_are_core_tools_in_every_edition_they_ship_in() -> Result<()> {
        let mut journal = journal("guide-tools")?;
        let tx = journal.db.transaction()?;
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", rusqlite::params![RUN, "turn-1", journal.cause])?;
        let profile = r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#;
        tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", rusqlite::params![RUN, profile])?;
        let key = crate::turn_steps::StepKey { run: RUN, turn: "turn-1", step: 0 };
        let core = |registry: ToolRegistry| -> Result<Vec<&'static str>> {
            Ok(registry
                .step_definitions(&tx, &key, "core")?
                .into_iter()
                .map(|tool| tool.name)
                .chain(crate::tool_groups::ToolGroup::ALL.into_iter().flat_map(crate::tool_groups::ToolGroup::tools).copied())
                .chain(["ui", crate::campaign_read::NAME])
                .collect())
        };
        let edition = core(ToolRegistry::for_edition())?;
        let public = core(ToolRegistry::new(ToolSurface::Workspace))?;
        assert!(public.contains(&"read_guide") && public.contains(&"glyph_mount"), "{public:?}");
        assert!(!public.iter().chain(&edition).any(|name| name.ends_with("_manage")), "pack verbs never reach core");
        for guide in crate::guides::agent_guides() {
            for tool in guide.tools() {
                assert!(edition.contains(&tool), "{}: {tool} is not a core tool in this edition: {edition:?}", guide.name);
                if guide.ships_in_every_edition() {
                    assert!(public.contains(&tool), "{}: {tool} is not a public core tool: {public:?}", guide.name);
                }
            }
        }
        Ok(())
    }

    #[test]
    fn ui_mac_host_only_grants_panels_and_live_views() -> Result<()> {
        use crate::surface::agent_ui::{Policy, Terminals};
        use crate::turn_steps::StepKey;

        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let mut journal = journal("mac-host")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let key = StepKey { run: RUN, turn: context.turn, step: 0 };
        let host = terminals.attach(RUN, Policy::MacPanels)?;
        let defs = registry.step_definitions(&tx, &key, context.actor)?;
        let ui = defs
            .iter()
            .find(|t| t.name == "ui")
            .ok_or_else(|| anyhow::anyhow!("attached owner"))?;
        let schema: serde_json::Value = serde_json::from_str(ui.parameters.get())?;
        let variants = schema["properties"]["request"]["anyOf"]
            .as_array()
            .ok_or_else(|| anyhow::anyhow!("ui schema anyOf array"))?;
        let actions: Vec<_> = variants.iter().map(|form| form["properties"]["action"]["enum"][0].as_str()).collect();
        // The Mac app draws panels beside the conversation and live views in it. It has no notice or checklist to grant.
        assert_eq!(actions, [Some("observe"), Some("inline_view"), Some("swift_panel")]);
        let notice = call("ui", r#"{"request":{"action":"notice","expected_revision":0,"text":"Ready"}}"#);
        assert_eq!(registry.dispatch(&tx, &context, &notice)?, refused(ToolRefusalCode::UnknownTool));
        let panel = call("ui", r#"{"request":{"action":"swift_panel","expected_revision":0,"id":"report","panel":{"title":"Builds","subtitle":"","style":"table","unit":"","rows":[{"label":"Status","value":"Ready"}]}}}"#);
        assert!(matches!(registry.dispatch(&tx, &context, &panel)?, ToolDispatch::Completed { .. }));
        let revision: i64 = tx.query_row("SELECT max(seq) FROM events WHERE kind='agent.ui.changed'", [], |row| row.get(0))?;
        let view = serde_json::json!({"request": {"action": "inline_view", "expected_revision": revision, "id": "loss",
            "view": {"source": "train", "kind": "line", "title": "Loss", "fields": ["loss"], "anchor": null}}}).to_string();
        let view = call("ui", &view);
        assert_eq!(registry.dispatch(&tx, &context, &view)?, refused(ToolRefusalCode::UiTargetUnknown), "no such stream");
        crate::glyph_bridge::register(&tx, RUN, &crate::glyph_bridge::Registration {
            stream: "train".into(), endpoint: journal.dir.join("train.ndjson"), window_ms: None, stall_ms: None,
        })?;
        let side = StepContext { actor: "side", ..step(journal.cause) };
        assert_eq!(registry.dispatch(&tx, &side, &view)?, refused(ToolRefusalCode::UnknownTool), "only Core has the form");
        assert!(matches!(registry.dispatch(&tx, &context, &view)?, ToolDispatch::Completed { .. }));
        drop(host);
        for request in [&panel, &view] {
            assert_eq!(registry.dispatch(&tx, &context, request)?, refused(ToolRefusalCode::UiUnavailable));
        }
        Ok(())
    }

    #[test]
    fn ui_swift_panel_lifecycle_and_permissions() -> Result<()> {
        use crate::surface::agent_ui::{Policy, Terminals};
        use crate::turn_steps::StepKey;
        use serde_json::json;

        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let mut journal = journal("swift-panel")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let key = StepKey { run: RUN, turn: context.turn, step: 0 };
        let _owner = terminals.attach(RUN, Policy::On)?;
        let defs = registry.step_definitions(&tx, &key, "core")?;
        assert!(defs.iter().any(|t| t.name == "ui" && t.parameters.get().contains("swift_panel")));
        let panel = |value: i64| json!({"title":"Builds","subtitle":"","style":"bars",
            "unit":"%","rows":[{"label":"Passed","value":value}]});
        let request = |revision: i64, panel: serde_json::Value| json!({"request":{
            "action":"swift_panel","expected_revision":revision,"id":"demo","panel":panel
        }}).to_string();
        let latest = || tx.query_row(
            "SELECT seq,json_extract(payload,'$.state.presentation.swift_panels.demo.rows[0].value')
             FROM events WHERE kind='agent.ui.changed' ORDER BY seq DESC LIMIT 1", [],
            |row| Ok((row.get::<_, i64>(0)?, row.get::<_, Option<f64>>(1)?)));
        let send = |args: &str| registry.dispatch(&tx, &context, &call("ui", args));
        let create = request(0, panel(30));
        let off = terminals.attach(RUN, Policy::Off)?;
        assert_eq!(send(&create)?, refused(ToolRefusalCode::UiControlDisabled));
        drop(off);
        let ToolDispatch::RefusedWith { code: ToolRefusalCode::ToolArgumentsInvalid, refusal } = send(&request(0, panel(101)))? else {
            anyhow::bail!("a bar above 100% was not refused");
        };
        assert!(refusal.cause.starts_with("panel.rows[0].value is a number from 0"), "{}", refusal.cause);
        assert!(matches!(send(&create)?, ToolDispatch::Completed { .. }));
        assert_eq!(latest()?.1, Some(30.0));
        assert_eq!(send(&create)?, refused(ToolRefusalCode::UiRevisionConflict));
        assert!(matches!(send(&request(latest()?.0, panel(80)))?, ToolDispatch::Completed { .. }));
        assert_eq!(latest()?.1, Some(80.0));
        assert!(matches!(send(&request(latest()?.0, json!(null)))?, ToolDispatch::Completed { .. }));
        assert_eq!(latest()?.1, None);
        let _ask = terminals.attach(RUN, Policy::Ask)?;
        assert!(matches!(send(&request(latest()?.0, panel(90)))?, ToolDispatch::Completed { .. }));
        assert_eq!(latest()?.1, None);
        assert_eq!(send(&request(latest()?.0, panel(91)))?, refused(ToolRefusalCode::UiConfirmationPending));
        Ok(())
    }

    #[test]
    fn portal_requires_pinned_turn_and_live_permission() -> Result<()> {
        use crate::surface::agent_ui::{Policy, Terminals};
        use crate::turn_steps::StepKey;
        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let mut journal = journal("portal")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let key = StepKey {
            run: RUN,
            turn: context.turn,
            step: 0,
        };
        let request = call("portal", r#"{"request_json":"{\"op\":\"list\"}"}"#);
        let owner = terminals.attach(RUN, Policy::On)?;
        assert_eq!(
            registry.dispatch(&tx, &context, &request)?,
            refused(ToolRefusalCode::UiControlDisabled)
        );
        assert!(
            registry
                .step_definitions(&tx, &key, "core")?
                .iter()
                .any(|t| t.name == "portal")
        );
        assert!(matches!(
            registry.dispatch(&tx, &context, &request)?,
            ToolDispatch::Completed { .. }
        ));
        let send = |action: serde_json::Value| {
            let args = serde_json::json!({"request_json":action.to_string()}).to_string();
            registry.dispatch(&tx, &context, &call("portal", &args))
        };
        let page = serde_json::json!({"id":"plan","name":"Plan","blocks":[
            {"kind":"slider","label":"Size","min":1,"max":10,"number":2},
            {"kind":"calc","label":"Double","program":["$0","2","*"]}
        ]});
        let put = serde_json::json!({"op":"edit","name":"agent-plan","base":0,
            "mutation":"create","change":{"kind":"put","document":{
                "schema":"synth.portal/1","title":"Trial","pages":[page]
            }}});
        assert!(matches!(send(put)?, ToolDispatch::Completed { .. }));
        let simulate = serde_json::json!({"op":"simulate","name":"agent-plan","base":1,
            "page":"plan","index":0,"input":{"kind":"slide","number":7}});
        let preview = send(simulate)?;
        assert!(format!("{preview:?}").contains("14"), "{preview:?}");
        let feedback = send(serde_json::json!({"op":"feedback","name":"agent-plan"}))?;
        assert!(format!("{feedback:?}").contains("reports"));
        let notices: i64 = tx.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind='portal.changed'",
            [RUN], |r| r.get(0),
        )?;
        assert_eq!(notices, 1);
        let veto = terminals.attach(RUN, Policy::Ask)?;
        assert_eq!(
            registry.dispatch(&tx, &context, &request)?,
            refused(ToolRefusalCode::UiControlDisabled)
        );
        drop(veto);
        drop(owner);
        assert_eq!(
            registry.dispatch(&tx, &context, &request)?,
            refused(ToolRefusalCode::UiControlDisabled)
        );
        Ok(())
    }

    #[test]
    fn ui_actions_require_an_attached_owner_and_current_revision() -> Result<()> {
        use crate::surface::agent_ui::{Policy, Terminals};
        use crate::turn_steps::StepKey;

        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let mut journal = journal("ui")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let key = StepKey { run: RUN, turn: context.turn, step: 0 };
        let notice = call("ui", r#"{"request":{"action":"notice","expected_revision":0,"text":"Ready"}}"#);
        assert!(!registry.step_definitions(&tx, &key, context.actor)?.iter().any(|tool| tool.name == "ui"));
        assert_eq!(registry.dispatch(&tx, &context, &notice)?, refused(ToolRefusalCode::UiUnavailable));
        let owner = terminals.attach(RUN, Policy::On)?;
        assert_eq!(registry.step_definitions(&tx, &key, context.actor)?.last().map(|tool| tool.name), Some("ui"));
        let veto = terminals.attach(RUN, Policy::Off)?;
        assert_eq!(registry.dispatch(&tx, &context, &notice)?, refused(ToolRefusalCode::UiControlDisabled));
        drop(veto);
        assert!(matches!(registry.dispatch(&tx, &context, &notice)?, ToolDispatch::Completed { .. }));
        assert_eq!(registry.dispatch(&tx, &context, &notice)?, refused(ToolRefusalCode::UiRevisionConflict));
        let bad = call("ui", r#"{"request":{"action":"notice","text":"bad","expected_revision":0,"clipboard":true}}"#);
        assert_eq!(registry.dispatch(&tx, &context, &bad)?, refused(ToolRefusalCode::ToolArgumentsInvalid));
        for _ in 1..10 {
            let revision: i64 = tx.query_row("SELECT max(seq) FROM events WHERE kind='agent.ui.changed'", [], |r| r.get(0))?;
            let args = format!(r#"{{"request":{{"action":"checklist","expected_revision":{revision},"items":[{{"text":"test","state":"done"}}]}}}}"#);
            assert!(matches!(registry.dispatch(&tx, &context, &call("ui", &args))?, ToolDispatch::Completed { .. }));
        }
        let revision: i64 = tx.query_row("SELECT max(seq) FROM events WHERE kind='agent.ui.changed'", [], |r| r.get(0))?;
        let args = format!(r#"{{"request":{{"action":"notice","text":"one more","expected_revision":{revision}}}}}"#);
        assert_eq!(registry.dispatch(&tx, &context, &call("ui", &args))?, refused(ToolRefusalCode::UiTurnLimit));
        drop(owner);
        assert_eq!(registry.dispatch(&tx, &context, &notice)?, refused(ToolRefusalCode::UiUnavailable));
        Ok(())
    }

    #[test]
    fn native_ui_actions_are_journaled_and_revision_checked() -> Result<()> {
        use crate::surface::agent_ui::{Policy, Terminals};
        use crate::turn_steps::StepKey;

        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let _owner = terminals.attach(RUN, Policy::On)?;
        let mut journal = journal("ui-native")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        let key = StepKey { run: RUN, turn: context.turn, step: 0 };
        let definitions = registry.step_definitions(&tx, &key, context.actor)?;
        let ui = definitions.iter().find(|tool| tool.name == "ui").context("attached UI tool")?;
        assert!(ui.description.contains("without monitors"));
        assert!(ui.description.contains("exact source and view"));
        assert!(ui.description.contains("panel_update receipt"));
        assert!(!definitions.iter().any(|tool| tool.name == "panel_update"));
        let schema: WireJson = serde_json::from_str(ui.parameters.get())?;
        let variants = schema["properties"]["request"]["anyOf"].as_array().context("UI variants")?;
        assert!(variants.iter().any(|variant| variant["properties"]["action"]["enum"][0] == "panel"
            && variant["properties"]["action"]["description"].as_str()
                .is_some_and(|description| description.contains("creates no monitoring"))));
        tx.execute("INSERT INTO surface_sources VALUES(?,?,?,?)",
            rusqlite::params![RUN, "jobs", r#"{"views":["jobs"]}"#, journal.cause])?;
        let target = serde_json::json!({"turn":"turn-1","tool":"t1"});
        crate::journal::append_explicit(
            &tx, RUN, "tool.started", journal.cause, serde_json::json!({"tool_id":"t1","kind":"command","target":"Test",
                "preview":[],"actions":[],"touched":[],"inferred":false,"omitted_lines":0,"role":"core"}),
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Agent("core"),
                cause: crate::run_facts::CauseRef::Turn(context.turn),
                subject: crate::run_facts::SubjectId::Tool("t1"),
                turn: Some(context.turn),
                kind_version: 1,
            },
        )?;
        let actions = [
            (serde_json::json!({"action":"pill","id":"job","text":"Working"}), "pills"),
            (serde_json::json!({"action":"panel","id":"job","view":{"source":"jobs","view":"jobs"}}), "panels"),
            (serde_json::json!({"action":"layout","tiling":"compact"}), "tiling"),
            (serde_json::json!({"action":"expand","target":target,"expanded":true}), "expand"),
            (serde_json::json!({"action":"follow","target":{"kind":"tool","target":target}}), "follow"),
            (serde_json::json!({"action":"focus","target":target}), "focus"),
            (serde_json::json!({"action":"focus","target":{"sequence":2}}), "focus"),
        ];
        let mut revision = 0;
        for (mut action, changed) in actions {
            let previous = serde_json::to_value(crate::surface::agent_ui::snapshot(&tx, RUN, i64::MAX)?)?;
            action["expected_revision"] = serde_json::json!(revision);
            let argument = serde_json::json!({"request":action}).to_string();
            let request = call("ui", &argument);
            let ToolDispatch::Completed { output_json } = registry.dispatch(&tx, &context, &request)? else {
                anyhow::bail!("native UI action did not complete");
            };
            let receipt: WireJson = serde_json::from_str(&output_json)?;
            if changed == "panels" {
                assert_eq!(receipt["output"]["panel_scope"], "terminal_presentation");
                assert_eq!(receipt["output"]["monitors_created"], false);
                let persistent: i64 = tx.query_row(
                    "SELECT count(*) FROM side_panels_v1 WHERE run=?", [RUN], |row| row.get(0),
                )?;
                let monitors: i64 = tx.query_row(
                    "SELECT count(*) FROM monitors_v1 WHERE run=?", [RUN], |row| row.get(0),
                )?;
                assert_eq!((persistent, monitors), (0, 0));
            } else {
                assert!(receipt["output"].get("panel_scope").is_none());
            }
            let state = serde_json::to_value(crate::surface::agent_ui::snapshot(&tx, RUN, i64::MAX)?)?;
            revision = state["revision"].as_i64().context("UI revision")?;
            assert_ne!(previous["presentation"][changed], state["presentation"][changed]);
            assert_eq!(registry.dispatch(&tx, &context, &request)?, refused(ToolRefusalCode::UiRevisionConflict));
        }
        let planted = format!(r#"{{"request":{{"action":"layout","expected_revision":{revision},"tiling":"compact","approvals_visible":false,"spend_visible":false}}}}"#);
        assert_eq!(registry.dispatch(&tx, &context, &call("ui", &planted))?, refused(ToolRefusalCode::ToolArgumentsInvalid));
        Ok(())
    }

    #[test]
    fn native_ui_confirmation_and_owner_close_are_replayable() -> Result<()> {
        use crate::surface::agent_ui::{self, OwnerAction, Policy, Terminals};
        use crate::turn_steps::StepKey;
        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let owner = terminals.attach(RUN, Policy::Ask)?;
        let mut journal = journal("ui-owner")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        registry.step_definitions(&tx, &StepKey { run: RUN, turn: context.turn, step: 0 }, context.actor)?;
        tx.execute("INSERT INTO surface_sources VALUES(?,?,?,?)",
            rusqlite::params![RUN, "jobs", r#"{"views":["jobs"]}"#, journal.cause])?;
        crate::journal::append_explicit(
            &tx, RUN, "turn.reserved", journal.cause, Empty {},
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine,
                cause: crate::run_facts::CauseRef::Turn(context.turn),
                subject: crate::run_facts::SubjectId::Turn(context.turn),
                turn: Some(context.turn),
                kind_version: 1,
            },
        )?;
        let args = r#"{"request":{"action":"panel","expected_revision":0,"id":"job","view":{"source":"jobs","view":"jobs"}}}"#;
        let ToolDispatch::Completed { output_json } = registry.dispatch(&tx, &context, &call("ui", args))? else {
            anyhow::bail!("mount did not enter confirmation");
        };
        let result: WireJson = serde_json::from_str(&output_json)?;
        let revision = result["output"]["revision"].as_i64().context("UI revision")?;
        assert_eq!(result["output"]["pending"], true);
        let state = serde_json::to_value(agent_ui::snapshot(&tx, RUN, revision)?)?;
        assert_eq!(state["presentation"]["panels"], serde_json::json!({}));
        assert_eq!(state["panel_revisions"], serde_json::json!({}));
        tx.commit()?;
        assert!(agent_ui::owner(&mut journal.db, RUN, OwnerAction::Accept { expected_revision: 0 }).is_err());
        let accepted = agent_ui::owner(&mut journal.db, RUN, OwnerAction::Accept { expected_revision: revision })?.into_wire()?;
        let revision = accepted["revision"].as_i64().context("owner revision")?;
        let state = serde_json::to_value(agent_ui::snapshot(&journal.db, RUN, revision)?)?;
        assert_eq!(state["presentation"]["panels"]["job"]["view"], "jobs");
        assert_eq!(state["panel_revisions"]["job"], revision);
        let tx = journal.db.transaction()?;
        let pill = format!(r#"{{"request":{{"action":"pill","expected_revision":{revision},"id":"work","text":"Working"}}}}"#);
        assert!(matches!(registry.dispatch(&tx, &context, &call("ui", &pill))?, ToolDispatch::Completed { .. }));
        let state = serde_json::to_value(agent_ui::snapshot(&tx, RUN, i64::MAX)?)?;
        assert_eq!(state["panel_revisions"]["job"], revision);
        let edited = state["revision"].as_i64().context("pill revision")?;
        let remount = format!(r#"{{"request":{{"action":"panel","expected_revision":{edited},"id":"job","view":{{"source":"jobs","view":"jobs"}}}}}}"#);
        assert!(matches!(registry.dispatch(&tx, &context, &call("ui", &remount))?, ToolDispatch::Completed { .. }));
        let state = serde_json::to_value(agent_ui::snapshot(&tx, RUN, i64::MAX)?)?;
        assert_eq!(state["panel_revisions"]["job"], revision);
        let pending = state["revision"].as_i64().context("replacement pending revision")?;
        tx.commit()?;
        let accepted = agent_ui::owner(&mut journal.db, RUN, OwnerAction::Accept { expected_revision: pending })?.into_wire()?;
        let revision = accepted["revision"].as_i64().context("replacement approval revision")?;
        let state = serde_json::to_value(agent_ui::snapshot(&journal.db, RUN, revision)?)?;
        assert_eq!(state["panel_revisions"]["job"], revision);
        let closed = agent_ui::owner(
            &mut journal.db, RUN, OwnerAction::Close { expected_revision: revision, id: "job".into() },
        )?.into_wire()?;
        let revision = closed["revision"].as_i64().context("close revision")?;
        drop(owner);
        let _owner = terminals.attach(RUN, Policy::On)?;
        let tx = journal.db.transaction()?;
        let args = format!(r#"{{"request":{{"action":"panel","expected_revision":{revision},"id":"alias","view":{{"source":"jobs","view":"jobs"}}}}}}"#);
        assert_eq!(registry.dispatch(&tx, &context, &call("ui", &args))?, refused(ToolRefusalCode::UiPanelClosed));
        tx.commit()?;
        let undone = agent_ui::owner(
            &mut journal.db, RUN, OwnerAction::Undo { expected_revision: revision },
        )?.into_wire()?;
        let revision = undone["revision"].as_i64().context("undo revision")?;
        let state = serde_json::to_value(agent_ui::snapshot(&journal.db, RUN, revision)?)?;
        assert_eq!(state["presentation"]["panels"], serde_json::json!({}));
        assert_eq!(state["panel_revisions"], serde_json::json!({}));
        Ok(())
    }

    #[test]
    fn native_ui_reuses_a_view_already_mounted_in_the_workspace() -> Result<()> {
        use crate::surface::agent_ui::{self, Policy, Terminals};
        use crate::turn_steps::StepKey;
        use engine_core::view_state::ViewState;
        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let _terminal = terminals.attach(RUN, Policy::Ask)?;
        let mut journal = journal("ui-mounted-view")?;
        let context = step(journal.cause);
        let tx = journal.db.transaction()?;
        registry.step_definitions(&tx, &StepKey { run: RUN, turn: context.turn, step: 0 }, context.actor)?;
        tx.execute("INSERT INTO surface_sources VALUES(?,?,?,?)",
            rusqlite::params![RUN, "score-feed", r#"{"views":["glyph-status"]}"#, journal.cause])?;
        let mut layout = ViewState::default().layout;
        layout.mounts.push(serde_json::from_str(r#"{
            "id":"score", "source_id":"score-feed", "view_id":"glyph-status",
            "slot":"right.top", "density":"standard"
        }"#)?);
        tx.execute(
            "INSERT INTO run_view_state(run,revision,layout) VALUES(?,?,?)",
            rusqlite::params![RUN, 1, serde_json::to_string(&layout)?],
        )?;
        let args = r#"{"request":{"action":"panel","expected_revision":0,
            "id":"duplicate","view":{"source":"score-feed","view":"glyph-status"}}}"#;
        let ToolDispatch::Completed { output_json } = registry.dispatch(&tx, &context, &call("ui", args))? else {
            anyhow::bail!("existing view did not return a receipt");
        };
        let result: WireJson = serde_json::from_str(&output_json)?;
        assert_eq!(result["output"], serde_json::json!({"revision":0,"pending":false,"already_mounted":true}));
        assert_eq!(serde_json::to_value(agent_ui::snapshot(&tx, RUN, i64::MAX)?)?["presentation"]["panels"],
            serde_json::json!({}));
        Ok(())
    }

    #[test]
    fn native_ui_observe_reports_only_scoped_owner_mount_and_effective_measurement() -> Result<()> {
        use crate::protocol::Command;
        use crate::surface::{self, Feed, agent_ui::Policy};
        use crate::turn_steps::StepKey;
        use engine_core::view_state::ViewState;
        use serde_json::json;
        use std::time::{SystemTime, UNIX_EPOCH};

        let feed = Feed::default();
        let registry = ToolRegistry::with_terminals(feed.terminals.clone());
        let _terminal = feed.terminals.attach(RUN, Policy::Ask)?;
        let mut journal = journal("ui-owner-measurement")?;
        let now = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
        let registration = || serde_json::from_value(json!({
            "source": "queue-source", "plugin": "rex", "dialect": "status",
            "dialect_version": 1, "schema_ref": "measurement-state", "transport": "push",
            "bounds": {"max_payload_bytes": 1024}, "facts": {"state": {"type": "object"}},
            "streams": {}, "views": ["queue"]
        }));
        let mount = || serde_json::from_value(json!({
            "id": "owner-queue", "source_id": "queue-source", "view_id": "queue",
            "slot": "right.top", "density": "standard"
        }));

        let db = &mut journal.db;
        let other_run = "other-owner-run";
        db.execute("INSERT INTO runs VALUES(?)", [other_run])?;
        db.execute("INSERT INTO run_state VALUES(?,'active')", [other_run])?;
        {
            let tx = db.transaction()?;
            crate::journal::append_test_fact(&tx, other_run, "run.started", 0, json!({}))?;
            tx.commit()?;
        }
        let seed = |db: &mut Connection, run: &str, value: i64| -> Result<i64> {
            let registered = surface::write(db, run, Command::SourceRegister(registration()?), &feed)?
                .into_wire()?;
            let cause = registered["seq"].as_i64().ok_or_else(|| anyhow::anyhow!("missing source seq"))?;
            let receipt = surface::write(db, run, Command::SourceFact(serde_json::from_value(json!({
                "source": "queue-source", "dialect": "status", "dialect_version": 1,
                "id": "measurement", "kind": "state", "cause": cause,
                "payload": {"measurement": {
                    "project": "private title", "source_cursor": 42, "source_time_ms": now - 2000,
                    "valid_until_ms": now + 120000, "value": value
                }, "unrelated": "private content"}
            }))?), &feed)?.into_wire()?;
            let mut layout = ViewState::default().layout;
            layout.mounts.push(mount()?);
            if run == RUN {
                layout.mounts.push(serde_json::from_value(json!({
                    "id": "advisor-queue", "source_id": "queue-source", "view_id": "queue",
                    "slot": "right.bottom", "density": "standard", "mounted_by": "advisor"
                }))?);
            } else {
                layout.mounts[0].id = serde_json::from_value(json!("foreign-queue"))?;
            }
            db.execute(
                "INSERT INTO run_view_state(run,revision,layout) VALUES(?,?,?)",
                rusqlite::params![run, 1, serde_json::to_string(&layout)?],
            )?;
            receipt["seq"].as_i64().ok_or_else(|| anyhow::anyhow!("missing measurement seq"))
        };
        let own_seq = seed(db, RUN, 7)?;
        seed(db, other_run, 99)?;
        let health = |db: &mut Connection, run: &str, state: &str| -> Result<()> {
            surface::write(db, run, Command::SourceHealth(serde_json::from_value(json!({
                "source": "queue-source", "dialect": "status", "dialect_version": 1,
                "generation": 1, "state": state
            }))?), &feed)?;
            Ok(())
        };
        health(db, RUN, "connected")?;
        health(db, other_run, "stale")?;
        let context = step(journal.cause);
        let observe = |db: &mut Connection, actor: &str| -> Result<WireJson> {
            let tx = db.transaction()?;
            let scope = StepContext { actor, ..context };
            let key = StepKey { run: RUN, turn: scope.turn, step: 0 };
            feed.terminals.tools_for(&tx, &key)?;
            let ToolDispatch::Completed { output_json } = registry.dispatch(
                &tx, &scope, &call("ui", r#"{"request":{"action":"observe"}}"#),
            )? else {
                anyhow::bail!("native observe did not return a result");
            };
            tx.commit()?;
            Ok(serde_json::from_str(&output_json)?)
        };
        let reply = observe(db, "core")?;
        let taken = &reply["output"]["owner_mounts"][0]["measurement"]["observed_at"];
        assert!(taken.as_str().is_some_and(|at| at.ends_with('Z')), "{reply}");
        assert_eq!(reply["output"]["owner_mounts"], json!([{
            "id": "owner-queue", "source_id": "queue-source", "view_id": "queue",
            "measurement": {"journal_seq": own_seq, "source_cursor": 42, "source_time_ms": now - 2000,
                            "valid_until_ms": now + 120000, "value": 7, "freshness": "fresh",
                            "observed_at": taken}
        }]));
        assert!(!reply.to_string().contains("private"));
        assert!(!reply.to_string().contains("foreign-queue"));
        assert!(observe(db, "advisor")?["output"].get("owner_mounts").is_none());

        health(db, RUN, "unavailable")?;
        let stale = observe(db, "core")?;
        let measurement = &stale["output"]["owner_mounts"][0]["measurement"];
        assert_eq!(measurement["freshness"], "stale");
        assert_eq!(measurement["source_cursor"], 42);
        assert_eq!(measurement["value"], 7);

        // Reconnect the publisher, then commit an actually expired sample. A
        // connected publisher does not extend that sample's authored lifetime.
        health(db, RUN, "connected")?;
        surface::write(db, RUN, Command::SourceFact(serde_json::from_value(json!({
            "source": "queue-source", "dialect": "status", "dialect_version": 1,
            "id": "expired", "kind": "state", "cause": own_seq,
            "payload": {"measurement": {
                "project": "private title", "source_cursor": 43, "source_time_ms": now - 1000,
                "valid_until_ms": now - 1, "value": 8
            }}
        }))?), &feed)?;
        let expired = observe(db, "core")?;
        let measurement = &expired["output"]["owner_mounts"][0]["measurement"];
        assert_eq!(measurement["freshness"], "stale");
        assert_eq!(measurement["source_cursor"], 43);
        assert_eq!(measurement["valid_until_ms"], now - 1);
        Ok(())
    }

    #[test]
    fn definitions_golden_public_vs_beta() -> Result<()> {
        let public = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(names(&public)?, ["read_file", "count_bytes", "create_file", "replace_file", "mcp_search", "mcp_describe", "mcp_call", "mcp_run"]); // lane:mcpbridge lane:mcprun
        let definitions = public.definitions()?;
        let read = definitions[0].description;
        assert!(read.contains("offset=0 and limit=null"));
        assert!(read.contains("only while next_offset is non-null"));
        let parameters: WireJson = serde_json::from_str(definitions[0].parameters.get())?;
        let offset = parameters["properties"]["offset"]["description"].as_str().context("missing offset description")?;
        assert!(offset.contains("For the whole file, set offset, limit and json_index to null."));
        assert!(offset.contains("A byte offset of 0 starts a range."));
        assert_eq!(
            serde_json::to_string(&definitions[3])?,
            concat!(
                r#"{"type":"function","name":"replace_file","description":"Propose replacing a workspace file. "#,
                r#"Pass content, or restore_sha256 to undo: the sha256 of the file before any of this run's applied edits of the same path, or of content one of them wrote. "#,
                r#"content becomes the whole file: send every line you keep, not only the changed ones. "#,
                r#"before is the current sha256: from read_file, or from the result of your own last edit. The owner approves either mode.","#,
                r#""parameters":{"type":"object","oneOf":["#,
                r#"{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string","description":"The complete new file. "#,
                r#"Every line not in content is deleted."},"before":{"type":"string"},"rewrite":{"type":["boolean","null"],"#,
                r#""description":"true only when you mean to discard most of the existing file; otherwise null."}},"#,
                r#""required":["path","content","before","rewrite"],"additionalProperties":false},"#,
                r#"{"type":"object","properties":{"path":{"type":"string"},"restore_sha256":{"type":"string"},"before":{"type":"string"}},"#,
                r#""required":["path","restore_sha256","before"],"additionalProperties":false}]},"strict":true}"#
            )
        );
        let beta = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        assert_eq!(
            names(&beta)?,
            [
                "read_file", "count_bytes", "create_file", "replace_file", "delegate_subagents",
                "set_workflow_status", "hide_monitor", "open_side_agent_panel", // lane:uitools
                "queue_to", "notify_user", "read_journal",
                "mcp_search", "mcp_describe", "mcp_call", "mcp_run", // lane:mcpbridge lane:mcprun
            ]
        );
        for tool in beta.definitions()? {
            let encoded = serde_json::to_string(&tool)?;
            assert!(encoded.starts_with(r#"{"type":"function","#), "{encoded}");
            assert!(encoded.ends_with(r#","strict":true}"#), "{encoded}");
            assert!(tool.parameters.get().starts_with(r#"{"type":"object","#), "{encoded}");
        }
        // The compiled edition's production registry: beta offers delegation, public does not.
        let expected = if crate::edition::offered_to_some_run(crate::edition::EditionFeature::Subagents) { 15 } else { 8 }; // lane:mcprun (+1) lane:mcpbridge (+3 bridge tools, offered per grant) // lane:uitools (+3 panel tools) lane:pubedition
        assert_eq!(names(&ToolRegistry::for_edition())?.len(), expected);
        Ok(())
    }

    /// lane:mcplive: live16-mcplive saw Core spend one `mcp_run` only printing the result's keys because the
    /// description never said what a bound function returns. It now names the shape and asks for one script.
    #[test]
    fn mcp_run_description_names_the_return_shape_and_one_script() -> Result<()> {
        let public = ToolRegistry::new(ToolSurface::Workspace);
        let run = public.definitions()?.into_iter().find(|tool| tool.name == crate::mcp_bridge::RUN);
        let Some(run) = run else { anyhow::bail!("mcp_run is not offered") };
        assert!(run.description.contains("returns the tool's result parsed from its JSON text"), "{}", run.description);
        assert!(run.description.contains("Do the whole task in one script"), "{}", run.description);
        Ok(())
    }

    /// SYN-6426 / SYN-6430: live runs saw Manager pass digest section names (`turns`, `failures`,
    /// `tool_calls`) to `read_journal.kinds` instead of dotted journal event kinds.
    #[test]
    fn read_journal_schema_names_dotted_kinds_and_allows_omitting_kinds() -> Result<()> {
        let beta = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        let read_journal = beta.definitions()?.into_iter().find(|tool| tool.name == "read_journal");
        let Some(read_journal) = read_journal else { anyhow::bail!("read_journal is not offered") };
        for expected in [
            "effect.refused",
            "turn.finished",
            "tool.finished",
            "source.fact",
            "monitor.fired",
            "mcp.event",
            "turns, failures, tool_calls",
            "omit kinds",
        ] {
            assert!(
                read_journal.description.contains(expected),
                "read_journal description missing {expected:?}: {}",
                read_journal.description
            );
        }
        let schema: serde_json::Value = serde_json::from_str(read_journal.parameters.get())?;
        assert_eq!(schema["required"], serde_json::json!(["since"]));
        let kinds_desc = schema["properties"]["kinds"]["description"]
            .as_str()
            .context("kinds schema description missing")?;
        assert!(kinds_desc.contains("effect.refused") && kinds_desc.contains("turns, failures, tool_calls"), "{kinds_desc}");
        Ok(())
    }

    /// lane:mcpbridge: the bridge tools are advertised and dispatched only where the edition
    /// offers `EditionFeature::Mcp`.
    #[test]
    fn mcp_bridge_tools_follow_the_edition_gate() -> Result<()> {
        let offered = crate::edition::offered_to_some_run(crate::edition::EditionFeature::Mcp);
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        for name in crate::mcp_bridge::TOOL_NAMES {
            assert_eq!(names(&registry)?.contains(&name), offered, "{name}");
        }
        let mut journal = journal("mcp-edition")?;
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,'/w')", [])?;
        let call = registry.dispatch(&tx, &step(journal.cause), &call("mcp_search", r#"{"query":"issues","server":null}"#))?;
        assert_eq!(matches!(call, ToolDispatch::Refused { code: ToolRefusalCode::UnknownTool }), !offered, "{call:?}");
        Ok(())
    }

    #[derive(Deserialize)]
    struct Envelope<T> {
        status: String,
        output: T,
    }

    #[derive(Deserialize)]
    struct ReadSeen {
        path: String,
        sha256: String,
        content: String,
    }

    #[derive(Deserialize)]
    struct CountSeen {
        bytes: usize,
        sha256: String,
    }

    #[test]
    fn read_file_and_count_bytes_complete() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let ToolDispatch::Completed { output_json } =
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml"}"#)?
        else {
            anyhow::bail!("read_file did not complete");
        };
        let read: Envelope<ReadSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(read.status, "complete");
        assert_eq!(read.output.path, "Cargo.toml");
        assert_eq!(read.output.sha256.len(), 64);
        let ToolDispatch::Completed { output_json } =
            dispatch(&registry, "count_bytes", r#"{"path":"Cargo.toml"}"#)?
        else {
            anyhow::bail!("count_bytes did not complete");
        };
        let count: Envelope<CountSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(count.output.bytes, read.output.content.len());
        assert_eq!(count.output.sha256, read.output.sha256);
        Ok(())
    }

    #[test]
    fn workspace_reads_refuse_typed() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let domain = |code| ToolDispatch::Refused { code: ToolRefusalCode::Domain(code) };
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"../escape.txt"}"#)?,
            domain(DomainRefusalCode::InvalidTarget)
        );
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"missing-tool-registry.txt"}"#)?,
            domain(DomainRefusalCode::TargetNotFound)
        );
        assert_eq!(
            dispatch(&registry, "count_bytes", r#"{"path":"src"}"#)?,
            domain(DomainRefusalCode::BoundedRegularFileRequired)
        );
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","extra":1}"#)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        assert_eq!(
            dispatch(&registry, "count_bytes", "not json")?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        Ok(())
    }

    #[test]
    fn create_file_proposes_call_id_effect_idempotently() -> Result<()> {
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("create")?;
        let context = step(journal.cause);
        let arguments = r#"{"path":"notes/new.txt","content":"hello"}"#;
        let tx = journal.db.transaction()?;
        let first = registry.dispatch(&tx, &context, &call("create_file", arguments))?;
        let ToolDispatch::AwaitingApproval { effect_id, .. } = &first else {
            anyhow::bail!("create_file did not propose: {first:?}");
        };
        assert_eq!(effect_id, &super::effect_id(IDENTITY, 0, "c1"));
        // A replayed step re-proposes the same effect: same id, no second proposal.
        assert_eq!(registry.dispatch(&tx, &context, &call("create_file", arguments))?, first);
        let proposals: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed'",
            [RUN],
            |row| row.get(0),
        )?;
        assert_eq!(proposals, 1);
        // The same call id with different intent is an identity conflict, not a second effect.
        assert_eq!(
            registry.dispatch(
                &tx,
                &context,
                &call("create_file", r#"{"path":"notes/new.txt","content":"changed"}"#)
            )?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict)
            }
        );
        tx.commit()?;
        Ok(())
    }

    #[test]
    fn replace_file_requires_revision_and_proposes() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(
            dispatch(&registry, "replace_file", r#"{"path":"a.txt","content":"x"}"#)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        assert_eq!(
            dispatch(&registry, "replace_file", r#"{"path":"a.txt","content":"x","before":"zz"}"#)?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::InvalidRevision)
            }
        );
        let current = crate::files::read("Cargo.toml")?;
        let before = current.sha256;
        // Only the changed lines of a long file is a fragment: refused with the counts, no card.
        let fragment = format!(r#"{{"path":"Cargo.toml","content":"x","before":"{before}","rewrite":null}}"#);
        let ToolDispatch::RefusedWith { code: ToolRefusalCode::ToolArgumentsInvalid, refusal } =
            dispatch(&registry, "replace_file", &fragment)?
        else {
            anyhow::bail!("a fragment replace_file was not refused");
        };
        assert_eq!(refusal.code, "replace_file_fragment");
        assert!(refusal.cause.contains("keeps 0 of"), "{}", refusal.cause);
        // The whole file with one line changed still proposes.
        let edited = serde_json::to_string(&current.content.replacen("[package]", "[package] ", 1))?;
        let whole = format!(r#"{{"path":"Cargo.toml","content":{edited},"before":"{before}","rewrite":null}}"#);
        assert!(matches!(
            dispatch(&registry, "replace_file", &whole)?,
            ToolDispatch::AwaitingApproval { .. }
        ));
        // A deliberate rewrite proposes too.
        let arguments = format!(r#"{{"path":"Cargo.toml","content":"x","before":"{before}","rewrite":true}}"#);
        assert!(matches!(
            dispatch(&registry, "replace_file", &arguments)?,
            ToolDispatch::AwaitingApproval { .. }
        ));
        let large = format!(r#"{{"path":"a.txt","content":"{}"}}"#, "x".repeat(24 * 1024 + 1));
        assert_eq!(
            dispatch(&registry, "create_file", &large)?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::EditTooLarge)
            }
        );
        // A hidden name is refused as one; `.` and `..` stay paths outside the rules.
        for (path, code) in [
            (".latexmkrc", DomainRefusalCode::HiddenTargetRefused),
            ("notes/.git/config", DomainRefusalCode::HiddenTargetRefused),
            ("../latexmkrc", DomainRefusalCode::InvalidTargetOrEffect),
            ("notes/../../.latexmkrc", DomainRefusalCode::InvalidTargetOrEffect),
            ("./latexmkrc", DomainRefusalCode::InvalidTargetOrEffect),
        ] {
            let arguments = format!(r#"{{"path":"{path}","content":"x"}}"#);
            let refused = ToolDispatch::Refused { code: ToolRefusalCode::Domain(code) };
            assert_eq!(dispatch(&registry, "create_file", &arguments)?, refused, "{path}");
        }
        let plain = dispatch(&registry, "create_file", r#"{"path":"latexmkrc","content":"x"}"#)?;
        assert!(matches!(plain, ToolDispatch::AwaitingApproval { .. }), "{plain:?}");
        Ok(())
    }

    #[test]
    fn replace_file_stale_revision_refuses_without_proposal() -> Result<()> {
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("stale")?;
        let context = step(journal.cause);
        let stale = "0".repeat(64);
        let arguments = format!(r#"{{"path":"Cargo.toml","content":"x","before":"{stale}"}}"#);
        let tx = journal.db.transaction()?;
        let dispatched = registry.dispatch(&tx, &context, &call("replace_file", &arguments))?;
        assert_eq!(
            dispatched,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::TargetRevisionConflict)
            }
        );
        assert_eq!(
            dispatched.settled_output().as_deref(),
            Some(r#"{"status":"refused","code":"target_revision_conflict"}"#)
        );
        let proposals: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed'",
            [RUN],
            |row| row.get(0),
        )?;
        assert_eq!(proposals, 0);
        Ok(())
    }

    #[test]
    fn restore_file_proposes_only_an_applied_revision_of_the_same_path() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("restore")?;
        let context = step(journal.cause);
        let before = crate::files::read("Cargo.toml")?.sha256;
        let original = "# Exact prior bytes\n[workspace]\n";
        let restore = format!("{:x}", Sha256::digest(original.as_bytes()));
        let tx = journal.db.transaction()?;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES \
             (?1,'other-path','notes.toml',?2,'d','succeeded',1), \
             (?1,'unapplied','Cargo.toml',?2,'d','denied',2)",
            rusqlite::params![RUN, original],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action) VALUES (?1,'other-path',?2),(?1,'unapplied',?2)",
            rusqlite::params![RUN, serde_json::to_string(&Action::Replace)?],
        )?;
        let arguments = serde_json::json!({"path":"Cargo.toml", "before":before, "restore_sha256":restore});
        let arguments = arguments.to_string();
        assert!(matches!(
            registry.dispatch(&tx, &context, &call("replace_file", &arguments))?,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::RecordedRevisionUnavailable),
                ..
            }
        ));
        tx.execute("UPDATE effects SET phase='succeeded' WHERE run=?1 AND id='unapplied'", [RUN])?;
        // SYN-6694: the file now differs from what the run last wrote, so the restore is refused.
        assert!(matches!(
            registry.dispatch(&tx, &context, &call("replace_file", &arguments))?,
            ToolDispatch::RefusedWith {
                code: ToolRefusalCode::Domain(DomainRefusalCode::FileChangedOutsideRun),
                ..
            }
        ));
        // A later applied edit wrote the current file: restoring the earlier revision proposes.
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES (?1,'later','Cargo.toml',?2,'d','succeeded',3)",
            rusqlite::params![RUN, std::fs::read_to_string("Cargo.toml")?],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action) VALUES (?1,'later',?2)",
            rusqlite::params![RUN, serde_json::to_string(&Action::Replace)?],
        )?;
        let ToolDispatch::AwaitingApproval { effect_id, .. } =
            registry.dispatch(&tx, &context, &call("replace_file", &arguments))?
        else {
            anyhow::bail!("restore must await owner approval");
        };
        let proposed: String = tx.query_row(
            "SELECT body FROM effects WHERE run=?1 AND id=?2 AND phase='proposed'",
            rusqlite::params![RUN, effect_id],
            |row| row.get(0),
        )?;
        assert_eq!(proposed, original);
        let preview = || -> Result<serde_json::Value> {
            let request = serde_json::from_value(serde_json::json!({
                "version":crate::protocol::WIRE_VERSION, "run":RUN,
                "command":{"op":"preview", "effect":effect_id}
            }))?;
            Ok(serde_json::to_value(crate::journal::read(&tx, request)?)?)
        };
        assert_eq!(preview()?["restore_sha256"], restore);
        let pinned: Vec<u8> = tx.query_row(
            "SELECT b.body FROM run_blobs r JOIN blobs b USING(sha256)
             WHERE r.run=? AND r.sha256=?",
            rusqlite::params![RUN, before],
            |row| row.get(0),
        )?;
        assert_eq!(pinned, std::fs::read("Cargo.toml")?);
        assert_eq!(preview()?["before_content"], String::from_utf8(pinned)?);
        tx.execute("UPDATE effects SET phase='denied' WHERE run=?1 AND id='unapplied'", [RUN])?;
        assert!(preview()?.get("restore_sha256").is_none());
        assert_eq!(crate::files::read("Cargo.toml")?.sha256, before);
        Ok(())
    }

    /// SYN-6694: edit, edit again, then restore to the content before the first edit. That
    /// content was uncommitted; only the run's stored pre-image holds it.
    #[test]
    fn restore_file_returns_to_the_uncommitted_session_start() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("restore-start")?;
        let context = step(journal.cause);
        let current = std::fs::read_to_string("Cargo.toml")?;
        let before = crate::files::read("Cargo.toml")?.sha256;
        let start = "# uncommitted session start\n[workspace]\n";
        let first = "# first edit\n[workspace]\n";
        let tx = journal.db.transaction()?;
        let start_pin = crate::blobs::put(&tx, RUN, start.as_bytes())?.sha256;
        let first_pin = crate::blobs::put(&tx, RUN, first.as_bytes())?.sha256;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES \
             (?1,'edit-1','Cargo.toml',?2,'d','succeeded',1), \
             (?1,'edit-2','Cargo.toml',?3,'d','succeeded',2)",
            rusqlite::params![RUN, first, current],
        )?;
        let replace = serde_json::to_string(&Action::Replace)?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action,before) VALUES (?1,'edit-1',?2,?3),(?1,'edit-2',?2,?4)",
            rusqlite::params![RUN, replace, start_pin, first_pin],
        )?;
        let arguments = serde_json::json!({"path":"Cargo.toml", "before":before, "restore_sha256":start_pin});
        let ToolDispatch::AwaitingApproval { effect_id, .. } =
            registry.dispatch(&tx, &context, &call("replace_file", &arguments.to_string()))?
        else {
            anyhow::bail!("restoring the session start must await one approval");
        };
        let request = serde_json::from_value(serde_json::json!({
            "version":crate::protocol::WIRE_VERSION, "run":RUN,
            "command":{"op":"preview", "effect":effect_id}
        }))?;
        let preview = serde_json::to_value(crate::journal::read(&tx, request)?)?;
        // The card names the file, the hash it restores to, and the diff from the current text.
        assert_eq!(preview["name"], "Cargo.toml");
        assert_eq!(preview["restore_sha256"], start_pin);
        assert_eq!(preview["content"], start);
        assert_eq!(preview["before_content"], current);
        assert_eq!(crate::files::read("Cargo.toml")?.sha256, before);
        Ok(())
    }

    /// SYN-6717: a restore target held only by ANOTHER run's applied edit is unavailable, and
    /// one this run holds but over the edit size limit is refused before any card exists.
    #[test]
    fn restore_file_refuses_another_runs_revision_and_an_oversized_target() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("restore-bounds")?;
        let context = step(journal.cause);
        let current = std::fs::read_to_string("Cargo.toml")?;
        let before = crate::files::read("Cargo.toml")?.sha256;
        let elsewhere = "# only another run wrote this\n[workspace]\n";
        let oversized = format!("# {}\n", "x".repeat(24 * 1024));
        let replace = serde_json::to_string(&Action::Replace)?;
        let tx = journal.db.transaction()?;
        tx.execute("INSERT INTO runs(run) VALUES ('other-run')", [])?;
        let elsewhere_pin = crate::blobs::put(&tx, "other-run", elsewhere.as_bytes())?.sha256;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES \
             ('other-run','theirs','Cargo.toml',?1,'d','succeeded',1)",
            [elsewhere],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action,before) VALUES ('other-run','theirs',?1,?2)",
            rusqlite::params![replace, elsewhere_pin],
        )?;
        let restore = |target: &str| -> Result<ToolDispatch> {
            let arguments = serde_json::json!({"path":"Cargo.toml", "before":before, "restore_sha256":target});
            registry.dispatch(&tx, &context, &call("replace_file", &arguments.to_string()))
        };
        // Neither the other run's written content nor its pre-image is this run's revision.
        for target in [crate::file_restore::sha256_hex(elsewhere), elsewhere_pin] {
            assert!(matches!(
                restore(&target)?,
                ToolDispatch::RefusedWith {
                    code: ToolRefusalCode::Domain(DomainRefusalCode::RecordedRevisionUnavailable),
                    ..
                }
            ));
        }
        // This run's pre-image is over the 24 KiB edit limit: refused, no card.
        let oversized_pin = crate::blobs::put(&tx, RUN, oversized.as_bytes())?.sha256;
        tx.execute(
            "INSERT INTO effects(run,id,name,body,digest,phase,cursor) VALUES (?1,'shrink','Cargo.toml',?2,'d','succeeded',1)",
            rusqlite::params![RUN, current],
        )?;
        tx.execute(
            "INSERT INTO file_actions(run,id,action,before) VALUES (?1,'shrink',?2,?3)",
            rusqlite::params![RUN, replace, oversized_pin],
        )?;
        assert_eq!(
            restore(&oversized_pin)?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::EditTooLarge)
            }
        );
        let proposals: i64 = tx.query_row(
            "SELECT COUNT(*) FROM effects WHERE phase='proposed'",
            [],
            |row| row.get(0),
        )?;
        assert_eq!(proposals, 0);
        assert_eq!(crate::files::read("Cargo.toml")?.sha256, before);
        Ok(())
    }

    #[test]
    fn unadvertised_and_agent_tools_refuse() -> Result<()> {
        let public = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(
            dispatch(&public, "delegate_subagents", r#"{"assignments":[]}"#)?,
            refused(ToolRefusalCode::UnknownTool)
        );
        assert_eq!(dispatch(&public, "shell", "{}")?, refused(ToolRefusalCode::UnknownTool));
        let beta = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        // Agent tools without a dispatch arm are not advertised, so a call is unknown.
        assert_eq!(dispatch(&beta, "ui_manage", r#"{"action":"observe","args":{}}"#)?, refused(ToolRefusalCode::UnknownTool));
        assert_eq!(
            refused(ToolRefusalCode::UnknownTool).settled_output().as_deref(),
            Some(r#"{"status":"refused","code":"unknown_tool"}"#)
        );
        Ok(())
    }

    #[test]
    fn settled_effects_map_to_function_call_output() -> Result<()> {
        assert_eq!(
            effect_output(&DeliveryReceipt::Denied { seq: 4, replaced_by: None })?.as_deref(),
            Some(r#"{"status":"denied"}"#)
        );
        assert_eq!(effect_output(&DeliveryReceipt::Approved { seq: 4 })?, None);
        assert_eq!(
            effect_output(&DeliveryReceipt::Complete { seq: 5, output: None })?.as_deref(),
            Some(r#"{"status":"complete"}"#)
        );
        let refusal: anyhow::Error =
            DomainRefusalCode::TargetRevisionConflict.required(Some(RUN), "target_revision_matches").into();
        assert_eq!(
            ToolOutput::Refused { code: effect_refusal_code(&refusal), refusal: None }.encode(), // lane:refusecause
            r#"{"status":"refused","code":"target_revision_conflict"}"#
        );
        Ok(())
    }

    /// SYN-6688, owner ruling 2026-12-10 (Codex's default): an outside file is read and counted
    /// directly, with no approval card. Credential files stay refused, also through a symlink.
    #[test]
    fn outside_workspace_files_read_directly_and_credentials_stay_refused() -> Result<()> {
        const KNOWN: &str = r#"{"provider":"inkling-2-mini","model":"inkling-2-mini"}"#;
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let external_dir = std::env::temp_dir().join(format!(
            "sc-external-read-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&external_dir)?;
        let external_file = external_dir.join("request.toml");
        std::fs::write(&external_file, "name = \"craftax\"\n")?;
        std::fs::write(external_dir.join(".env"), "KEY=1\n")?;
        std::fs::write(external_dir.join("id_ed25519"), "-----BEGIN OPENSSH PRIVATE KEY-----\n")?;
        std::os::unix::fs::symlink(external_dir.join(".env"), external_dir.join("notes.txt"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let args = |path: &std::path::Path| serde_json::json!({"path": path.to_string_lossy()}).to_string();

        assert_eq!(
            dispatch(&registry, "read_file", &args(&external_dir.join("missing.toml")))?,
            ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::TargetNotFound) }
        );
        assert_eq!(
            dispatch(&registry, "read_file", &args(&external_dir))?,
            ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::BoundedRegularFileRequired) }
        );
        let inside_abs = std::fs::canonicalize("Cargo.toml")?;
        assert!(matches!(dispatch(&registry, "read_file", &args(&inside_abs))?, ToolDispatch::Completed { .. }));

        let ToolDispatch::Completed { output_json } = dispatch(&registry, "read_file", &args(&external_file))? else {
            anyhow::bail!("an outside read should complete without a card");
        };
        let read: Envelope<ReadSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(read.output.path, external_file.to_string_lossy());
        assert_eq!(read.output.content, "name = \"craftax\"\n");
        let ToolDispatch::Completed { output_json } = dispatch(&registry, "count_bytes", &args(&external_file))? else {
            anyhow::bail!("an outside count should complete without a card");
        };
        let count: Envelope<CountSeen> = serde_json::from_str(&output_json)?;
        assert_eq!((count.output.bytes, count.output.sha256), (17, read.output.sha256));

        for path in [external_dir.join(".env"), external_dir.join("notes.txt"), external_dir.join("id_ed25519")] {
            let refused = dispatch(&registry, "count_bytes", &args(&path))?;
            let ToolDispatch::RefusedWith { code, refusal } = refused else {
                anyhow::bail!("{path:?} should be refused as a credential file: {refused:?}");
            };
            assert_eq!((code, refusal.code.as_str()), (ToolRefusalCode::CredentialFileRefused, "credential_file_refused"));
            // Core's read asks the owner (`credential_read`); it never completes by itself.
            assert!(matches!(
                dispatch_from(Some(KNOWN), &registry, "read_file", &args(&path))?,
                ToolDispatch::AwaitingApproval { .. }
            ));
            // Unknown who would get the text: the plain refusal, and the turn goes on.
            let unknown = [
                None,
                Some(r#"{"provider":null,"model":"inkling-2-mini"}"#),
                Some(r#"{"provider":"inkling-2-mini","model":null}"#),
                Some(r#"{"provider":7,"model":"inkling-2-mini"}"#),
                Some(r#"{"provider":"","model":"inkling-2-mini"}"#),
                Some("{}"),
            ];
            let mut closed = vec![("no step", dispatch(&registry, "read_file", &args(&path))?)];
            for receipt in unknown {
                closed.push((receipt.unwrap_or("no receipt"), dispatch_from(receipt, &registry, "read_file", &args(&path))?));
            }
            for (case, answer) in closed {
                assert!(
                    matches!(&answer, ToolDispatch::RefusedWith { code: ToolRefusalCode::CredentialFileRefused, .. }),
                    "{case}: {answer:?}"
                );
            }
        }
        // A notebook of another project, by its own name and through a link.
        let store = external_dir.join(".synth-notebook");
        std::fs::create_dir_all(&store)?;
        std::fs::write(store.join("project.json"), "{}\n")?;
        std::os::unix::fs::symlink(&store, external_dir.join("pages"))?;
        for tool in ["read_file", "count_bytes"] {
            for path in [store.join("project.json"), external_dir.join("pages/project.json")] {
                assert_eq!(
                    dispatch(&registry, tool, &args(&path))?,
                    ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::HiddenTargetRefused) },
                    "{tool} {path:?}"
                );
            }
        }
        let credential_alias = external_dir.join("notes.txt");
        let select = serde_json::json!({"path": credential_alias, "json_index": 0}).to_string();
        assert!(matches!(
            dispatch_from(Some(KNOWN), &registry, "read_file", &select)?,
            ToolDispatch::AwaitingApproval { .. }
        ));
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","offset":0,"json_index":0}"#)?,
            ToolDispatch::Refused { code: ToolRefusalCode::ToolArgumentsInvalid }
        );
        let _ = std::fs::remove_dir_all(&external_dir);
        Ok(())
    }

    /// The folders are found from HOME, and a relative path from the working folder, so the case runs
    /// in a process of its own whose home folder is also its project.
    #[test]
    fn a_direct_read_opens_no_owners_notebook_folder() -> Result<()> {
        const NAME: &str = "a_direct_read_opens_no_owners_notebook_folder";
        let Some(home) = std::env::var_os("NOTEBOOK_READ_CHILD").map(std::path::PathBuf::from) else {
            let home = std::env::temp_dir().join(format!("sc-owner-notes-{}", std::process::id()));
            std::fs::create_dir_all(&home)?;
            let status = std::process::Command::new(std::env::current_exe()?)
                .args(["--exact", &format!("tool_registry::tests::{NAME}")])
                .current_dir(&home)
                .env("HOME", &home)
                .env("NOTEBOOK_READ_CHILD", &home)
                .env("SYNTH_NOTEBOOK_STATE", home.join("moved"))
                .env("XDG_DATA_HOME", home.join("data"))
                .status()?;
            std::fs::remove_dir_all(&home)?;
            anyhow::ensure!(status.success(), "{NAME} failed in its child");
            return Ok(());
        };
        let support = "Library/Application Support/Synth Code";
        let runs = home.join(".synth-code/mcp/state/notebook");
        std::fs::create_dir_all(&runs)?;
        let locator = serde_json::json!({"owner": home.join("connected"), "notes_root": home.join("notes")});
        std::fs::write(runs.join("run-1.json"), locator.to_string())?;
        std::fs::write(runs.join("run-2.json"), "damaged")?;
        let grants = home.join(support).join("Notebook/agent-keys");
        std::fs::create_dir_all(&grants)?;
        // Longer than a run's record: many folders with long names.
        let long = serde_json::json!({"folder": "relative", "salt": "0".repeat(20_000)});
        let granted = serde_json::json!({"grants": [5, long, {"folder": home.join("granted")}]});
        std::fs::write(grants.join("grants.json"), granted.to_string())?;
        let mut owners = ["Notebook", "notebook-profile"].map(|name| format!("{support}/{name}")).to_vec();
        owners.push(".local/share/synth-code/notebook/state".to_owned());
        let closed = owners.iter().map(String::as_str).chain([
            "moved", "connected", "granted", "data/synth-code/notebook/state", "Library/Application Support/Synth Code/Notebook/agent-keys",
        ]);
        for folder in closed.clone().chain([support]) {
            std::fs::create_dir_all(home.join(folder))?;
            std::fs::write(home.join(folder).join("notes.json"), "{}\n")?;
        }
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let read = |tool: &str, path: &std::path::Path| {
            dispatch(&registry, tool, &serde_json::json!({"path": path}).to_string())
        };
        for tool in ["read_file", "count_bytes"] {
            for folder in closed.clone() {
                let name = std::path::Path::new(folder).join("notes.json");
                for path in [home.join(&name), name] {
                    assert_eq!(
                        read(tool, &path)?,
                        ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::HiddenTargetRefused) },
                        "{tool} {path:?}"
                    );
                }
            }
            let beside = home.join(support).join("notes.json");
            assert!(matches!(read(tool, &beside)?, ToolDispatch::Completed { .. }), "{tool} {beside:?}");
        }
        Ok(())
    }

    /// A `read_external` card proposed before SYN-6688 still delivers, pinned to its digest.
    #[test]
    fn journaled_read_external_cards_still_deliver_pinned() -> Result<()> {
        let external_dir = std::env::temp_dir().join(format!(
            "sc-legacy-read-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&external_dir)?;
        let external_file = external_dir.join("request.toml");
        std::fs::write(&external_file, "name = \"craftax\"\n")?;
        let canonical = std::fs::canonicalize(&external_file)?.to_string_lossy().into_owned();
        let sha256 = format!("{:x}", Sha256::digest(b"name = \"craftax\"\n"));
        let body = serde_json::json!({
            "tool": "read_file", "requested_path": canonical, "path": canonical, "bytes": 17,
            "sha256": sha256,
            "summary": {"kind": "read_external", "tool": "read_file", "path": canonical, "bytes": 17, "sha256": sha256},
        })
        .to_string();
        let seen: ReadSeen = serde_json::from_str(super::deliver_external_read(&body)?.get())?;
        assert_eq!(seen.content, "name = \"craftax\"\n");
        std::fs::write(&external_file, "tampered = true\n")?;
        let changed = super::deliver_external_read(&body)
            .err()
            .context("expected revision conflict after the external file changed")?;
        assert_eq!(
            super::effect_refusal_code(&changed),
            ToolRefusalCode::Domain(DomainRefusalCode::TargetRevisionConflict)
        );
        let _ = std::fs::remove_dir_all(&external_dir);
        Ok(())
    }

    #[derive(Debug, Deserialize)]
    struct RangeSeen {
        path: String,
        sha256: String,
        file_bytes: u64,
        offset: u64,
        content: String,
        next_offset: Option<u64>,
        next_limit: Option<u64>,
    }

    /// A test file, removed when dropped.
    struct ScratchFile(PathBuf);

    impl Drop for ScratchFile {
        fn drop(&mut self) {
            let _ = std::fs::remove_file(&self.0);
        }
    }

    fn range_seen(dispatched: ToolDispatch) -> Result<RangeSeen> {
        let ToolDispatch::Completed { output_json } = dispatched else {
            anyhow::bail!("expected a ranged read to complete: {dispatched:?}");
        };
        let seen: Envelope<RangeSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(seen.status, "complete");
        Ok(seen.output)
    }

    fn too_large_cause(dispatched: ToolDispatch) -> Result<String> {
        let ToolDispatch::RefusedWith { code, refusal } = dispatched else {
            anyhow::bail!("expected a too-large refusal with a cause: {dispatched:?}");
        };
        assert_eq!(code, ToolRefusalCode::Domain(DomainRefusalCode::BoundedRegularFileRequired));
        assert_eq!(refusal.code, "bounded_regular_file_required");
        Ok(refusal.cause)
    }

    /// SYN-6688: a workspace file over one read is refused with its size and how to read part
    /// of it; offset and limit then read it in parts that cut only between characters.
    #[test]
    fn large_workspace_files_read_in_ranges() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let name = format!("sc-range-{}.txt", std::process::id());
        // "é" is 2 bytes at READ_BYTES_MAX - 1, so a full first read ends inside it.
        let text = format!("{}é{}", "a".repeat(READ_BYTES_MAX - 1), "b".repeat(9_000));
        std::fs::write(&name, &text)?;
        let _scratch = ScratchFile(PathBuf::from(&name));
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let read = |offset: serde_json::Value, limit: serde_json::Value| {
            dispatch(&registry, "read_file", &serde_json::json!({"path": name, "offset": offset, "limit": limit}).to_string())
        };

        let cause = too_large_cause(read(serde_json::Value::Null, serde_json::Value::Null)?)?;
        assert!(cause.contains(&format!("file is {} bytes", text.len())), "{cause}");
        assert!(cause.contains("offset and limit") && cause.contains("next_offset"), "{cause}");

        let first = range_seen(read(0.into(), READ_BYTES_MAX.into())?)?;
        assert_eq!(first.path, name);
        assert_eq!((first.offset, first.file_bytes), (0, text.len() as u64));
        assert_eq!(first.content, "a".repeat(READ_BYTES_MAX - 1));
        assert_eq!(first.sha256, format!("{:x}", Sha256::digest(text.as_bytes())));
        let next = first.next_offset.context("first read should continue")?;
        assert_eq!(next, (READ_BYTES_MAX - 1) as u64);
        assert_eq!(first.next_limit, None);

        let rest = range_seen(read(next.into(), serde_json::Value::Null)?)?;
        assert_eq!(rest.content, format!("é{}", "b".repeat(9_000)));
        assert_eq!((rest.offset, rest.next_offset), (next, None));
        assert_eq!(rest.next_limit, None);
        assert_eq!(rest.sha256, first.sha256);

        // A start inside "é" moves forward to the next character.
        let inside = range_seen(read(READ_BYTES_MAX.into(), 4.into())?)?;
        assert_eq!(inside.offset, (READ_BYTES_MAX + 1) as u64);
        assert_eq!(inside.content, "bbb");
        assert_eq!(inside.next_offset, Some((READ_BYTES_MAX + 4) as u64));
        let continuation = inside.next_offset.context("byte offset after the targeted slice")?;
        let next_limit = inside.next_limit.context("remaining bytes fit in one larger page")?;
        assert_eq!(next_limit, inside.file_bytes - continuation);
        let final_page = range_seen(read(continuation.into(), next_limit.into())?)?;
        assert_eq!(final_page.content, &text[continuation as usize..]);
        assert_eq!((final_page.next_offset, final_page.next_limit), (None, None));

        // A character cut off by the end of the file never completes: not UTF-8, as a whole
        // read says, rather than a next_offset that never moves.
        let mut cut = text.into_bytes();
        cut.push(0xC3);
        std::fs::write(&name, &cut)?;
        let tail = (cut.len() - 3) as u64;
        assert_eq!(
            read(tail.into(), 10.into())?,
            ToolDispatch::Refused { code: ToolRefusalCode::TargetNotUtf8 }
        );
        Ok(())
    }

    /// Strict tool schemas send offset and limit as null on every call: that reads the whole
    /// file exactly as a path-only call does, and the side-read gate still sees the path.
    #[test]
    fn null_range_reads_the_whole_file_and_the_side_gate_reads_its_path() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","offset":null,"limit":null}"#)?,
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml"}"#)?
        );
        assert!(!names_absolute_path(r#"{"path":"Cargo.toml","offset":null,"limit":null}"#));
        assert!(names_absolute_path(r#"{"path":"/etc/hosts","offset":0,"limit":10}"#));
        assert!(names_absolute_path("not json"));
        // A limit below one character reads one character's worth; the reply says where to go on.
        let tiny = range_seen(dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","offset":0,"limit":0}"#)?)?;
        assert_eq!(tiny.content.len(), RANGE_LIMIT_MIN);
        assert_eq!(tiny.next_offset, Some(RANGE_LIMIT_MIN as u64));
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","offset":-1,"limit":null}"#)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        Ok(())
    }

    /// SYN-6688 outside the workspace: a too-large whole read is refused with its size, and
    /// ranged reads return parts of it directly, with no approval card.
    #[test]
    fn large_outside_workspace_files_read_in_ranges() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let external_dir = std::env::temp_dir().join(format!(
            "sc-external-range-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&external_dir)?;
        let external_file = external_dir.join("decisions.json");
        let text = format!("[{}]", vec!["{\"seed\":6737,\"action\":\"noop\"}"; 1_200].join(","));
        assert!(text.len() > READ_BYTES_MAX);
        std::fs::write(&external_file, &text)?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let path = external_file.to_string_lossy().into_owned();

        let whole = serde_json::json!({"path": path, "offset": null, "limit": null}).to_string();
        let cause = too_large_cause(dispatch(&registry, "read_file", &whole)?)?;
        assert!(cause.contains(&format!("file is {} bytes", text.len())), "{cause}");

        let ranged = serde_json::json!({"path": path, "offset": 100, "limit": 50}).to_string();
        let seen = range_seen(dispatch(&registry, "read_file", &ranged)?)?;
        assert_eq!(seen.path, path);
        assert_eq!(seen.content, &text[100..150]);
        assert_eq!((seen.offset, seen.file_bytes, seen.next_offset), (100, text.len() as u64, Some(150)));
        assert_eq!(seen.sha256, format!("{:x}", Sha256::digest(text.as_bytes())));
        let _ = std::fs::remove_dir_all(&external_dir);
        Ok(())
    }
}
