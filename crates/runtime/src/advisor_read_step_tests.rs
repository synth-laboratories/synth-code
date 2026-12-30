//! Advisor reads files of the opened folder, and only that: what its shipped entry and the shipped
//! policy let through, and what a path, a link or another tool cannot reach.
use super::*;

const PLAIN: &str = "seed 7: 0.41\n";
const SECRET: &str = "MADE_UP=marker-9d4\n";
const OUTSIDE: &str = "marker-outside\n";

fn call(id: &str, name: &str, arguments: &str) -> String {
    serde_json::json!({ "call_id": id, "name": name, "arguments": arguments }).to_string()
}

/// The tools offered to `actor` under `policy`, and the output of each of `calls`, in order.
async fn step_of(label: &str, actor: &str, policy: Option<&str>, calls: &[(&str, &str)]) -> Result<(Vec<String>, Vec<String>)> {
    let journal = journal(label)?;
    if let Some(policy) = policy {
        std::fs::write(journal.dir.join("synth-code.toml"), policy)?;
    }
    let _workspace = bind_workspace(&journal)?;
    let above = std::env::current_dir()?.join("..");
    std::fs::write(above.join("above.md"), OUTSIDE)?;
    std::fs::create_dir_all(above.join("other"))?;
    std::fs::write(above.join("other/result.md"), OUTSIDE)?;
    std::fs::write("notes/result.md", PLAIN)?;
    std::fs::write(".env", SECRET)?;
    std::os::unix::fs::symlink("../../above.md", "notes/linked.md")?;
    std::os::unix::fs::symlink("../other", "folder")?;
    std::os::unix::fs::symlink("../.env", "notes/plain.md")?;
    locked(&journal.db, |db| seed_agents(db, crate::profile_agents::defaults()?))?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"is it better?"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let script: Vec<String> = calls.iter().enumerate().map(|(at, (name, args))| call(&format!("c{at:02}"), name, args)).collect();
    let mut adapter = FakeAdapter { script: vec![Box::leak(script.join(",").into_boxed_str())], requests: Vec::new() };
    let spec = StepTurn { actor, role: StepRole::Side, instructions: StepRole::Side.instructions(), ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "{label}: no call waits for a yes");
    let offered: OfferedSide = serde_json::from_str(&adapter.requests[0])?;
    let outputs = locked(&journal.db, |db| {
        let mut statement = db.prepare("SELECT output FROM turn_step_calls WHERE run=? ORDER BY call_id")?;
        let rows = statement.query_map([RUN], |row| row.get::<_, Option<String>>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows.into_iter().map(Option::unwrap_or_default).collect::<Vec<_>>())
    })?;
    assert!(!std::path::Path::new("notes/new.md").exists(), "{label} wrote a file");
    assert_eq!(std::fs::read_to_string("notes/result.md")?, PLAIN, "{label} changed a file");
    Ok((offered.tools.into_iter().map(|tool| tool.name).collect(), outputs))
}

#[tokio::test]
async fn advisor_reads_a_file_of_the_folder_and_nothing_else() -> Result<()> {
    let refused = [
        ("read_file", r#"{"path":"../above.md"}"#),
        ("read_file", r#"{"path":"notes/../../above.md"}"#),
        ("read_file", r#"{"path":"notes/linked.md"}"#),
        ("read_file", r#"{"path":"folder/result.md"}"#),
        ("read_file", r#"{"path":"/etc/hosts"}"#),
        ("read_file", r#"{"path":".env"}"#),
        ("read_file", r#"{"path":"notes/plain.md"}"#),
        ("count_bytes", r#"{"path":".env"}"#),
        ("create_file", r#"{"path":"notes/new.md","content":"x"}"#),
        ("replace_file", r#"{"path":"notes/result.md","content":"x","before":"0"}"#),
        ("command_run", r#"{"argv":["cat",".env"]}"#),
        ("delegate_subagents", r#"{"tasks":[]}"#),
    ];
    let mut calls = vec![("read_file", r#"{"path":"notes/result.md"}"#), ("count_bytes", r#"{"path":"notes/result.md"}"#)];
    calls.extend(refused);
    let (offered, outputs) = step_of("advisor-reads", "advisor", None, &calls).await?;
    for tool in ["read_file", "count_bytes"] {
        assert!(offered.iter().any(|name| name == tool), "{tool} is not offered: {offered:?}");
    }
    for tool in ["create_file", "replace_file", "command_run", "delegate_subagents", "script_launch", "mcp_call"] {
        assert!(!offered.iter().any(|name| name == tool), "{tool} is offered");
    }
    assert!(outputs[0].contains("0.41"), "{}", outputs[0]);
    assert!(outputs[1].contains(r#""status":"complete""#) || outputs[1].contains("13"), "{}", outputs[1]);
    assert_eq!(outputs.len(), calls.len());
    for ((name, arguments), output) in refused.iter().zip(&outputs[2..]) {
        assert!(output.contains(r#""status":"refused""#), "{name} {arguments}: {output}");
        assert!(!output.contains("marker-"), "{name} {arguments}: {output}");
    }
    Ok(())
}

/// The entries of Manager and Visualizer list the same two tools; the grant is Advisor's alone.
#[tokio::test]
async fn manager_and_visualizer_still_open_no_file() -> Result<()> {
    for actor in ["manager", "visualizer"] {
        let (offered, outputs) = step_of(&format!("{actor}-reads-not"), actor, None, &[("read_file", r#"{"path":"notes/result.md"}"#)]).await?;
        assert!(!offered.iter().any(|name| name == "read_file" || name == "count_bytes"), "{actor}: {offered:?}");
        assert!(outputs[0].contains("tool_unavailable") && !outputs[0].contains("0.41"), "{actor}: {}", outputs[0]);
    }
    Ok(())
}

/// A person's own policy that names the class is the whole list, and an agent's own grant opens files only.
#[tokio::test]
async fn the_persons_policy_narrows_advisor_and_its_own_grant_gives_no_other_tool() -> Result<()> {
    let read = [("read_file", r#"{"path":"notes/result.md"}"#), ("create_file", r#"{"path":"notes/new.md","content":"x"}"#)];
    let head = "[temper.permissions.core]\nqueue = []\n";
    let narrowed = format!("{head}[temper.tools.sideagent]\nallow = [\"notify_user\"]\n");
    let (offered, outputs) = step_of("advisor-narrowed", "advisor", Some(&narrowed), &read).await?;
    assert_eq!(offered, ["notify_user"]);
    assert!(outputs.iter().all(|output| output.contains("tool_unavailable")), "{outputs:?}");
    let widened = format!("{narrowed}[temper.tools.advisor]\nallow = [\"read_file\", \"create_file\", \"queue_to\"]\n");
    let (mut offered, outputs) = step_of("advisor-widened", "advisor", Some(&widened), &read).await?;
    offered.sort();
    assert_eq!(offered, ["notify_user", "read_file"]);
    assert!(outputs[0].contains("0.41") && outputs[1].contains("tool_unavailable"), "{outputs:?}");
    Ok(())
}
