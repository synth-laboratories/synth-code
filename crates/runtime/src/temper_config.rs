//! `[temper.limits]` and `[temper.roles.<role>]` of `synth-code.toml` (SYN-6435).
//!
//! The shipped `synth-code.toml` is the default policy; the person's copy next to the journal,
//! in the private state folder, overrides it key by key. The file of the same name in the opened
//! repository is not read here: it can only enable MCP servers (`mcp_host/registry.py`).
//!
//! Every limit's ceiling is its generated value in `engine_core::limits` (from `limits.toml`): a
//! value in `[floor, ceiling]` applies, any other value is the typed config error
//! `temper_config_out_of_bounds`, and an unknown key or a malformed file is
//! `temper_config_invalid`. Nothing here names an agent: `core` and `subagent` are role classes;
//! every other `[temper.roles.<name>]` is a side agent's profile-data defaults, which the
//! single-agent public edition ignores.
//!
//! A retired key (`KeyStatus::Retired`) still parses, so a workspace file written before it was
//! retired keeps loading, and its value limits nothing. On 2026-12-11, when the owner removed
//! the turn step limit, `limits.turn_step_budget` and the planned, never enforced
//! `roles.subagent_step_budget` were both retired.

use std::{collections::BTreeMap, path::Path};

use anyhow::{Context, Result};
use engine_core::limits;
use rusqlite::Connection;
use serde::Deserialize;

use crate::{domain_refusal::DomainRefusalCode as Code, edition::Edition};

const SHIPPED_POLICY: &str = include_str!("../synth-code.toml");
const POLICY_FILE: &str = "synth-code.toml";

/// Whether the runtime reads a key today, as the shipped file's comments mark it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum KeyStatus {
    Enforced,
    Planned,
    /// Accepted and ignored, so older workspace files still load.
    Retired,
}

/// Every `[temper.limits]` and `[temper.roles.*]` key the parser accepts, with its status.
pub(crate) const KEYS: &[(&str, KeyStatus)] = &[
    ("limits.worker_slots", KeyStatus::Enforced),
    ("limits.core_reserved_slots", KeyStatus::Enforced),
    ("limits.monitor_reserved_slots", KeyStatus::Enforced),
    ("limits.turn_step_budget", KeyStatus::Retired),
    ("limits.max_agent_depth", KeyStatus::Enforced),
    ("limits.messages_per_turn", KeyStatus::Enforced),
    ("limits.queued_messages_per_node", KeyStatus::Enforced),
    ("limits.waiting_wakes_per_node", KeyStatus::Enforced),
    ("roles.context_doc", KeyStatus::Planned),
    ("roles.playbook", KeyStatus::Planned),
    ("roles.max_concurrent_subagents", KeyStatus::Enforced),
    ("roles.max_subagents_per_run", KeyStatus::Enforced),
    ("roles.max_turns", KeyStatus::Enforced),
    ("roles.subagent_step_budget", KeyStatus::Retired),
    ("roles.enabled", KeyStatus::Planned),
    ("roles.heartbeat", KeyStatus::Planned),
    ("roles.skip_unchanged", KeyStatus::Planned),
    ("roles.signals", KeyStatus::Planned),
    ("roles.effort", KeyStatus::Planned),
    ("roles.max_monitors", KeyStatus::Planned),
    ("roles.max_monitors_per_job", KeyStatus::Planned),
    ("roles.max_live_panels", KeyStatus::Planned),
    ("roles.budget_share", KeyStatus::Planned),
    ("roles.actors", KeyStatus::Enforced), // lane:advisorfollow
];

#[derive(Deserialize)]
struct Policy {
    temper: TemperSections,
}

/// The sections this module reads; `permissions` and `tools` belong to `messaging`.
#[derive(Deserialize)]
struct TemperSections {
    #[serde(default)]
    limits: LimitKeys,
    #[serde(default)]
    roles: Roles,
}

#[derive(Deserialize, Default, Clone, Copy)]
#[serde(default, deny_unknown_fields)]
struct LimitKeys {
    worker_slots: Option<u32>,
    core_reserved_slots: Option<u32>,
    monitor_reserved_slots: Option<u32>,
    /// Retired 2026-12-11 (turns have no step limit): any value parses and is ignored.
    #[serde(rename = "turn_step_budget")]
    _retired_turn_step_budget: Option<serde::de::IgnoredAny>,
    max_agent_depth: Option<u8>,
    messages_per_turn: Option<u32>,
    queued_messages_per_node: Option<u64>,
    waiting_wakes_per_node: Option<u64>,
}

