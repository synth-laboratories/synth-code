//! SYN-6435: `[temper.limits]` and `[temper.roles.*]` parse into typed, bounded settings.
use super::*;
use crate::fault::{Refusal, RefusalCode};

/// The shipped policy with `from` replaced by `to`.
fn shipped_with(from: &str, to: &str) -> String {
    assert_eq!(SHIPPED_POLICY.matches(from).count(), 1, "anchor {from:?}");
    SHIPPED_POLICY.replacen(from, to, 1)
}

fn refusal(error: &anyhow::Error) -> (RefusalCode, &'static str) {
    let refusal = error.downcast_ref::<Refusal>().unwrap_or_else(|| panic!("untyped error: {error:#}"));
    (refusal.code, refusal.failed_check)
}

fn out_of_bounds(key: &'static str) -> (RefusalCode, &'static str) {
    (RefusalCode::Domain(Code::TemperConfigOutOfBounds), key)
}

#[test]
fn the_shipped_policy_resolves_to_the_generated_limits() -> Result<()> {
    let config = resolve(SHIPPED_POLICY)?;
    assert_eq!(
        config.limits(),
        Limits {
            worker_slots: limits::WORKER_SLOTS,
            core_reserved_slots: limits::CORE_RESERVED_SLOTS,
            monitor_reserved_slots: limits::MONITOR_RESERVED_SLOTS,
            max_agent_depth: limits::AGENT_DEPTH_MAX,
            messages_per_turn: limits::TURN_MESSAGES_MAX,
            queued_messages_per_node: limits::QUEUED_MESSAGES_MAX,
            waiting_wakes_per_node: limits::WAITING_WAKES_MAX,
        }
    );
    assert_eq!(
        config.delegation(RoleClass::Core)?,
        DelegationLimits {
            concurrent: limits::CORE_CONCURRENT_SUBAGENTS_MAX,
            per_run: Some(limits::CORE_SUBAGENTS_PER_RUN_MAX),
            max_turns: None,
        }
    );
    // The shipped file keeps nested delegation off, below the generated ceiling.
    assert_eq!(
        config.delegation(RoleClass::Subagent)?,
        DelegationLimits { concurrent: 0, per_run: None, max_turns: Some(limits::SUBAGENT_MAX_TURNS) }
    );
    Ok(())
}

#[test]
fn each_limit_key_overrides_within_bounds() -> Result<()> {
    let limits = |from: &str, to: &str| -> Result<Limits> { Ok(resolve(&shipped_with(from, to))?.limits()) };
    assert_eq!(limits("worker_slots = 8", "worker_slots = 3")?.worker_slots, 3);
    assert_eq!(limits("core_reserved_slots = 1", "core_reserved_slots = 2")?.core_reserved_slots, 2);
    assert_eq!(limits("monitor_reserved_slots = 1", "monitor_reserved_slots = 2")?.monitor_reserved_slots, 2);
    assert_eq!(limits("max_agent_depth = 4", "max_agent_depth = 2")?.max_agent_depth, 2);
    assert_eq!(limits("messages_per_turn = 8", "messages_per_turn = 1")?.messages_per_turn, 1);
    assert_eq!(limits("queued_messages_per_node = 32", "queued_messages_per_node = 3")?.queued_messages_per_node, 3);
    assert_eq!(limits("waiting_wakes_per_node = 8", "waiting_wakes_per_node = 2")?.waiting_wakes_per_node, 2);
    let core = |from: &str, to: &str| resolve(&shipped_with(from, to))?.delegation(RoleClass::Core);
    assert_eq!(core("max_concurrent_subagents = 4", "max_concurrent_subagents = 1")?.concurrent, 1);
    assert_eq!(core("max_subagents_per_run = 24", "max_subagents_per_run = 6")?.per_run, Some(6));
    let sub = |from: &str, to: &str| resolve(&shipped_with(from, to))?.delegation(RoleClass::Subagent);
    assert_eq!(sub("max_concurrent_subagents = 0", "max_concurrent_subagents = 2")?.concurrent, 2);
    assert_eq!(sub("max_turns = 12", "max_turns = 3")?.max_turns, Some(3));
    Ok(())
}

