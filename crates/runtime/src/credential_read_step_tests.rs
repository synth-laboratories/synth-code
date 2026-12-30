//! One credential file, once: who may ask for it, and that one yes gives one read.
use super::*;
use anyhow::Context as _;

const SECRET: &str = "MADE_UP=marker-7c2\n";

fn read_call(id: &str, path: &str) -> &'static str {
    let arguments = serde_json::json!({ "path": path }).to_string();
    let call = serde_json::json!({ "call_id": id, "name": "read_file", "arguments": arguments }).to_string();
    Box::leak(call.into_boxed_str())
}

fn user() -> Result<Box<RawValue>> {
    Ok(RawValue::from_string(r#"{"type":"message","role":"user","content":"read it"}"#.to_owned())?)
}

/// A project with a made-up `.env`, and a link in it to that file: the reader refuses links of the project.
fn project(journal: &Journal) -> Result<Workspace> {
    let workspace = bind_workspace(journal)?;
    std::fs::write(".env", SECRET)?;
    std::os::unix::fs::symlink(".env", "notes/plain.txt")?;
    Ok(workspace)
}

fn deny(journal: &Journal, effect: &str) -> Result<()> {
    let digest = effect_digest(journal, effect)?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, effect, &digest)?;
        tx.commit()?;
        Ok(())
    })
}

fn proposals(journal: &Journal) -> Result<i64> {
    locked(&journal.db, |db| {
        Ok(db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='effect.proposed'", [RUN], |row| row.get(0))?)
    })
}

#[tokio::test]
async fn one_yes_gives_core_one_read_and_the_next_read_asks_again() -> Result<()> {
    // By its own path, and by a link outside the project with a harmless name.
    for path in ["workspace/.env", "linked.txt"] {
        let journal = journal("credential-once")?;
        let _workspace = project(&journal)?;
        std::os::unix::fs::symlink("workspace/.env", "../linked.txt")?;
        let absolute = journal.dir.join(path).display().to_string();
        let user = user()?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut adapter =
            FakeAdapter { script: vec![read_call("c1", &absolute), read_call("c2", &absolute)], requests: Vec::new() };
        let spec = turn(&journal, &user);
        let first = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)
            .with_context(|| format!("{path}: first read: {:?}", adapter.requests))?;
        assert_eq!(first.len(), 1);
        let body: String = locked(&journal.db, |db| {
            Ok(db.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, &first[0]], |row| row.get(0))?)
        })?;
        assert!(body.contains(r#""credential":"DotEnv""#) && body.contains("/.env\""), "the card names the real file: {body}");
        assert!(
            body.contains(r#""sent_to":{"provider":"inkling-2-mini","model":"inkling-2-mini"}"#),
            "the card names who gets the text: {body}"
        );
        assert!(!body.contains("marker-7c2"), "the card holds no content");
        approve(&journal, &first[0], &effect_digest(&journal, &first[0])?)?;
        execute(&journal, &first[0])?;
        let second = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)
            .with_context(|| format!("{path}: second read: {:?}", adapter.requests))?;
        assert!(adapter.requests[1].contains("marker-7c2"), "{}", adapter.requests[1]);
        assert_eq!(second.len(), 1);
        assert_ne!(first, second, "the first yes is used up");
        let shown: i64 = locked(&journal.db, |db| {
            Ok(db.query_row("SELECT count(*) FROM events WHERE payload LIKE '%marker-7c2%'", [], |row| row.get(0))?)
        })?;
        assert_eq!(shown, 0, "no journal event a side agent can read holds the content");
    }
    Ok(())
}

#[tokio::test]
async fn a_file_that_changed_after_the_yes_is_not_read() -> Result<()> {
    let journal = journal("credential-changed")?;
    let _workspace = project(&journal)?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![read_call("c1", ".env")], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?.remove(0);
    approve(&journal, &effect, &effect_digest(&journal, &effect)?)?;
    std::fs::write(".env", "OTHER=marker-7c2\n")?;
    assert!(execute(&journal, &effect).is_err());
    let (_, output) = call_state(&journal, &effect)?;
    assert!(output.is_some_and(|out| out.contains("target_revision_conflict") && !out.contains("marker-7c2")));
    Ok(())
}

#[tokio::test]
async fn after_a_no_the_same_file_is_refused_without_a_card() -> Result<()> {
    let journal = journal("credential-denied")?;
    let _workspace = project(&journal)?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter =
        FakeAdapter { script: vec![read_call("c1", ".env"), read_call("c2", "notes/plain.txt"), read_call("c3", ".env")], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?.remove(0);
    deny(&journal, &effect)?;
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(proposals(&journal)?, 1);
    assert!(adapter.requests.iter().all(|request| !request.contains("marker-7c2")));
    Ok(())
}

/// A YOLO turn has standing approval for writes. It never had credential files, and an owner who is
/// away is not left with a turn that waits.
#[tokio::test]
async fn a_yolo_turn_gets_the_refusal_and_no_card() -> Result<()> {
    let journal = journal("credential-yolo")?;
    let _workspace = project(&journal)?;
    let reservation = append_reserved(&journal, "core", true)?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![read_call("c1", ".env")], requests: Vec::new() };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(proposals(&journal)?, 0);
    assert!(adapter.requests[1].contains("credential_file_refused"));
    assert!(!adapter.requests[1].contains("marker-7c2"));
    Ok(())
}

/// YOLO switched on while a card waits: the policy does not answer it.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn the_yolo_policy_never_answers_a_credential_card() -> Result<()> {
    let journal = journal("credential-yolo-late")?;
    let _workspace = project(&journal)?;
    let user = user()?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![read_call("c1", ".env")], requests: Vec::new() };
    let effect = parked(drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?)?.remove(0);
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::approve_yolo(&tx, RUN, &effect)?;
        tx.commit()?;
        Ok(())
    })?;
    assert_eq!(effect_phase(&journal, &effect)?, "proposed");
    Ok(())
}

/// A permission goes up, never down: neither a side agent nor a subagent asks for a credential file.
#[tokio::test]
async fn side_agents_and_subagents_get_the_refusal_and_no_card() -> Result<()> {
    for (label, actor, role) in [("credential-side", "side", StepRole::Side), ("credential-worker", "worker", StepRole::Delegate)] {
        let journal = journal(label)?;
        std::fs::write(journal.dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant(r#""read_file""#)?)?;
        let _workspace = project(&journal)?;
        locked(&journal.db, |db| seed_agents(db, manager_as_side(Some(&["read_file"]))?))?;
        if role == StepRole::Delegate {
            locked(&journal.db, |db| {
                crate::topology::spawn(db, RUN, actor, "core", crate::topology::NodeKind::Subagent, "work")?;
                Ok(())
            })?;
        }
        let user = user()?;
        let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        let mut adapter = FakeAdapter { script: vec![read_call("c1", ".env")], requests: Vec::new() };
        let spec = StepTurn { actor, role, ..turn(&journal, &user) };
        let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
        assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "{label}");
        assert_eq!(proposals(&journal)?, 0, "{label}");
        assert!(adapter.requests[1].contains("credential_file_refused"), "{label}: {}", adapter.requests[1]);
        assert!(!adapter.requests[1].contains("marker-7c2"), "{label}");
    }
    Ok(())
}