#[derive(Deserialize, Default)]
struct Roles {
    #[serde(default)]
    core: RoleSettings,
    #[serde(default)]
    subagent: RoleSettings,
    /// Side agents' defaults, keyed by profile agent name.
    #[serde(flatten)]
    side: BTreeMap<String, RoleSettings>,
}

/// One `[temper.roles.<role>]` table. Keys a role class does not use stay absent.
#[derive(Deserialize, Default, Clone, Debug, PartialEq)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct RoleSettings {
    pub(crate) context_doc: Option<String>,
    pub(crate) playbook: Option<String>,
    pub(crate) max_concurrent_subagents: Option<u64>,
    pub(crate) max_subagents_per_run: Option<u64>,
    pub(crate) max_turns: Option<u32>,
    /// Retired 2026-12-11 (turns have no step limit); planned, never enforced. Any value
    /// parses and is ignored.
    #[serde(rename = "subagent_step_budget")]
    _retired_subagent_step_budget: Option<serde::de::IgnoredAny>,
    pub(crate) enabled: Option<bool>,
    pub(crate) heartbeat: Option<String>,
    pub(crate) skip_unchanged: Option<bool>,
    pub(crate) signals: Option<Vec<String>>,
    pub(crate) effort: Option<String>,
    pub(crate) max_monitors: Option<u32>,
    pub(crate) max_monitors_per_job: Option<u32>,
    pub(crate) max_live_panels: Option<u32>,
    pub(crate) budget_share: Option<f64>,
    pub(crate) actors: Option<Vec<String>>, // lane:advisorfollow
}

/// The delegating role classes; side agents never delegate.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum RoleClass {
    Core,
    Subagent,
}

/// Worker-slot reservation class (SYN-6598): Core may fill all `worker_slots`, monitor
/// wakes leave `core_reserved_slots` free, and ordinary workers/delegates additionally leave
/// `monitor_reserved_slots` free so delegations never starve a separately requested monitor.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SlotClass {
    Core,
    Monitor,
    Worker,
}

/// Runtime-wide limits after the workspace overrides, each within its bounds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Limits {
    pub(crate) worker_slots: u32,
    pub(crate) core_reserved_slots: u32,
    pub(crate) monitor_reserved_slots: u32,
    pub(crate) max_agent_depth: u8,
    pub(crate) messages_per_turn: u32,
    pub(crate) queued_messages_per_node: u64,
    pub(crate) waiting_wakes_per_node: u64,
}

impl Limits {
    /// Worker slots a turn of `class` may fill.
    pub(crate) fn worker_limit_for(&self, class: SlotClass) -> u32 {
        match class {
            SlotClass::Core => self.worker_slots,
            SlotClass::Monitor => self.worker_slots.saturating_sub(self.core_reserved_slots),
            SlotClass::Worker => self
                .worker_slots
                .saturating_sub(self.core_reserved_slots)
                .saturating_sub(self.monitor_reserved_slots),
        }
    }

    /// Worker slots a turn may fill (`core` vs non-core worker). Kept for callers without a
    /// distinct monitor classification.
    #[cfg(test)]
    pub(crate) fn worker_limit(&self, core: bool) -> u32 {
        self.worker_limit_for(if core { SlotClass::Core } else { SlotClass::Worker })
    }
}

/// One role class's delegation limits.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct DelegationLimits {
    /// Delegated subagents open at once.
    pub(crate) concurrent: u64,
    /// Subagents delegated per run; named absence: the class has no per-run cap.
    pub(crate) per_run: Option<u64>,
    /// Turns the delegating agent may have taken; named absence: no turn cap.
    pub(crate) max_turns: Option<u32>,
}

/// The resolved `[temper.*]` limits and role settings for one journal.
pub(crate) struct TemperConfig {
    limits: Limits,
    shipped_waiting_wakes: u64,
    roles: Roles,
}

impl TemperConfig {
    pub(crate) fn limits(&self) -> Limits {
        self.limits
    }

