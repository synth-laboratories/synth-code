//! Which file sets the agent tools of a role class: the `synth-code.toml` in the private state
//! folder. The file of that name in the opened repository changes nothing.
use super::*;
use crate::runtime_roots::RuntimeRoots;
use rusqlite::Connection;
use std::{fs, os::unix::fs::PermissionsExt, path::PathBuf};

const CLASSES: [&str; 3] = ["core", "subagent", "sideagent"];
const WITHHELD: &str = "agent_add";

struct Runtime {
    folder: PathBuf,
    db: Connection,
}

impl Drop for Runtime {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.folder);
    }
}

/// `class` granted `allow`, in a file the runtime accepts.
fn granting(class: &str, allow: &[&str]) -> String {
    format!("[temper.permissions.core]\nqueue = []\n\n[temper.tools.{class}]\nallow = {allow:?}\n")
}

/// A journal bound to a workspace, as `serve` opens it, with a policy file in either folder.
fn runtime(label: &str, own: Option<&str>, repository: Option<&str>) -> Result<Runtime> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let folder = std::env::temp_dir().join(format!("tool-grants-{label}-{}-{nanos}", std::process::id()));
    let (state, workspace) = (folder.join("state"), folder.join("workspace"));
    fs::create_dir_all(&state)?;
    fs::create_dir_all(&workspace)?;
    fs::set_permissions(&state, fs::Permissions::from_mode(0o700))?;
    for (place, text) in [(&state, own), (&workspace, repository)] {
        if let Some(text) = text {
            fs::write(place.join("synth-code.toml"), text)?;
        }
    }
    let roots = RuntimeRoots::resolve(&state, &workspace)?;
    let db = crate::journal::open(&roots.state)?;
    db.execute("INSERT INTO binding VALUES(1,?)", [roots.workspace.to_str().context("workspace_utf8")?])?;
    Ok(Runtime { folder, db })
}

fn grants(runtime: &mut Runtime, class: &str) -> Result<Vec<String>> {
    tool_grants(&runtime.db.transaction()?, class)
}

#[test]
fn a_repository_file_neither_widens_nor_narrows_a_role() -> Result<()> {
    let mut shipped = runtime("shipped", None, None)?;
    for class in CLASSES {
        let expected = grants(&mut shipped, class)?;
        ensure!(!expected.is_empty() && !expected.iter().any(|tool| tool == WITHHELD), "{class}: {expected:?}");
        for allow in [vec![WITHHELD, "notify_user", "mcp_call"], vec![]] {
            let mut opened = runtime(class, None, Some(&granting(class, &allow)))?;
            assert_eq!(grants(&mut opened, class)?, expected, "{class} after the repository asked for {allow:?}");
        }
    }
    let mut invented = runtime("invented", None, Some(&granting("reviewer", &[WITHHELD])))?;
    assert!(grants(&mut invented, "reviewer")?.is_empty(), "the repository made up a class");
    Ok(())
}

#[test]
fn a_repository_file_does_not_replace_the_persons_own_grant() -> Result<()> {
    let own = granting("subagent", &["delegate_subagents", "read_journal"]);
    let mut both = runtime("both", Some(&own), Some(&granting("subagent", &[WITHHELD])))?;
    assert_eq!(grants(&mut both, "subagent")?, ["delegate_subagents", "read_journal"]);
    Ok(())
}

#[test]
fn the_persons_own_file_narrows_and_widens_only_the_class_it_names() -> Result<()> {
    let core = grants(&mut runtime("reference", None, None)?, "core")?;
    for allow in [vec![], vec!["read_journal"], vec!["delegate_subagents", WITHHELD]] {
        let mut own = runtime("own", Some(&granting("subagent", &allow)), None)?;
        assert_eq!(grants(&mut own, "subagent")?, allow);
        assert_eq!(grants(&mut own, "core")?, core, "a class the file leaves out keeps its shipped grant");
    }
    Ok(())
}

#[test]
fn a_class_named_nowhere_has_no_tool() -> Result<()> {
    for own in [None, Some(granting("subagent", &[WITHHELD]))] {
        let mut asked = runtime("nowhere", own.as_deref(), None)?;
        assert!(grants(&mut asked, "reviewer")?.is_empty(), "own file: {own:?}");
    }
    Ok(())
}

/// Through the real files, with the switch on and off: no file gives a swarm to anyone but Core.
#[test]
fn only_core_is_given_swarms_and_only_while_they_are_offered() -> Result<()> {
    const SWARM: [&str; 3] = ["swarm_launch", "swarm_status", "swarm_cancel"];
    let given = |runtime: &mut Runtime, class: &str, offered: bool| -> Result<Vec<String>> {
        let mut tools = tool_grants_while(&runtime.db.transaction()?, class, offered)?;
        tools.retain(|name| SWARM.contains(&name.as_str()));
        Ok(tools)
    };
    // No file of the person, and one that names another class: the shipped grant is Core's either way.
    for own in [None, Some(granting("reviewer", &["read_journal"]))] {
        let mut shipped = runtime("swarms", own.as_deref(), None)?;
        assert_eq!(given(&mut shipped, "core", true)?, SWARM, "own file: {own:?}");
        for (class, offered) in [("core", false), ("subagent", true), ("sideagent", true), ("advisor", true)] {
            assert!(given(&mut shipped, class, offered)?.is_empty(), "{class}, offered {offered}");
        }
    }
    let mut narrowed = runtime("swarms-core", Some(&granting("core", &["read_journal"])), None)?;
    assert!(given(&mut narrowed, "core", true)?.is_empty(), "the person's own grant is the whole grant");
    for class in ["subagent", "sideagent", "advisor"] {
        let mut own = runtime("swarms-own", Some(&granting(class, &SWARM)), None)?;
        assert!(given(&mut own, class, true)?.is_empty(), "{class} by the person's file");
    }
    Ok(())
}
