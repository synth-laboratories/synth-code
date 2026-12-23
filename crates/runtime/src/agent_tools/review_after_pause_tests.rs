//! A draft review that waited out a provider pause runs in a turn with an id of its own. Its citations
//! are still checked against the evidence of the request that the turn answers.
use super::*;

#[test]
fn a_review_taken_again_after_a_pause_still_cites_only_its_own_evidence() -> Result<()> {
    let mut journal = journal("review-after-pause", Some(&side_granted_policy()?))?;
    let tx = journal.db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    crate::profile_agents::store::seed(
        &tx, RUN, &crate::profile_agents::defaults()?, &catalog, &crate::profile_agents::store::ChangeActor::User,
    )?;
    let packet = json!({
        "brief": {"revision": "release-spec/r2"},
        "evidence": [{"id": "evaluation", "revision": "evaluation/r7"}],
    });
    let prompt = format!("Verify draft.\nVerification request (JSON evidence):\n{packet}");
    let request = crate::journal::append_test_fact(&tx, RUN, "input.received", journal.cause, json!({
        "id": "review-1", "from": "owner", "target": "advisor", "parts": [{"type": "text", "text": prompt}]}))?;
    let again = format!("{}{}", crate::input_queue::pause::AGAIN_PREFIX, request + 1);
    tx.execute("INSERT INTO turns VALUES(?,?,'advisor',?,NULL)", params![RUN, again, request])?;
    let context = StepContext { run: RUN, identity: IDENTITY, step: 0, turn: &again, actor: "advisor", cause: request };
    let cite = |call_id: &str, revision: &str| {
        let notice = json!({"verdict": "revise", "resonance": 0.25, "confidence": "high", "findings": [{
            "kind": "requirement", "status": "fail", "location": "Opening sentence", "source_id": "evaluation",
            "source_revision": revision, "reason": "The draft gives another score."}], "next_step": "Correct the score."});
        let arguments = json!({"text": notice.to_string(), "level": "warning"}).to_string();
        registry().dispatch(&tx, &context, &call(call_id, "notify_user", &arguments))
    };
    let ToolDispatch::RefusedWith { refusal, .. } = cite("v1", "evaluation/r6")? else {
        anyhow::bail!("a citation of another revision was accepted");
    };
    assert_eq!(refusal.code, "verifier_citation_invalid");
    assert_eq!(count(&tx, "agent.notice")?, 0);
    let accepted = cite("v2", "evaluation/r7")?;
    assert!(matches!(accepted, ToolDispatch::Completed { .. }), "{accepted:?}");
    assert_eq!(count(&tx, "agent.notice")?, 1);
    Ok(())
}
