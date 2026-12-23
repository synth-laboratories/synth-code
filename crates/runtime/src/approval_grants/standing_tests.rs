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
        (Action::ScriptLaunch, Standing::LeavesDevice),
        (Action::McpCall, Standing::LeavesDevice),
        (Action::EnablePack, Standing::ChangesAuthority),
        (Action::AgentProfile, Standing::ChangesAuthority),
        (Action::MemoryAdopt, Standing::ChangesAuthority),
        (Action::Automation, Standing::ChangesAuthority),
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
    assert_eq!(command(push, "[]", "on").by_kind()?, Standing::LeavesDevice);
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
