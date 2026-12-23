use super::{AppliedEdit, RestoreRefusal, plan, sha256_hex};
use crate::domain_refusal::DomainRefusalCode;

fn edit(before: Option<&str>, after: &str) -> AppliedEdit {
    AppliedEdit { before: before.map(str::to_owned), after: after.to_owned() }
}

/// The ticket's case: edit, edit again, restore to the content before the first edit, which was
/// never committed anywhere but the run's stored pre-image.
#[test]
fn restores_the_uncommitted_session_start_after_two_edits() {
    let history = [edit(Some("start\n"), "first\n"), edit(Some("first\n"), "second\n")];
    let restored = plan(&history, &sha256_hex("second\n"), &sha256_hex("start\n"));
    assert_eq!(restored.as_deref(), Ok("start\n"));
}

#[test]
fn restores_any_content_the_run_applied() {
    let history = [edit(Some("start\n"), "first\n"), edit(Some("first\n"), "second\n")];
    assert_eq!(plan(&history, &sha256_hex("second\n"), &sha256_hex("first\n")).as_deref(), Ok("first\n"));
    // A no-op restore to the current content is allowed.
    assert_eq!(plan(&history, &sha256_hex("second\n"), &sha256_hex("second\n")).as_deref(), Ok("second\n"));
}

#[test]
fn refuses_a_revision_the_run_never_held() {
    let history = [edit(Some("start\n"), "first\n")];
    let target = sha256_hex("elsewhere\n");
    let Err(refusal) = plan(&history, &sha256_hex("first\n"), &target) else {
        panic!("accepted a revision the run never held");
    };
    assert_eq!(refusal, RestoreRefusal::Unavailable { target });
    assert_eq!(refusal.code(), DomainRefusalCode::RecordedRevisionUnavailable);
    assert_eq!(refusal.effect_refusal("team.py").code, "recorded_revision_unavailable");
    // No history at all: nothing to restore.
    assert!(matches!(plan(&[], &sha256_hex("x"), &sha256_hex("x")), Err(RestoreRefusal::Unavailable { .. })));
}

#[test]
fn refuses_when_the_file_changed_outside_the_run() {
    let history = [edit(Some("start\n"), "first\n"), edit(Some("first\n"), "second\n")];
    let outside = sha256_hex("edited by hand\n");
    let Err(refusal) = plan(&history, &outside, &sha256_hex("start\n")) else {
        panic!("accepted a restore over a file changed outside the run");
    };
    assert_eq!(
        refusal,
        RestoreRefusal::ChangedOutsideRun { current: outside, last_applied: sha256_hex("second\n") }
    );
    assert_eq!(refusal.code(), DomainRefusalCode::FileChangedOutsideRun);
    let typed = refusal.effect_refusal("team.py");
    assert_eq!((typed.code.as_str(), typed.stage.as_str()), ("file_changed_outside_run", "tool_dispatch"));
    assert!(typed.cause.contains("changed outside the run"), "{}", typed.cause);
}

#[test]
fn a_file_already_at_the_target_is_not_drift() {
    // The owner put the start back by hand: restoring to it is a no-op, not a refusal.
    let history = [edit(Some("start\n"), "first\n")];
    let start = sha256_hex("start\n");
    assert_eq!(plan(&history, &start, &start).as_deref(), Ok("start\n"));
}

#[test]
fn a_missing_pre_image_is_not_a_target() {
    // A create has no pre-image; an older proposal may lack its stored blob.
    let history = [edit(None, "first\n"), edit(None, "second\n")];
    assert!(matches!(
        plan(&history, &sha256_hex("second\n"), &sha256_hex("start\n")),
        Err(RestoreRefusal::Unavailable { .. })
    ));
}

/// SYN-6694 on the recorded Craftax 0.0.5 run: by the restore call (`tool.started` seq 464) Core
/// had applied one `replace` of `team.py` (succeeded seq 391), whose pre-image is the saved
/// session-start bytes; it then asked to restore to the session-start sha. The fixture keeps
/// only the digest of what that edit wrote (c900f7..., the later second edit's `before`), so its
/// content is a stand-in; the pre-image is the real `.orig` bytes. The restore resolves to them.
#[cfg(not(feature = "public-edition"))]
#[test]
fn craftax_005_restore_to_session_start_sha_resolves_to_saved_original() -> anyhow::Result<()> {
    use crate::craftax_005_fixture::{SESSION_START_SHA, TEAM_PY, of_kind, seq, session_start_team_py};
    const RESTORE_CALL: &str = "call_efe0cf94fe954b40ba72d4ef942f9509";
    let original = session_start_team_py();
    assert_eq!(sha256_hex(&original), SESSION_START_SHA, "fixture .orig bytes match their name");
    let restore_seq = of_kind("tool.started")
        .iter()
        .find(|event| event["payload"]["tool_id"] == RESTORE_CALL)
        .map(seq)
        .ok_or_else(|| anyhow::anyhow!("fixture is missing the recorded restore call"))?;
    let succeeded: Vec<(String, i64)> = of_kind("effect.succeeded")
        .iter()
        .map(|event| (event["payload"]["effect"].as_str().unwrap_or_default().to_owned(), seq(event)))
        .collect();
    let applied_before_restore: Vec<String> = of_kind("effect.proposed")
        .iter()
        .map(|event| &event["payload"])
        .filter(|payload| payload["action"] == "replace" && payload["target"] == TEAM_PY)
        .filter(|payload| {
            succeeded.iter().any(|(effect, at)| payload["effect"] == effect.as_str() && *at < restore_seq)
        })
        .map(|payload| payload["before"].as_str().unwrap_or_default().to_owned())
        .collect();
    assert_eq!(applied_before_restore, [SESSION_START_SHA], "one applied edit, from the session start");

    let first = format!("{original}# applied edit (stand-in)\n");
    let history = [edit(Some(&original), &first)];
    let restored = plan(&history, &sha256_hex(&first), SESSION_START_SHA);
    assert_eq!(restored.as_deref(), Ok(original.as_str()));
    Ok(())
}
