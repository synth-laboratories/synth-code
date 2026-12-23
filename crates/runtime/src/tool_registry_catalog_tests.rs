//! The shipped default agents against the live tool catalog (SYN-6424, SYN-6425).
//!
//! SYN-6428 owns `panel_update` (Visualizer entry); `panel_badge` names a tool no lane owns.
use anyhow::{Context, Result};

#[expect(
    clippy::disallowed_types,
    reason = "tests read tool replies and fixtures at the JSON wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "catalog-defaults-run";

fn configure_defaults(entries: Vec<crate::profile_agents::AgentEntry>) -> Result<()> {
    let dir = std::env::temp_dir().join(format!(
        "catalog-defaults-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let result = (|| {
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
        tx.commit()?;
        let mut profile: crate::profiles::Profile = serde_json::from_str(
            r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#,
        )?;
        profile.agents = Some(entries);
        profile.subagents = Some(crate::profiles::PackSwitch::On);
        crate::profiles::configure(&mut db, RUN, profile, None).map(|_| ())
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result
}

#[test]
fn shipped_default_agents_pass_configure() -> Result<()> {
    // Guard: `profiles::configure` refuses an entry naming a tool outside the catalog.
    configure_defaults(crate::profile_agents::defaults()?)?;
    let mut stale = crate::profile_agents::defaults()?;
    stale[2].tools.push("panel_badge".into());
    let refusal = configure_defaults(stale)
        .err()
        .context("an unowned tool is refused")?;
    assert!(
        format!("{refusal:#}").contains("panel_badge"),
        "{refusal:#}"
    );
    Ok(())
}

#[test]
fn wake_and_monitor_tools_are_in_the_catalog_with_valid_schemas() -> Result<()> {
    let names: Vec<&str> = super::catalog_names().collect();
    for tool in ["schedule_wake", "cancel_wake"] {
        assert!(names.contains(&tool), "{tool} missing from catalog");
    }
    for tool in crate::agent_tools::LANE_TOOLS {
        let schema: WireJson = serde_json::from_str(tool.parameters)?;
        assert_eq!(schema["additionalProperties"], false, "{}", tool.name);
    }
    Ok(())
}

#[test]
fn probe_tool_description_states_limits_and_points_to_command_run() {
    let description = crate::monitors::tools::CREATE.description;
    for needle in [
        "never build, run benchmarks or write files",
        "read-only and offline",
        "PATH=/usr/bin:/bin",
        "only /dev/null",
        "The first failure and any quarantine wake the owner",
        "Use command_run",
    ] {
        assert!(
            description.contains(needle),
            "missing {needle:?}: {description}"
        );
    }
    assert!(description.contains(&format!(
        "at most {} seconds", engine_core::limits::PROBE_TIMEOUT_SECONDS
    )));
}
