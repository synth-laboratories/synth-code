//! 07B follow-up: a replacing proposal resolves Core's parked call at once, as superseded.

use super::*;

fn owner_propose(journal: &Journal, effect: &str, content: &str) -> Result<()> {
    let request = serde_json::from_value(serde_json::json!({"version": 1, "run": RUN, "command": {
        "op": "propose", "cause": journal.cause, "action": "create", "before": null,
        "effect": effect, "name": "notes/new.txt", "content": content,
    }}))?;
    locked(&journal.db, |db| {
        crate::journal::apply_writer(db, request, &crate::surface::Feed::default())?;
        Ok(())
    })
}

#[tokio::test]
async fn a_replacing_proposal_resolves_the_parked_call_as_superseded() -> Result<()> {
    let journal = journal("superseded")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    drop(crate::effect_delivery::supersede::take_wakes());
    owner_propose(&journal, "owner-broader", "hello, and more")?;

    let superseded = serde_json::json!({"status": "superseded", "replaced_by": "owner-broader"}).to_string();
    assert_eq!(call_state(&journal, &effect_ids[0])?, ("settled".to_owned(), Some(superseded)));
    assert_eq!(effect_phase(&journal, &effect_ids[0])?, "superseded");
    // The tool row says replaced, not denied, and so does the reattach history block (qha31).
    let (finished, block): (String, String) = locked(&journal.db, |db| Ok(db.query_row(
        "SELECT e.payload,(SELECT b.block FROM history_blocks b WHERE b.run=e.run
            AND b.identity='tool:'||?2||':c1' ORDER BY b.seq DESC LIMIT 1)
         FROM events e WHERE e.run=?1 AND e.kind='tool.finished' AND json_extract(e.payload,'$.tool_id')='c1'",
        [RUN, TURN], |row| Ok((row.get(0)?, row.get(1)?)),
    )?))?;
    let finished: serde_json::Value = serde_json::from_str(&finished)?;
    assert_eq!(finished["outcome"], "superseded");
    assert_eq!(finished["replaced_by"], "owner-broader");
    assert_eq!(finished["path"], "notes/new.txt");
    let block: serde_json::Value = serde_json::from_str(&block)?;
    assert_eq!(block["finish"]["outcome"], "superseded");
    assert_eq!(block["finish"]["replaced_by"], "owner-broader");
    assert_eq!(effect_phase(&journal, "owner-broader")?, "proposed");
    let wakes = crate::effect_delivery::supersede::take_wakes();
    assert_eq!(wakes.len(), 1, "the parked turn is woken after the proposal commits");
    assert_eq!((wakes[0].run.as_str(), wakes[0].turn.as_str()), (RUN, TURN));
    // The old card cannot be approved; the replacement can.
    let digest = effect_digest(&journal, &effect_ids[0])?;
    assert!(approve(&journal, &effect_ids[0], &digest).is_err());
    approve(&journal, "owner-broader", &effect_digest(&journal, "owner-broader")?)?;
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert!(adapter.requests[1].contains(r#"\"status\":\"superseded\""#), "{}", adapter.requests[1]);
    Ok(())
}