    /// `waiting_wakes_per_node` before any project file.
    pub(crate) fn shipped_waiting_wakes(&self) -> u64 {
        self.shipped_waiting_wakes
    }

    pub(crate) fn delegation(&self, class: RoleClass) -> Result<DelegationLimits> {
        let (role, concurrent_max, per_run_max) = match class {
            RoleClass::Core => {
                (&self.roles.core, limits::CORE_CONCURRENT_SUBAGENTS_MAX, Some(limits::CORE_SUBAGENTS_PER_RUN_MAX))
            }
            RoleClass::Subagent => (&self.roles.subagent, limits::SUBAGENT_CONCURRENT_SUBAGENTS_MAX, None),
        };
        let concurrent = bounded("max_concurrent_subagents", role.max_concurrent_subagents, 0, concurrent_max)?;
        let per_run = match (role.max_subagents_per_run, per_run_max) {
            (Some(value), Some(max)) => Some(bounded("max_subagents_per_run", Some(value), 0, max)?),
            (None, Some(max)) => Some(max),
            (Some(value), None) => {
                return Err(Code::TemperConfigOutOfBounds
                    .limit(None, "max_subagents_per_run_unsupported", 0, value)
                    .into());
            }
            (None, None) => None,
        };
        let max_turns = match class {
            RoleClass::Core => None,
            RoleClass::Subagent => Some(bounded("max_turns", role.max_turns, 1, limits::SUBAGENT_MAX_TURNS)?),
        };
        Ok(DelegationLimits { concurrent, per_run, max_turns })
    }

    /// The `context_doc` a delegated subagent's turns read.
    pub(crate) fn subagent_doc(&self) -> Option<&str> {
        self.roles.subagent.context_doc.as_deref()
    }

    /// Side agents' role defaults; the single-agent public edition has none.
    pub(crate) fn side_roles(&self, edition: Edition) -> impl Iterator<Item = (&str, &RoleSettings)> {
        let side = match edition {
            Edition::Beta => Some(&self.roles.side),
            Edition::Public => None,
        };
        side.into_iter().flatten().map(|(name, settings)| (name.as_str(), settings))
    }
}

/// The `synth-code.toml` text that governs the journal `tx` writes: the person's copy next to
/// it, or the shipped default. `RuntimeRoots` keeps that folder out of the repository's reach.
pub(crate) fn policy_text(tx: &Connection) -> Result<String> {
    Ok(own_policy_text(tx)?.unwrap_or_else(|| SHIPPED_POLICY.to_owned()))
}

/// The person's own `synth-code.toml`, where there is one.
pub(crate) fn own_policy_text(tx: &Connection) -> Result<Option<String>> {
    let path = tx.path().and_then(|p| Path::new(p).parent()).map(|dir| dir.join(POLICY_FILE));
    if let Some(path) = path {
        match std::fs::read_to_string(&path) {
            Ok(text) => return Ok(Some(text)),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(anyhow::Error::new(e).context(format!("read {}", path.display()))),
        }
    }
    Ok(None)
}

/// The resolved config for the journal `tx` writes.
pub(crate) fn load(tx: &Connection) -> Result<TemperConfig> {
    resolve(&policy_text(tx)?)
}

