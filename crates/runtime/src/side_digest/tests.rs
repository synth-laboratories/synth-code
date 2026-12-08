//! Unit tests for `side_digest` (SYN-6426, SYN-6430): stepped tool naming, refused effects
//! in `Content.failures`, and `DIGEST_ROWS_MAX` truncation bounds.

use anyhow::Result;
use engine_core::limits::TOOL_REFUSAL_CAUSE_CHARS_MAX;
use rusqlite::{Connection, Transaction, params};
use serde_json::{Value, json, value::RawValue};
use std::path::PathBuf;

use super::{DIGEST_ROWS_MAX, Failure, ToolOutcome, ToolResult, build, content_hash};
use crate::adapter_frames::{Tool, ToolOutcome as AdapterToolOutcome};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_facts::{AdapterFact, TurnFacts};
use crate::turn_steps::{
    StepCall, StepKey, close_step, record_answered, record_awaiting_approval, record_call_settled,
    record_requested, record_workspace_tools_started,
};

const RUN: &str = "digest-run";
const CORE_TURN: &str = "core-1";
const MANAGER: &str = "manager";

struct TestJournal {
    dir: PathBuf,
    db: Connection,
    reservation: i64,
}

impl Drop for TestJournal {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

fn open_journal(name: &str) -> Result<TestJournal> {
    let dir = std::env::temp_dir().join(format!(
        "side-digest-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let started = append_fact(&tx, "run.started", 0, json!({}), None)?;
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, CORE_TURN, started])?;
    tx.execute(
        "INSERT INTO jobs VALUES(?,?,?,NULL,'inkling-2-mini','running')",
        params![RUN, CORE_TURN, started],
    )?;
    tx.commit()?;
    Ok(TestJournal { dir, db, reservation: started })
}

fn append_fact(
    tx: &Transaction<'_>,
    kind: &str,
    cause: i64,
    payload: Value,
    turn: Option<&str>,
) -> Result<i64> {
    append_explicit(
        tx,
        RUN,
        kind,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("side_digest_test"),
            subject: SubjectId::Run(RUN),
            turn,
            kind_version: 1,
        },
    )
}

fn raw(text: &str) -> Result<Box<RawValue>> {
    Ok(RawValue::from_string(text.to_owned())?)
}

