//! Agent definitions as versioned profile data (SYN-6422, side-agents spec §0.1).
//!
//! Rust holds the mechanism only: the entry schema, its validation, the versioned store and the
//! `agent_*` handlers. Which agents exist, their prompts, tools and cadences are data: the shipped
//! defaults live in `src/profile_agents/agents.default.json` (compiled in; it ships with the runtime source, unlike the beta-only subagents plugin).
#![cfg_attr(not(test), allow(dead_code))]

pub(crate) mod applied;
pub(crate) mod handlers;
pub(crate) mod store;

use serde::{Deserialize, Serialize};
use std::collections::HashSet;

/// The shipped default entries (Manager, Advisor, Visualizer), as pack data.
const DEFAULT_AGENTS: &str = include_str!("profile_agents/agents.default.json");

/// Which kind of node an entry defines.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RoleClass {
    Side,
    Subagent,
}

/// Where the agent's prompt comes from.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum PromptSource {
    /// A journaled workspace document; each turn records the revision it read.
    Document { id: String },
    Inline { text: String },
}

impl PromptSource {
    fn is_empty(&self) -> bool {
        match self {
            Self::Document { id } => id.trim().is_empty(),
            Self::Inline { text } => text.trim().is_empty(),
        }
    }
}

/// Timer part of a wake policy. `None` is a named absence: the agent wakes on signals only.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Cadence {
    None,
    Every { seconds: u64 },
}

/// A wake signal key, as written in profile data. Validation parses it into the closed
/// [`SignalSource`](crate::wakes::SignalSource) set; an unknown key is a typed refusal.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(transparent)]
pub struct WakeSignal(pub String);

