//! 10B: an approved extension read whose access the owner revokes ends Core's call at once.

use super::*;

pub(crate) const PACKAGE: &str = "invoice-reconcile";

/// Recast the parked create card as an approved-pending extension read of `PACKAGE`, keeping its
/// digest and operation consistent the way `propose` derives them.
pub(crate) fn as_plugin_read(db: &Connection, run: &str, effect: &str) -> Result<()> {
    let (name, origin): (String, i64) = db.query_row(
        "SELECT e.name,d.origin_seq FROM effects e JOIN effect_delivery d USING(run,id) WHERE e.run=?1 AND e.id=?2",
        [run, effect], |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let body = serde_json::json!({"binding": {"package": PACKAGE, "read_scope": ["invoices.csv"]}}).to_string();
    let action = crate::files::Action::PluginRead;
    let digest = crate::effect_delivery::intent_digest(&action, &name, &body, None)?;
    let operation = engine_core::effect_delivery::operation_id(
        &engine_core::lifecycle::EntityId(run.to_owned()), u64::try_from(origin)?, 0,
        &serde_json::to_vec(&(effect, &digest))?,
    );
    db.execute("UPDATE effects SET body=?3,digest=?4 WHERE run=?1 AND id=?2", rusqlite::params![run, effect, body, digest])?;
    db.execute("UPDATE file_actions SET action=?3 WHERE run=?1 AND id=?2",
        rusqlite::params![run, effect, serde_json::to_string(&action)?])?;
    db.execute("UPDATE effect_delivery SET operation=?3 WHERE run=?1 AND id=?2", rusqlite::params![run, effect, operation.0])?;
    Ok(())
}

fn count(journal: &Journal, kind: &str) -> Result<i64> {
    locked(&journal.db, |db| Ok(db.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind=?2", [RUN, kind], |row| row.get(0))?))
}

#[tokio::test]
async fn revoking_an_approved_read_refuses_cores_call_without_any_apply() -> Result<()> {
    revoke_path(true).await
}

/// 10B (qna43): a read the owner never decided ends the same way, in the same terminal state.
#[tokio::test]
async fn revoking_a_proposed_read_closes_it_like_an_approved_one() -> Result<()> {
    revoke_path(false).await
}

async fn revoke_path(approved: bool) -> Result<()> {
    let journal = journal(if approved { "revoked-approved-read" } else { "revoked-proposed-read" })?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    std::fs::write("invoices.csv", "private-invoice-180")?;
    let read = r#"{"call_id":"prior","name":"read_file","arguments":"{\"path\":\"invoices.csv\"}"}"#;
    let mut adapter = FakeAdapter { script: vec![read, CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert!(adapter.requests[1].contains("private-invoice-180"));
    let effect = effect_ids[0].as_str();
    locked(&journal.db, |db| as_plugin_read(db, RUN, effect))?;
    let digest = effect_digest(&journal, effect)?;
    if approved {
        approve(&journal, effect, &digest)?;
    }

    let request = serde_json::from_value(serde_json::json!({"version": 2, "run": RUN,
        "command": {"op": "plugin.access.revoked", "package": PACKAGE}}))?;
    locked(&journal.db, |db| crate::journal::apply_writer(db, request, &crate::surface::Feed::default()).map(drop))?;

    // No apply happened, yet Core's call has its answer.
    let refused = serde_json::json!({"status": "refused", "code": "plugin_grant_revoked"});
    let (state, output) = call_state(&journal, effect)?;
    assert_eq!(state, "settled");
    assert_eq!(serde_json::from_str::<serde_json::Value>(&output.unwrap_or_default())?, refused);
    let operation: String = locked(&journal.db, |db| Ok(db.query_row(
        "SELECT operation FROM effect_delivery WHERE run=?1 AND id=?2", [RUN, effect], |row| row.get(0))?))?;
    let link: String = locked(&journal.db, |db| Ok(db.query_row(
        "SELECT json_extract(payload,'$.operation') FROM events WHERE run=?1 AND kind='effect.invalidated'", [RUN], |row| row.get(0))?))?;
    assert_eq!(link, operation, "the invalidation lost the original operation id");
    let (phase, change): (String, String) = locked(&journal.db, |db| Ok(db.query_row(
        "SELECT e.phase,json_extract(v.payload,'$.change') FROM effects e JOIN events v
           ON v.run=e.run AND v.kind='effect.invalidated' AND json_extract(v.payload,'$.effect')=e.id
         WHERE e.run=?1 AND e.id=?2", [RUN, effect], |row| Ok((row.get(0)?, row.get(1)?)))?))?;
    assert_eq!((phase.as_str(), change.as_str()), ("denied", "invalidate"), "the store disagrees with the journal");
    assert_eq!(count(&journal, "effect.denied")?, 0, "a revoke read as the owner's denial");
    // A later decision is refused by the same check as a later apply.
    let decided = approve(&journal, effect, &digest).err().map(|error| format!("{error:#}")).unwrap_or_default();
    assert!(decided.contains("plugin_grant_revoked"), "{decided}");

    // A later apply is a typed refusal with the same code; it claims, reads and settles nothing.
    let settled_before = count(&journal, "tool.settled")?;
    let error = execute(&journal, effect).err().map(|error| format!("{error:#}")).unwrap_or_default();
    assert!(error.contains("plugin_grant_revoked"), "{error}");
    assert!(execute(&journal, effect).is_err());
    assert_eq!((count(&journal, "effect.claimed")?, count(&journal, "effect.dispatching")?), (0, 0));
    assert_eq!(count(&journal, "tool.settled")?, settled_before, "a later apply settled the call twice");
    assert!(!std::path::Path::new("notes/new.txt").exists());
    // A refusal alone used to send the next step, which could disclose an earlier read.
    for _ in 0..2 {
        let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
        assert!(matches!(outcome, StepLoopOutcome::Cancelled { .. }));
        assert_eq!(adapter.requests.len(), 2, "revoked turn sent a continuation");
    }
    assert_eq!(count(&journal, "message.completed")?, 0);
    locked(&journal.db, |db| {
        assert_eq!(crate::plugin_revocation::turn_revoked(db, RUN, TURN)?.as_deref(), Some(PACKAGE));
        assert_eq!(crate::plugin_revocation::turn_revoked(db, RUN, "other-turn")?, None);
        assert_eq!(crate::plugin_revocation::turn_revoked(db, "other-run", TURN)?, None);
        Ok(())
    })?;
    Ok(())
}