fn record_refused_workspace_evaluate(
    tx: &Transaction<'_>,
    reservation: i64,
    step: u32,
    call_id: &str,
    effect_id: &str,
    arguments: &str,
    cause_text: &str,
) -> Result<i64> {
    let key = StepKey { run: RUN, turn: CORE_TURN, step };
    let request = raw(&format!(r#"{{"step":{step},"input":[]}}"#))?;
    record_requested(tx, &key, reservation, &request)?;
    let call = StepCall {
        call_id: call_id.to_owned(),
        name: "workspace_evaluate".to_owned(),
        arguments: arguments.to_owned(),
    };
    let receipt = raw(&format!(r#"{{"turn":"resp_{step}"}}"#))?;
    record_answered(tx, &key, &receipt, &[], std::slice::from_ref(&call))?;
    record_workspace_tools_started(tx, &key, "core", reservation, std::slice::from_ref(&call))?;
    record_awaiting_approval(tx, &key, call_id, effect_id)?;
    let refusal = json!({
        "code": "workspace_evaluator_refused",
        "stage": "evaluate",
        "cause": cause_text,
    });
    let refused_seq = append_fact(
        tx,
        "effect.refused",
        reservation,
        json!({
            "effect": effect_id,
            "fault": "rejected",
            "detail": format!("research_effect_refused: {refusal}"),
            "refusal": refusal,
        }),
        Some(CORE_TURN),
    )?;
    let output = json!({
        "status": "refused",
        "code": "research_effect_refused",
        "refusal": {
            "code": "workspace_evaluator_refused",
            "stage": "evaluate",
            "cause": cause_text,
        }
    })
    .to_string();
    record_call_settled(tx, &key, call_id, &output)?;
    close_step(tx, &key)?;
    Ok(refused_seq)
}

/// SYN-6426 / SYN-6430: Temper stepped calls keep their canonical `turn_step_calls.name`
/// (e.g. `workspace_evaluate`, never the coarse `tool.finished` kind `"command"`), while
/// non-stepped adapter tool calls still fall back to `kind`.
#[test]
fn stepped_workspace_evaluate_tool_row_uses_real_tool_name() -> Result<()> {
    let mut journal = open_journal("stepped-tool-name")?;
    let tx = journal.db.transaction()?;
    record_refused_workspace_evaluate(
        &tx,
        journal.reservation,
        0,
        "call-eval-1",
        "eff-eval-1",
        r#"{"policy":"policy.py"}"#,
        "evaluator_exit_1: OSError: [Errno 8] Exec format error",
    )?;
    let facts = TurnFacts {
        tx: &tx,
        run: RUN,
        turn: CORE_TURN,
        reservation: journal.reservation,
        provider: "inkling-2-mini",
        role: "core",
    };
    let adapter_call = |outcome: Option<AdapterToolOutcome>, exit_code: Option<i32>| Tool {
        tool_id: "adapter-cmd-1".into(),
        tool_kind: "command".into(),
        target: "cargo test -p net".into(),
        actions: Vec::new(),
        parent_tool_id: None,
        outcome,
        exit_code,
        duration_ms: exit_code.map(|_| 5),
        preview: Vec::new(),
        omitted_lines: 0,
        touched: Vec::new(),
        inferred: false,
    };
    facts.adapter_update(AdapterFact::ToolStarted(adapter_call(None, None)))?;
    facts.adapter_update(AdapterFact::ToolFinished(adapter_call(
        Some(AdapterToolOutcome::Failed),
        Some(101),
    )))?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(digest.content.tool_calls.len(), 2, "{:?}", digest.content.tool_calls);
    assert_eq!(digest.content.tool_calls[0].tool.as_deref(), Some("workspace_evaluate"));
    assert!(digest.content.tool_calls[0].arguments_digest.is_some());
    assert_eq!(
        digest.content.tool_calls[0].result,
        ToolResult::Reported { outcome: ToolOutcome::Failed, exit_code: None }
    );
    assert_eq!(digest.content.tool_calls[1].tool.as_deref(), Some("command"));
    assert_eq!(
        digest.content.tool_calls[1].result,
        ToolResult::Reported { outcome: ToolOutcome::Failed, exit_code: Some(101) }
    );
    Ok(())
}

/// SYN-6426 / SYN-6430: `effect.refused` events in the window populate `Content.failures`
/// with typed code, stage, linked tool name, and one-line bounded cause; events at or before
/// `since_seq` are excluded; `Content::quiet()` clears them so the digest gate sees the change.
#[test]
fn refused_effects_populate_failures_with_typed_refusal_and_bounded_cause() -> Result<()> {
    let mut journal = open_journal("refused-effects")?;
    let tx = journal.db.transaction()?;
    let before_checkpoint = append_fact(
        &tx,
        "effect.refused",
        journal.reservation,
        json!({"effect": "eff-old", "fault": "rejected", "detail": "old refusal"}),
        None,
    )?;
    let long_cause = format!(
        "evaluator_exit_1:\n\x1b[31m  {}\tOSError: [Errno 8] Exec format error",
        "x".repeat(400)
    );
    let typed_seq = record_refused_workspace_evaluate(
        &tx,
        journal.reservation,
        0,
        "call-eval-1",
        "eff-eval-1",
        r#"{"policy":"policy.py"}"#,
        &long_cause,
    )?;
    let untyped_seq = append_fact(
        &tx,
        "effect.refused",
        journal.reservation,
        json!({"effect": "eff-file-2", "fault": "rejected", "detail": "target_already_exists:\npolicy.py"}),
        None,
    )?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, before_checkpoint, "mgr-1", None)?;
    assert!(!digest.content.truncated);
    assert_eq!(digest.content.failures.len(), 2, "{:?}", digest.content.failures);

    let Failure::Effect { seq, effect, tool, error_class, stage, cause, repeat } = &digest.content.failures[0] else {
        anyhow::bail!("expected Failure::Effect, got {:?}", digest.content.failures[0]);
    };
    assert_eq!(*seq, typed_seq);
    assert_eq!(effect.as_deref(), Some("eff-eval-1"));
    assert_eq!(tool.as_deref(), Some("workspace_evaluate"));
    assert_eq!(error_class.as_deref(), Some("workspace_evaluator_refused"));
    assert_eq!(stage.as_deref(), Some("evaluate"));
    assert_eq!(*repeat, 1);
    let cause_text = cause.as_deref().ok_or_else(|| anyhow::anyhow!("missing cause"))?;
    assert_eq!(cause_text.chars().count(), TOOL_REFUSAL_CAUSE_CHARS_MAX);
    assert!(cause_text.starts_with("evaluator_exit_1: [31m "));
    assert!(cause_text.ends_with('…'));
    assert!(!cause_text.chars().any(char::is_control));

    assert_eq!(
        digest.content.failures[1],
        Failure::Effect {
            seq: untyped_seq,
            effect: Some("eff-file-2".into()),
            tool: None,
            error_class: Some("rejected".into()),
            stage: None,
            cause: Some("target_already_exists: policy.py".into()),
            // Run-wide: the refusal before the checkpoint has the same (no tool, `rejected`).
            repeat: 2,
        }
    );

    // `Content::quiet()` drops window failures, so an effect refusal changes the digest hash.
    assert_ne!(digest.hash()?, content_hash(&digest.content.quiet())?);
    assert!(digest.content.quiet().failures.is_empty());
    Ok(())
}

/// `Content.failures` respects `DIGEST_ROWS_MAX` and sets `Content.truncated = true` only
/// when more than `DIGEST_ROWS_MAX` failures exist in the window.
#[test]
fn failures_respect_digest_rows_max_and_flag_truncation() -> Result<()> {
    let mut journal = open_journal("failures-bound")?;
    let tx = journal.db.transaction()?;
    for index in 0..DIGEST_ROWS_MAX {
        append_fact(
            &tx,
            "effect.refused",
            journal.reservation,
            json!({
                "effect": format!("eff-{index}"),
                "refusal": {
                    "code": "workspace_evaluator_refused",
                    "stage": "evaluate",
                    "cause": format!("evaluator_exit_1 #{index}"),
                }
            }),
            None,
        )?;
    }
    tx.commit()?;

    let exact = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(exact.content.failures.len(), DIGEST_ROWS_MAX);
    assert!(!exact.content.truncated, "exact bound must not flag truncated");

    let tx = journal.db.transaction()?;
    for extra in 0..5 {
        append_fact(
            &tx,
            "effect.refused",
            journal.reservation,
            json!({
                "effect": format!("eff-extra-{extra}"),
                "refusal": {
                    "code": "workspace_evaluator_refused",
                    "stage": "evaluate",
                    "cause": format!("evaluator_exit_1 extra #{extra}"),
                }
            }),
            None,
        )?;
    }
    tx.commit()?;

    let over = build(&journal.db, RUN, MANAGER, 0, "mgr-2", None)?;
    assert_eq!(over.content.failures.len(), DIGEST_ROWS_MAX);
    assert!(over.content.truncated, "exceeding DIGEST_ROWS_MAX must flag truncated");
    Ok(())
}

/// Repeated refused `workspace_evaluate` calls surface in both `tool_calls` (with the real
/// tool name and identical `arguments_digest`) and `failures` (with typed refusal code).
#[test]
fn repeated_refused_workspace_evaluate_surfaces_tool_name_and_code() -> Result<()> {
    let mut journal = open_journal("eval-loop")?;
    let tx = journal.db.transaction()?;
    let args = r#"{"policy":"policy.py","split":"train"}"#;
    let cause = "evaluator_exit_1: OSError: [Errno 8] Exec format error";
    for step in 0..3u32 {
        record_refused_workspace_evaluate(
            &tx,
            journal.reservation,
            step,
            &format!("call-eval-{step}"),
            &format!("eff-eval-{step}"),
            args,
            cause,
        )?;
    }
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(digest.content.tool_calls.len(), 3);
    let first_digest = digest.content.tool_calls[0]
        .arguments_digest
        .as_deref()
        .ok_or_else(|| anyhow::anyhow!("missing arguments_digest"))?;
    for row in &digest.content.tool_calls {
        assert_eq!(row.tool.as_deref(), Some("workspace_evaluate"));
        assert_eq!(row.arguments_digest.as_deref(), Some(first_digest));
        assert_eq!(row.result, ToolResult::Reported { outcome: ToolOutcome::Failed, exit_code: None });
    }
    assert_eq!(digest.content.failures.len(), 3);
    for (index, failure) in digest.content.failures.iter().enumerate() {
        match failure {
            Failure::Effect { tool, error_class, stage, cause: actual_cause, repeat, .. } => {
                assert_eq!(*repeat, u64::try_from(index)? + 1, "run-wide repeat count");
                assert_eq!(tool.as_deref(), Some("workspace_evaluate"));
                assert_eq!(error_class.as_deref(), Some("workspace_evaluator_refused"));
                assert_eq!(stage.as_deref(), Some("evaluate"));
                assert_eq!(actual_cause.as_deref(), Some(cause));
            }
            other => anyhow::bail!("unexpected failure variant: {other:?}"),
        }
    }

    let section = digest.context_section()?;
    assert_eq!(section.matches(r#""tool":"workspace_evaluate""#).count(), 6, "{section}");
    assert_eq!(section.matches(r#""error_class":"workspace_evaluator_refused""#).count(), 3, "{section}");
    assert!(!section.contains(r#""tool":"command""#), "{section}");
    Ok(())
}