impl WakeSignal {
    /// Parse the spec §2 grammar: `turn.settled:<role>`, `job.finished`, `job.failed`,
    /// `grade.recorded`, `source.registered`, `panel.stale`, `user.asked:<role>` and
    /// `approval.pending>N min` (N >= 0, matching `schedule_wake`'s `minimum: 0`; the space is optional), `glyph:<stream>[/kind]`, and `mcp:<server>[/<kind>|/event:<name>|/<name>]`.
    pub(crate) fn parse(&self, agent: &str) -> Result<crate::wakes::SignalSource, AgentRefusal> {
        use crate::wakes::SignalSource;
        let raw = self.0.trim();
        let unknown = || AgentRefusal::UnknownSignal {
            agent: agent.to_owned(),
            signal: self.0.clone(),
        };
        let role = |rest: &str| {
            let rest = rest.trim();
            (!rest.is_empty()).then(|| rest.to_owned()).ok_or_else(unknown)
        };
        if let Some(rest) = raw.strip_prefix("turn.settled:") {
            return Ok(SignalSource::TurnSettled { role: role(rest)? });
        }
        if let Some(rest) = raw.strip_prefix("user.asked:") {
            return Ok(SignalSource::UserAsked { role: role(rest)? });
        }
        if let Some(rest) = raw.strip_prefix("glyph:") {
            // lane:glyph: `glyph:<stream>[/kind]`, kind from the closed glyph.event set.
            let (stream, kind) = match rest.split_once('/') {
                Some((stream, kind)) => (stream, Some(crate::glyph_bridge::Kind::parse(kind.trim()).ok_or_else(unknown)?)),
                None => (rest, None),
            };
            return Ok(SignalSource::Glyph { stream: role(stream)?, kind });
        }
        if let Some(rest) = raw.strip_prefix("mcp:") {
            // `mcp:<server>[/<kind>|/event:<event_name>|/<event_name>]`
            let valid_event_name = |name: &str, allow_colon: bool| -> bool {
                !name.is_empty()
                    && name.len() <= engine_core::limits::MCP_BRIDGE_NAME_BYTES_MAX
                    && !name.contains('/')
                    && (allow_colon || !name.contains(':'))
                    && name.bytes().all(|b| {
                        b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b':')
                    })
            };
            let (server, kind, event_name) = match rest.split_once('/') {
                Some((server, tail)) => {
                    let trimmed = tail.trim();
                    if let Some(raw_name) = trimmed.strip_prefix("event:") {
                        let name = raw_name.trim();
                        if !valid_event_name(name, true) {
                            return Err(unknown());
                        }
                        (
                            server,
                            Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                            Some(name.to_string()),
                        )
                    } else if let Some(parsed_kind) = crate::mcp_bridge::events::McpEventKind::parse(trimmed) {
                        (server, Some(parsed_kind), None)
                    } else if valid_event_name(trimmed, false) {
                        (
                            server,
                            Some(crate::mcp_bridge::events::McpEventKind::EventsEvent),
                            Some(trimmed.to_string()),
                        )
                    } else {
                        return Err(unknown());
                    }
                }
                None => (rest, None, None),
            };
            return Ok(SignalSource::McpEvent { server: role(server)?, kind, event_name });
        }
        if let Some(rest) = raw.strip_prefix("approval.pending>") {
            let minutes = rest
                .trim()
                .strip_suffix("min")
                .map(str::trim)
                .and_then(|n| n.parse::<u32>().ok())
                .ok_or_else(unknown)?;
            return Ok(SignalSource::ApprovalPending { minutes });
        }
        match raw {
            "job.finished" => Ok(SignalSource::JobFinished),
            "job.failed" => Ok(SignalSource::JobFailed),
            "grade.recorded" => Ok(SignalSource::GradeRecorded),
            "glyph.paired_exception" => Ok(SignalSource::PairedException),
            "glyph.paired_evidence" => Ok(SignalSource::PairedEvidence),
            "glyph.source.registered" => Ok(SignalSource::GlyphSourceRegistered),
            "source.monitorable" => Ok(SignalSource::MonitorableSource),
            "source.registered" => Ok(SignalSource::SourceRegistered),
            "panel.stale" => Ok(SignalSource::PanelStale),
            _ => Err(unknown()),
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct WakePolicy {
    pub cadence: Cadence,
    pub signals: Vec<WakeSignal>,
    /// A cadence-woken turn whose journal digest hash equals the hash at the agent's
    /// checkpoint settles as `skipped_unchanged` with no model call (`side_digest`).
    /// Signal-woken turns never skip. Absent means `false`.
    #[serde(default)]
    pub skip_when_unchanged: bool,
    /// Reviews of this agent that may wait at once. Absent means the runtime's or the
    /// project's limit (`review_limit`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_limit: Option<u64>,
}

/// Context assembly recipe. Item keys are opaque here: context assembly owns their meaning.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ContextRecipe {
    pub items: Vec<String>,
}

/// Effective monitor mutation authority derived from `tools` and `grants.manage_monitors`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum MonitorAuthority {
    /// Holds no monitor mutation tool (`monitor_create`, `monitor_update`, `monitor_delete`).
    None,
    /// May create, update, and delete only monitors it owns (`grants.manage_monitors == false`).
    OwnOnly,
    /// May also update or delete other agents' monitors (`grants.manage_monitors == true`).
    CrossAgent,
}

const MONITOR_CREATE_TOOL: &str = "monitor_create";
const MONITOR_MUTATION_TOOLS: [&str; 3] = [MONITOR_CREATE_TOOL, "monitor_update", "monitor_delete"];
const CROSS_AGENT_MONITOR_TOOLS: [&str; 3] = ["monitor_update", "monitor_delete", "panel_update"];

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentGrants {
    /// Targets this agent may `queue_to`.
    pub queue_to: Vec<String>,
    /// May revise other side agents' entries (spec §0.1 grant).
    pub revise_others: bool,
    pub workspace_write: bool,
    /// Cross-agent grant: may update or delete other agents' monitors (and panels).
    /// When `false`, holding monitor CRUD tools confers `MonitorAuthority::OwnOnly` — enforced
    /// as `not_owner` on foreign monitors (`monitors::tools`) and foreign panels (`agent_tools::panel`).
    #[serde(default)]
    pub manage_monitors: bool,
}