/// `workspace` resolved over the shipped defaults: a key the workspace leaves out takes the
/// shipped value; a key absent from both takes its generated ceiling.
pub(crate) fn resolve(workspace: &str) -> Result<TemperConfig> {
    let shipped = parse(SHIPPED_POLICY).context("shipped synth-code.toml")?;
    let mut policy = parse(workspace)?;
    let (w, s) = (policy.limits, shipped.limits);
    let worker_slots = bounded("worker_slots", w.worker_slots.or(s.worker_slots), 1, limits::WORKER_SLOTS)?;
    let reserved = w.core_reserved_slots.or(s.core_reserved_slots);
    let core_reserved_slots = bounded("core_reserved_slots", reserved, 0, worker_slots - 1)?;
    let monitor_max = (worker_slots - 1).saturating_sub(core_reserved_slots);
    let monitor_reserved = w.monitor_reserved_slots.or(s.monitor_reserved_slots);
    let monitor_reserved_slots = bounded("monitor_reserved_slots", monitor_reserved, 0, monitor_max)?;
    let limits = Limits {
        worker_slots,
        core_reserved_slots,
        monitor_reserved_slots,
        max_agent_depth: bounded(
            "max_agent_depth",
            w.max_agent_depth.or(s.max_agent_depth),
            1,
            limits::AGENT_DEPTH_MAX,
        )?,
        messages_per_turn: bounded(
            "messages_per_turn",
            w.messages_per_turn.or(s.messages_per_turn),
            1,
            limits::TURN_MESSAGES_MAX,
        )?,
        queued_messages_per_node: bounded(
            "queued_messages_per_node",
            w.queued_messages_per_node.or(s.queued_messages_per_node),
            1,
            limits::QUEUED_MESSAGES_MAX,
        )?,
        waiting_wakes_per_node: bounded(
            "waiting_wakes_per_node",
            w.waiting_wakes_per_node.or(s.waiting_wakes_per_node),
            1,
            limits::WAITING_WAKES_MAX,
        )?,
    };
    policy.roles.core = merged(policy.roles.core, shipped.roles.core);
    policy.roles.subagent = merged(policy.roles.subagent, shipped.roles.subagent);
    let config = TemperConfig {
        limits,
        shipped_waiting_wakes: s.waiting_wakes_per_node.unwrap_or(limits::WAITING_WAKES_MAX),
        roles: policy.roles,
    };
    // Validate the delegation keys up front, so a bad workspace file fails at load.
    config.delegation(RoleClass::Core)?;
    config.delegation(RoleClass::Subagent)?;
    Ok(config)
}

fn parse(text: &str) -> Result<TemperSections> {
    let policy: Policy = toml::from_str(text)
        .map_err(|e| anyhow::Error::new(e).context(Code::TemperConfigInvalid.required(None, "temper_config_parses")))?;
    Ok(policy.temper)
}

/// The workspace role settings with every absent key filled from the shipped ones.
fn merged(workspace: RoleSettings, shipped: RoleSettings) -> RoleSettings {
    RoleSettings {
        context_doc: workspace.context_doc.or(shipped.context_doc),
        playbook: workspace.playbook.or(shipped.playbook),
        max_concurrent_subagents: workspace.max_concurrent_subagents.or(shipped.max_concurrent_subagents),
        max_subagents_per_run: workspace.max_subagents_per_run.or(shipped.max_subagents_per_run),
        max_turns: workspace.max_turns.or(shipped.max_turns),
        _retired_subagent_step_budget: None,
        enabled: workspace.enabled.or(shipped.enabled),
        heartbeat: workspace.heartbeat.or(shipped.heartbeat),
        skip_unchanged: workspace.skip_unchanged.or(shipped.skip_unchanged),
        signals: workspace.signals.or(shipped.signals),
        effort: workspace.effort.or(shipped.effort),
        max_monitors: workspace.max_monitors.or(shipped.max_monitors),
        max_monitors_per_job: workspace.max_monitors_per_job.or(shipped.max_monitors_per_job),
        max_live_panels: workspace.max_live_panels.or(shipped.max_live_panels),
        budget_share: workspace.budget_share.or(shipped.budget_share),
        actors: workspace.actors.or(shipped.actors), // lane:advisorfollow
    }
}

/// `value` (or `max` when absent everywhere) if it lies in `[min, max]`; otherwise the
/// typed config error naming `key`.
fn bounded<T>(key: &'static str, value: Option<T>, min: T, max: T) -> Result<T>
where
    T: Copy + PartialOrd + Into<u64>,
{
    let value = value.unwrap_or(max);
    if (min..=max).contains(&value) {
        return Ok(value);
    }
    Err(Code::TemperConfigOutOfBounds.range(None, key, min.into(), max.into(), value.into()).into())
}

/// Test support: write the shipped policy, with `from` replaced by `to`, as the workspace
/// `synth-code.toml` in `dir` (the journal's directory).
#[cfg(test)]
pub(crate) fn write_workspace_override(dir: &Path, from: &str, to: &str) -> Result<()> {
    anyhow::ensure!(SHIPPED_POLICY.matches(from).count() == 1, "override anchor {from:?} is not unique");
    std::fs::write(dir.join(POLICY_FILE), SHIPPED_POLICY.replacen(from, to, 1))?;
    Ok(())
}

#[cfg(test)]
#[path = "temper_config_tests.rs"]
mod tests;
