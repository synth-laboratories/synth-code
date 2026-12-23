//! The result of an applied edit names what was written, so the next edit needs no read.

use super::*;
use crate::file_restore::sha256_hex;
use anyhow::Context as _;

const PATH: &str = "notes/new.txt";

/// The revision that the model reads in the result of its settled edit `effect`.
fn revision(journal: &Journal, effect: &str) -> Result<String> {
    let (state, output) = call_state(journal, effect)?;
    assert_eq!(state, "settled");
    let output: serde_json::Value = serde_json::from_str(&output.context("the edit has no result")?)?;
    assert_eq!(output["status"], "complete", "{output}");
    Ok(output["output"]["sha256"].as_str().with_context(|| format!("no revision: {output}"))?.to_owned())
}

#[tokio::test]
async fn two_edits_in_a_row_need_no_read_and_somebody_elses_edit_is_still_refused() -> Result<()> {
    let journal = journal("edit-revisions")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let mut before = revision(&journal, &approve_next(&journal, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(before, sha256_hex("hello"));

    // Each edit names only what the result of the one before it said.
    for (step, content) in [(2, "hello, one"), (3, "hello, two")] {
        adapter.script.push(replace_call(step, serde_json::json!({
            "path": PATH, "content": content, "before": before, "rewrite": true,
        }))?);
        let effect = approve_next(&journal, &registry, &spec, &mut adapter).await?;
        assert_eq!(std::fs::read_to_string(PATH)?, content);
        assert!(adapter.requests.last().context("no request")?.contains(&before), "the model never read the revision");
        before = revision(&journal, &effect)?;
        assert_eq!(before, sha256_hex(content));
    }

    std::fs::write(PATH, "written by somebody else")?;
    adapter.script.push(replace_call(4, serde_json::json!({
        "path": PATH, "content": "hello, three", "before": before, "rewrite": true,
    }))?);
    // The stale edit is refused before it can become a card, and the model reads why.
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "an edit over somebody else's change was offered");
    let told = adapter.requests.last().context("no request")?;
    assert!(told.contains("target_revision_conflict"), "{told}");
    assert_eq!(std::fs::read_to_string(PATH)?, "written by somebody else");
    Ok(())
}