/// One agent definition in the profile.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct AgentEntry {
    pub name: String,
    pub role: RoleClass,
    pub enabled: bool,
    pub prompt: PromptSource,
    pub tools: Vec<String>,
    pub wake: WakePolicy,
    pub context: ContextRecipe,
    pub grants: AgentGrants,
    /// Provisional playbook edits to this agent's own playbook apply without approval
    /// (SYN-6432). Not an `agent_revise` field: only the user's profile sets it.
    #[serde(default)]
    pub self_tune: bool,
    /// Monitors this agent's setup turn creates when work launches (SYN-6427). Absent in
    /// older stored versions, so it defaults to none.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub monitor_templates: Vec<MonitorTemplate>,
    /// The spend budget this agent's digest reports against (SYN-6426). Absent means
    /// the digest reports spend with no budget and never journals `budget.threshold`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub budget: Option<SpendBudget>,
}

impl AgentEntry {
    /// Effective monitor mutation scope combining `tools` and cross-agent `grants.manage_monitors`.
    pub fn monitor_authority(&self) -> MonitorAuthority {
        let has_mutation_tool = self.tools.iter().any(|tool| MONITOR_MUTATION_TOOLS.contains(&tool.as_str()));
        if !has_mutation_tool {
            MonitorAuthority::None
        } else if self.grants.manage_monitors {
            MonitorAuthority::CrossAgent
        } else {
            MonitorAuthority::OwnOnly
        }
    }
}

/// A run spend budget in model tokens, as profile data.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct SpendBudget {
    /// The run's token budget across every role's step receipts.
    pub total_tokens: u64,
    /// The percent of `total_tokens` at which `budget.threshold` is journaled, once.
    /// Manager's 80% notice also activates the 95% wrap-up milestone.
    /// Validated to [`THRESHOLD_PERCENT_MIN`]..=[`THRESHOLD_PERCENT_MAX`].
    pub threshold_percent: u8,
}

/// The smallest budget threshold: 0% would cross before any spend.
pub const THRESHOLD_PERCENT_MIN: u8 = 1;
/// The largest budget threshold: a percent of the budget, so the whole budget.
pub const THRESHOLD_PERCENT_MAX: u8 = 100;

/// What kind of work a launch is; templates are keyed by it.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum LaunchKind {
    Job,
    Hillclimb,
    Eval,
    /// lane:bridge: an owner-approved `workspace_evaluate` run's stream (SYN-6431).
    WorkspaceEvaluation,
    /// The user asked the agent to watch something.
    Watch,
}

/// The placeholder a template's `id` and spec strings use for the launched target.
pub const TEMPLATE_TARGET: &str = "{target}";

/// One monitor to create on a launch of `launch`. `spec` is a `monitor_create` spec whose
/// strings may contain [`TEMPLATE_TARGET`]; validation proves it instantiates to a typed spec.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct MonitorTemplate {
    pub launch: LaunchKind,
    pub id: String,
    pub spec: serde_json::Value,
}

impl MonitorTemplate {
    /// This template with every [`TEMPLATE_TARGET`] replaced by `target`.
    pub(crate) fn instantiate(&self, target: &str) -> (String, serde_json::Value) {
        fn fill(value: &serde_json::Value, target: &str) -> serde_json::Value {
            use serde_json::Value;
            match value {
                Value::String(text) => Value::String(text.replace(TEMPLATE_TARGET, target)),
                Value::Array(items) => Value::Array(items.iter().map(|item| fill(item, target)).collect()),
                Value::Object(map) => {
                    Value::Object(map.iter().map(|(key, item)| (key.clone(), fill(item, target))).collect())
                }
                other => other.clone(),
            }
        }
        (self.id.replace(TEMPLATE_TARGET, target), fill(&self.spec, target))
    }