#[test]
fn a_value_outside_its_bounds_is_a_typed_config_error() {
    let cases: &[(&str, &str, &'static str)] = &[
        ("worker_slots = 8", "worker_slots = 9", "worker_slots"),
        ("worker_slots = 8", "worker_slots = 0", "worker_slots"),
        ("core_reserved_slots = 1", "core_reserved_slots = 8", "core_reserved_slots"),
        ("monitor_reserved_slots = 1", "monitor_reserved_slots = 7", "monitor_reserved_slots"),
        ("max_agent_depth = 4", "max_agent_depth = 5", "max_agent_depth"),
        ("messages_per_turn = 8", "messages_per_turn = 9", "messages_per_turn"),
        ("queued_messages_per_node = 32", "queued_messages_per_node = 33", "queued_messages_per_node"),
        ("waiting_wakes_per_node = 8", "waiting_wakes_per_node = 0", "waiting_wakes_per_node"),
        ("max_concurrent_subagents = 4", "max_concurrent_subagents = 5", "max_concurrent_subagents"),
        ("max_subagents_per_run = 24", "max_subagents_per_run = 25", "max_subagents_per_run"),
        ("max_concurrent_subagents = 0", "max_concurrent_subagents = 3", "max_concurrent_subagents"),
        ("max_turns = 12", "max_turns = 13", "max_turns"),
        ("max_turns = 12", "max_turns = 0", "max_turns"),
    ];
    for (from, to, key) in cases {
        let error = resolve(&shipped_with(from, to)).err().unwrap_or_else(|| panic!("{to} was accepted"));
        assert_eq!(refusal(&error), out_of_bounds(key), "{to}");
    }
}

#[test]
fn unknown_keys_are_refused_typed() {
    for (from, to) in [
        ("worker_slots = 8", "worker_slots = 8\nworker_slot = 2"),
        ("max_turns = 12", "max_turns = 12\nmax_turn = 2"),
        ("max_live_panels = 4", "max_live_panels = 4\nmax_panels = 2"),
    ] {
        let error = resolve(&shipped_with(from, to)).err().unwrap_or_else(|| panic!("{to} was accepted"));
        assert_eq!(refusal(&error), (RefusalCode::Domain(Code::TemperConfigInvalid), "temper_config_parses"));
    }
}

#[test]
fn a_workspace_key_left_out_takes_the_shipped_value() -> Result<()> {
    let config = resolve("[temper.limits]\nworker_slots = 4\n[temper.roles.core]\nmax_subagents_per_run = 2\n")?;
    assert_eq!(config.limits().worker_slots, 4);
    assert_eq!(config.limits().max_agent_depth, limits::AGENT_DEPTH_MAX);
    let core = config.delegation(RoleClass::Core)?;
    assert_eq!((core.concurrent, core.per_run), (limits::CORE_CONCURRENT_SUBAGENTS_MAX, Some(2)));
    Ok(())
}

/// Owner, 2026-12-11: turns have no step limit. A workspace file that still sets the retired
/// `turn_step_budget`, to any value, loads exactly as if it did not.
#[test]
fn a_retired_key_parses_and_changes_nothing() -> Result<()> {
    for value in ["2", "0", "100000", "\"ninety-six\""] {
        let config = resolve(&format!("[temper.limits]\nturn_step_budget = {value}\n"))?;
        assert_eq!(config.limits(), resolve(SHIPPED_POLICY)?.limits(), "turn_step_budget = {value}");
    }
    assert!(KEYS.contains(&("limits.turn_step_budget", KeyStatus::Retired)));
    Ok(())
}

#[test]
fn a_retired_subagent_step_budget_parses_and_changes_nothing() -> Result<()> {
    let shipped = resolve(SHIPPED_POLICY)?;
    for value in ["32", "0", "100000", "\"thirty-two\""] {
        let config = resolve(&format!("[temper.roles.core]\nsubagent_step_budget = {value}\n"))?;
        assert_eq!(config.roles.core, shipped.roles.core, "subagent_step_budget = {value}");
        assert_eq!(config.delegation(RoleClass::Core)?, shipped.delegation(RoleClass::Core)?);
    }
    assert!(KEYS.contains(&("roles.subagent_step_budget", KeyStatus::Retired)));
    Ok(())
}

#[test]
fn worker_limit_keeps_the_core_and_monitor_reserves() -> Result<()> {
    let default_limits = resolve(SHIPPED_POLICY)?.limits();
    assert_eq!(default_limits.worker_limit_for(SlotClass::Core), limits::WORKER_SLOTS);
    assert_eq!(
        default_limits.worker_limit_for(SlotClass::Monitor),
        limits::WORKER_SLOTS - limits::CORE_RESERVED_SLOTS
    );
    assert_eq!(
        default_limits.worker_limit_for(SlotClass::Worker),
        limits::WORKER_SLOTS - limits::CORE_RESERVED_SLOTS - limits::MONITOR_RESERVED_SLOTS
    );
    let limits = resolve(&shipped_with("core_reserved_slots = 1", "core_reserved_slots = 3"))?.limits();
    assert_eq!(limits.worker_limit(true), limits::WORKER_SLOTS);
    assert_eq!(limits.worker_limit_for(SlotClass::Monitor), limits::WORKER_SLOTS - 3);
    assert_eq!(limits.worker_limit(false), limits::WORKER_SLOTS - 3 - limits::MONITOR_RESERVED_SLOTS);
    // Negative control: core + monitor reserves may never consume every worker slot.
    let too_tight = shipped_with("worker_slots = 8", "worker_slots = 2");
    let err = resolve(&too_tight).err().unwrap_or_else(|| panic!("worker_slots=2 with 1+1 reserves accepted"));
    assert_eq!(refusal(&err), out_of_bounds("monitor_reserved_slots"));
    Ok(())
}

/// Every key the shipped file sets is in `KEYS`, with the status its own comment gives.
#[test]
fn every_shipped_key_has_the_status_its_comment_marks() -> Result<()> {
    let table: toml::Table = toml::from_str(SHIPPED_POLICY)?;
    let Some(temper) = table["temper"].as_table() else {
        anyhow::bail!("temper table");
    };
    let mut seen = Vec::new();
    let Some(limits) = temper["limits"].as_table() else {
        anyhow::bail!("limits");
    };
    for key in limits.keys() {
        seen.push(format!("limits.{key}"));
    }
    let Some(roles) = temper["roles"].as_table() else {
        anyhow::bail!("roles");
    };
    for role in roles.values() {
        let Some(role_table) = role.as_table() else {
            anyhow::bail!("role");
        };
        seen.extend(role_table.keys().map(|key| format!("roles.{key}")));
    }
    for key in &seen {
        assert!(KEYS.iter().any(|(known, _)| known == key), "{key} has no status");
    }
    for line in SHIPPED_POLICY.lines() {
        let Some((assignment, comment)) = line.split_once('#') else { continue };
        let Some((key, _)) = assignment.split_once('=') else { continue };
        let key = key.trim();
        let marked = match () {
            _ if comment.contains("(enforced") => KeyStatus::Enforced,
            _ if comment.contains("(planned)") => KeyStatus::Planned,
            _ => continue,
        };
        let status = KEYS
            .iter()
            .find(|(known, _)| known.rsplit('.').next() == Some(key))
            .map(|(_, status)| *status);
        assert_eq!(status, Some(marked), "{key}: {comment}");
    }
    Ok(())
}

#[test]
fn the_public_edition_ignores_side_agent_role_sections() -> Result<()> {
    let config = resolve(SHIPPED_POLICY)?;
    let beta: Vec<&str> = config.side_roles(Edition::Beta).map(|(name, _)| name).collect();
    assert!(!beta.is_empty(), "the shipped policy carries side-agent defaults");
    assert!(!beta.contains(&"core") && !beta.contains(&"subagent"));
    assert_eq!(config.side_roles(Edition::Public).count(), 0);
    Ok(())
}
