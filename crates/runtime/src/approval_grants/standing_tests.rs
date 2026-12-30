//! SUB-583: which stored cards a standing approval may decide.

use super::*;

fn card(action: Action, name: &str, body: &str) -> Card {
    Card { action, name: name.into(), body: body.into() }
}

fn command(command: &str, writes: &str, network: &str) -> Card {
    card(
        Action::CommandRun,
        "command.json",
        &format!(r#"{{"tool":"run_command","command":{command},"cwd":".","timeout_seconds":60,"writes":{writes},"network":"{network}"}}"#),
    )
}

#[test]
fn a_card_that_spends_leaves_the_device_or_changes_authority_is_the_owners() -> Result<()> {
    for (action, standing) in [
        (Action::HillclimbLaunch, Standing::Spends),
        (Action::SwarmLaunch, Standing::Spends),
        (Action::BoxAgentLaunch, Standing::UsesKey),
        (Action::ScriptLaunch, Standing::LeavesDevice),
        (Action::OutsideWrite, Standing::LeavesDevice),
        (Action::EnablePack, Standing::ChangesAuthority),
        (Action::AgentProfile, Standing::ChangesAuthority),
        (Action::MemoryAdopt, Standing::ChangesAuthority),
        (Action::Automation, Standing::ChangesAuthority),
        (Action::ExpandCapacity, Standing::ChangesAuthority),
        (Action::SecurityChange, Standing::ChangesAuthority),
        (Action::PluginRead, Standing::ExactContent),
        (Action::WorkspaceCompare, Standing::ExactContent),
        (Action::ReadExternal, Standing::ExactContent),
        (Action::CountBytes, Standing::ExactContent),
        (Action::MonitorProbe, Standing::Allowed),
        (Action::GlyphMount, Standing::Allowed),
        (Action::WorkspaceEvaluate, Standing::Allowed),
    ] {
        let label = format!("{action:?}");
        assert_eq!(card(action, "card", "{}").by_kind()?, standing, "{label}");
    }
    Ok(())
}

#[test]
fn only_a_readable_free_call_can_be_classed_as_leaving_the_device() -> Result<()> {
    let free = r#"{"server":"linear","identity":"local","tool":"save_issue","arguments":{},
        "summary":{"kind":"mcp_call","server":"linear","tool":"save_issue","arguments":"{}"},
        "catalog_digest":"cat-d1","role":"core","workspace":"/w"}"#;
    assert_eq!(card(Action::McpCall, "card", free).by_kind()?, Standing::LeavesDevice);
    for unreadable in ["{", "{}", "null"] {
        assert_eq!(card(Action::McpCall, "card", unreadable).by_kind()?, Standing::Spends);
    }
    Ok(())
}

#[test]
fn a_credential_file_is_the_owners_whoever_writes_it() -> Result<()> {
    assert_eq!(card(Action::Create, "notes.md", "x").by_kind()?, Standing::Allowed);
    assert_eq!(card(Action::Create, "certs/server.key", "x").by_kind()?, Standing::Credential);
    assert_eq!(card(Action::Replace, "id_ed25519", "x").by_kind()?, Standing::Credential);
    let argv = r#"{"argv":["make"]}"#;
    assert_eq!(command(argv, r#"["out"]"#, "off").by_kind()?, Standing::Allowed);
    assert_eq!(command(argv, r#"["out","app/.env"]"#, "off").by_kind()?, Standing::Credential);
    Ok(())
}

#[test]
fn a_write_to_synth_code_settings_or_a_hook_is_the_owners() -> Result<()> {
    for path in ["synth-code.toml", ".synth-code/profile.json", ".git/hooks/pre-commit", ".git/config"] {
        assert_eq!(card(Action::Create, path, "x").by_kind()?, Standing::ChangesAuthority, "{path}");
        assert_eq!(card(Action::Replace, path, "x").by_kind()?, Standing::ChangesAuthority, "{path}");
        let argv = r#"{"argv":["make"]}"#;
        assert_eq!(command(argv, &format!(r#"["out","{path}"]"#), "off").by_kind()?, Standing::ChangesAuthority, "{path}");
    }
    Ok(())
}

#[test]
fn a_command_with_the_network_on_is_the_owners() -> Result<()> {
    let push = r#"{"argv":["git","push"]}"#;
    for network in ["on", "listed"] {
        assert_eq!(command(push, "[]", network).by_kind()?, Standing::LeavesDevice, "{network}");
    }
    Ok(())
}

#[test]
fn a_command_that_uses_a_key_is_the_owners() -> Result<()> {
    let body = r#"{"command":{"argv":["true"]},"writes":[],"network":"off","keys":["openai.ask"]}"#;
    assert_eq!(card(Action::CommandRun, "c.json", body).by_kind()?, Standing::UsesKey);
    assert!(!crate::command_run::is_read_only(body)?);
    Ok(())
}

#[test]
fn a_refused_target_is_the_same_file_or_command_not_the_same_bytes() -> Result<()> {
    assert_eq!(card(Action::Create, "a.txt", "x").target()?, card(Action::Replace, "a.txt", "y").target()?);
    assert_ne!(card(Action::Create, "a.txt", "x").target()?, card(Action::Create, "b.txt", "x").target()?);
    let make = r#"{"argv":["make"]}"#;
    assert_eq!(command(make, "[]", "off").target()?, command(make, r#"["out"]"#, "off").target()?);
    assert_ne!(command(make, "[]", "off").target()?, command(r#"{"argv":["make","all"]}"#, "[]", "off").target()?);
    Ok(())
}