    fn check(&self, agent: &str) -> Result<(), AgentRefusal> {
        let (_, spec) = self.instantiate("target");
        serde_json::from_value::<crate::monitors::model::MonitorSpec>(spec)
            .map(drop)
            .map_err(|err| AgentRefusal::InvalidMonitorTemplate {
                agent: agent.to_owned(),
                id: self.id.clone(),
                cause: err.to_string(),
            })
    }
}

/// The tool names the runtime can dispatch; supplied by the tool registry owner.
pub struct ToolCatalog<'a> {
    names: HashSet<&'a str>,
}

impl<'a> ToolCatalog<'a> {
    pub fn new(names: impl IntoIterator<Item = &'a str>) -> Self {
        Self {
            names: names.into_iter().collect(),
        }
    }

    fn knows(&self, name: &str) -> bool {
        self.names.contains(name)
    }
}

/// A typed refusal for an agent definition or an `agent_*` change.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "code", rename_all = "snake_case")]
pub enum AgentRefusal {
    UnknownTool { agent: String, tool: String },
    /// A `wake.signals` key outside the closed signal-source set.
    UnknownSignal { agent: String, signal: String },
    DuplicateAgent { agent: String },
    CadenceOutOfRange { agent: String, seconds: u64, min: u64, max: u64 },
    /// A `wake.review_limit` of zero or over the runtime's maximum.
    ReviewLimitOutOfRange { agent: String, review_limit: u64, min: u64, max: u64 },
    /// A `budget.threshold_percent` outside 1..=100.
    ThresholdPercentOutOfRange { agent: String, threshold_percent: u8, min: u8, max: u8 },
    MissingPrompt { agent: String },
    MissingName,
    UnknownAgent { agent: String },
    /// The stored or supplied definition does not match the schema.
    InvalidAgentDefinition { cause: String },
    /// Rollback asked for with no earlier version to restore.
    NoPreviousVersion,
    /// No version has been seeded for the run.
    NoAgentVersion,
    /// A `monitor_templates` entry whose spec is not a valid monitor spec.
    InvalidMonitorTemplate { agent: String, id: String, cause: String },
    /// `grants.manage_monitors` or `monitor_templates` contradicts the agent's declared `tools`.
    ContradictoryMonitorGrant { agent: String, stage: &'static str, cause: String },
}

impl AgentRefusal {
    pub fn code(&self) -> &'static str {
        match self {
            Self::UnknownTool { .. } => "unknown_tool",
            Self::UnknownSignal { .. } => "unknown_signal",
            Self::DuplicateAgent { .. } => "duplicate_agent",
            Self::CadenceOutOfRange { .. } => "cadence_out_of_range",
            Self::ReviewLimitOutOfRange { .. } => "review_limit_out_of_range",
            Self::ThresholdPercentOutOfRange { .. } => "threshold_percent_out_of_range",
            Self::MissingPrompt { .. } => "missing_prompt",
            Self::MissingName => "missing_name",
            Self::UnknownAgent { .. } => "unknown_agent",
            Self::InvalidAgentDefinition { .. } => "invalid_agent_definition",
            Self::NoPreviousVersion => "no_previous_version",
            Self::NoAgentVersion => "no_agent_version",
            Self::InvalidMonitorTemplate { .. } => "invalid_monitor_template",
            Self::ContradictoryMonitorGrant { .. } => "contradictory_monitor_grant",
        }
    }
}

impl std::fmt::Display for AgentRefusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match serde_json::to_string(self) {
            Ok(body) => write!(f, "agent_profile_refused {body}"),
            Err(_) => write!(f, "agent_profile_refused code={}", self.code()),
        }
    }
}

impl std::error::Error for AgentRefusal {}

fn check_monitor_grants(entry: &AgentEntry) -> Result<(), AgentRefusal> {
    if entry.grants.manage_monitors
        && !entry.tools.iter().any(|tool| CROSS_AGENT_MONITOR_TOOLS.contains(&tool.as_str()))
    {
        return Err(AgentRefusal::ContradictoryMonitorGrant {
            agent: entry.name.clone(),
            stage: "profile_validation",
            cause: "manage_monitors_true_without_cross_agent_tool".to_owned(),
        });
    }
    if !entry.monitor_templates.is_empty() && !entry.tools.iter().any(|tool| tool == MONITOR_CREATE_TOOL) {
        return Err(AgentRefusal::ContradictoryMonitorGrant {
            agent: entry.name.clone(),
            stage: "profile_validation",
            cause: "monitor_templates_without_monitor_create".to_owned(),
        });
    }
    Ok(())
}

/// Validate a whole agent set: unique names, present prompts, in-range cadences, known tools,
/// and consistent monitor grants vs declared tools.
pub fn validate(entries: &[AgentEntry], catalog: &ToolCatalog<'_>) -> Result<(), AgentRefusal> {
    validate_shape(entries)?;
    for entry in entries {
        if let Some(tool) = entry.tools.iter().find(|tool| !catalog.knows(tool)) {
            return Err(AgentRefusal::UnknownTool {
                agent: entry.name.clone(),
                tool: tool.clone(),
            });
        }
        check_monitor_grants(entry)?;
    }
    Ok(())
}

/// The catalog-independent checks; `profiles::configure` runs these on stored profiles.
pub fn validate_shape(entries: &[AgentEntry]) -> Result<(), AgentRefusal> {
    use engine_core::limits::{AGENT_CADENCE_SECONDS_MAX, AGENT_CADENCE_SECONDS_MIN, REVIEW_LIMIT_MAX};
    let mut seen = HashSet::new();
    for entry in entries {
        for signal in &entry.wake.signals {
            signal.parse(&entry.name)?;
        }
        for template in &entry.monitor_templates {
            template.check(&entry.name)?;
        }
        if entry.name.trim().is_empty() {
            return Err(AgentRefusal::MissingName);
        }
        if !seen.insert(entry.name.as_str()) {
            return Err(AgentRefusal::DuplicateAgent {
                agent: entry.name.clone(),
            });
        }
        if entry.prompt.is_empty() {
            return Err(AgentRefusal::MissingPrompt {
                agent: entry.name.clone(),
            });
        }
        if let Some(budget) = entry.budget
            && !(THRESHOLD_PERCENT_MIN..=THRESHOLD_PERCENT_MAX).contains(&budget.threshold_percent)
        {
            return Err(AgentRefusal::ThresholdPercentOutOfRange {
                agent: entry.name.clone(),
                threshold_percent: budget.threshold_percent,
                min: THRESHOLD_PERCENT_MIN,
                max: THRESHOLD_PERCENT_MAX,
            });
        }
        if let Some(review_limit) = entry.wake.review_limit
            && !(1..=REVIEW_LIMIT_MAX).contains(&review_limit)
        {
            return Err(AgentRefusal::ReviewLimitOutOfRange {
                agent: entry.name.clone(),
                review_limit,
                min: 1,
                max: REVIEW_LIMIT_MAX,
            });
        }
        let Cadence::Every { seconds } = entry.wake.cadence else {
            continue;
        };
        if !(AGENT_CADENCE_SECONDS_MIN..=AGENT_CADENCE_SECONDS_MAX).contains(&seconds) {
            return Err(AgentRefusal::CadenceOutOfRange {
                agent: entry.name.clone(),
                seconds,
                min: AGENT_CADENCE_SECONDS_MIN,
                max: AGENT_CADENCE_SECONDS_MAX,
            });
        }
    }
    Ok(())
}

/// Parse an agent set from JSON; unknown fields are refused.
pub fn parse(raw: &str) -> Result<Vec<AgentEntry>, AgentRefusal> {
    serde_json::from_str(raw).map_err(|err| AgentRefusal::InvalidAgentDefinition {
        cause: err.to_string(),
    })
}

/// The shipped default entries.
pub fn defaults() -> Result<Vec<AgentEntry>, AgentRefusal> {
    let entries = parse(DEFAULT_AGENTS)?;
    validate_shape(&entries)?;
    for entry in &entries {
        check_monitor_grants(entry)?;
    }
    Ok(entries)
}

#[cfg(test)]
mod tests;
