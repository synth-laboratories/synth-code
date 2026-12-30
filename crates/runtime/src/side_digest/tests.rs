//! Unit tests for `side_digest` (SYN-6426, SYN-6430): stepped tool naming, refused effects
//! in `Content.failures`, and `DIGEST_ROWS_MAX` truncation bounds.

use anyhow::Result;
use engine_core::limits::TOOL_REFUSAL_CAUSE_CHARS_MAX;
use rusqlite::{Connection, Transaction, params};
use serde_json::{Value, json, value::RawValue};
use std::collections::BTreeMap;
use std::path::PathBuf;

use super::{
    DIGEST_ROWS_MAX, Failure, SOURCE_FACT_FIELDS_MAX, SOURCE_FACTS_MAX, ToolOutcome, ToolResult,
    build, content_hash,
};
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
    record_workspace_tools_started(tx, &key, "inkling-2-mini", "core", reservation, std::slice::from_ref(&call))?;
    record_awaiting_approval(tx, &key, call_id, effect_id)?;
    let refusal = json!({
        "code": "workspace_evaluator_refused",
        "stage": "evaluate",
        "cause": cause_text,
    });
    append_fact(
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
    let settled_seq = tx.query_row(
        "SELECT max(seq) FROM events WHERE run=?1 AND kind=?2",
        params![RUN, crate::turn_steps::TOOL_SETTLED],
        |row| row.get(0),
    )?;
    Ok(settled_seq)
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
        replaced_by: None,
        folder: None,
        path: None,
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

/// Successful evaluation uses a command-shaped tool fact but retains the evaluator name.
#[test]
fn completed_workspace_evaluate_is_named_in_manager_digest() -> Result<()> {
    let mut journal = open_journal("completed-evaluation")?;
    let tx = journal.db.transaction()?;
    let key = StepKey { run: RUN, turn: CORE_TURN, step: 0 };
    let call = StepCall {
        call_id: "call-eval-complete".to_owned(),
        name: "workspace_evaluate".to_owned(),
        arguments: r#"{"policy":"policy.py"}"#.to_owned(),
    };
    let calls = std::slice::from_ref(&call);
    record_requested(&tx, &key, journal.reservation, &raw(r#"{"step":0,"input":[]}"#)?)?;
    record_answered(&tx, &key, &raw(r#"{"turn":"resp_0"}"#)?, &[], calls)?;
    record_workspace_tools_started(&tx, &key, "inkling-2-mini", "core", journal.reservation, calls)?;
    record_awaiting_approval(&tx, &key, &call.call_id, "eff-eval-complete")?;
    record_call_settled(&tx, &key, &call.call_id, r#"{"status":"complete"}"#)?;
    close_step(&tx, &key)?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    let [evaluation] = digest.content.tool_calls.as_slice() else {
        anyhow::bail!("expected one finished evaluation: {:?}", digest.content.tool_calls);
    };
    assert_eq!(evaluation.tool.as_deref(), Some("workspace_evaluate"));
    assert_eq!(
        evaluation.result,
        ToolResult::Reported { outcome: ToolOutcome::Completed, exit_code: None },
    );
    assert!(digest.content.failures.is_empty());
    let section = digest.context_section()?;
    assert!(section.contains(r#""tool":"workspace_evaluate""#), "{section}");
    assert!(!section.contains(r#""tool":"command""#), "{section}");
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
            repeat: 1,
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
                    "code": format!("workspace_evaluator_refused_{index}"),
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
                    "code": format!("workspace_evaluator_refused_extra_{extra}"),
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
    assert_eq!(digest.content.failures.len(), 1, "repeated refusals collapse into one row");
    for failure in &digest.content.failures {
        match failure {
            Failure::Effect { tool, error_class, stage, cause: actual_cause, repeat, .. } => {
                assert_eq!(*repeat, 3, "consecutive repeat count");
                assert_eq!(tool.as_deref(), Some("workspace_evaluate"));
                assert_eq!(error_class.as_deref(), Some("workspace_evaluator_refused"));
                assert_eq!(stage.as_deref(), Some("evaluate"));
                assert_eq!(actual_cause.as_deref(), Some(cause));
            }
            other => anyhow::bail!("unexpected failure variant: {other:?}"),
        }
    }

    let section = digest.context_section()?;
    assert_eq!(section.matches(r#""tool":"workspace_evaluate""#).count(), 4, "{section}");
    assert_eq!(section.matches(r#""error_class":"workspace_evaluator_refused""#).count(), 1, "{section}");
    assert!(!section.contains(r#""tool":"command""#), "{section}");
    Ok(())
}

/// SYN-6707: immediate native refusals are counted from settlements, including earlier
/// reviews of the same streak. Successful settlements interrupt effect-backed streaks too.
#[test]
fn settled_refusal_streaks_cross_checkpoints_and_reset_on_success() -> Result<()> {
    let mut journal = open_journal("settled-refusal-streaks")?;
    let tx = journal.db.transaction()?;
    let record_read = |step, output| -> Result<()> {
        let key = StepKey { run: RUN, turn: CORE_TURN, step };
        let request = raw(r#"{"input":[]}"#)?;
        let receipt = raw(r#"{"response":"ok"}"#)?;
        let call = StepCall {
            call_id: format!("call-{step}"),
            name: "read_file".to_owned(),
            arguments: r#"{"path":"missing"}"#.to_owned(),
        };
        record_requested(&tx, &key, journal.reservation, &request)?;
        record_answered(&tx, &key, &receipt, &[], std::slice::from_ref(&call))?;
        record_call_settled(&tx, &key, &call.call_id, output)?;
        close_step(&tx, &key)
    };
    let refused = r#"{"status":"refused","code":"target_not_found"}"#;
    let complete = r#"{"status":"complete"}"#;
    record_read(0, refused)?;
    record_read(1, refused)?;
    let checkpoint = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    record_read(2, refused)?;
    record_read(3, complete)?;
    record_refused_workspace_evaluate(&tx, journal.reservation, 4, "eval-a", "effect-a", "{}", "blocked")?;
    record_read(5, complete)?;
    record_refused_workspace_evaluate(&tx, journal.reservation, 6, "eval-b", "effect-b", "{}", "blocked")?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, checkpoint, "mgr-1", None)?;
    let [immediate, first_effect, second_effect] = digest.content.failures.as_slice() else {
        anyhow::bail!("expected three distinct refusal streaks: {:?}", digest.content.failures);
    };
    assert!(matches!(immediate, Failure::Tool { tool, error_class, repeat: 3, .. }
        if tool.as_deref() == Some("read_file") && error_class.as_deref() == Some("target_not_found")));
    assert!(matches!(first_effect, Failure::Effect { effect, repeat: 1, .. }
        if effect.as_deref() == Some("effect-a")));
    assert!(matches!(second_effect, Failure::Effect { effect, repeat: 1, .. }
        if effect.as_deref() == Some("effect-b")));
    Ok(())
}

fn heldout_source_fact(last_row: Value) -> Value {
    json!({
        "source": "swarm-confirmation",
        "plugin": "rex",
        "dialect": "heldout-verification",
        "dialect_version": 1,
        "id": "heldout",
        "kind": "measurement",
        "payload": {
            "search_phase": "completed",
            "verification": {
                "worlds": [
                    {"episode": "w12826", "baseline_reward": 0.375, "candidate_reward": 0.875},
                    {"episode": "w12832", "baseline_reward": 0.25, "candidate_reward": 0.75},
                    {"episode": "w12836", "baseline_reward": 0.25, "candidate_reward": 0.75},
                    last_row,
                ]
            }
        }
    })
}

/// SYN-6640: `source.fact` entries surface in `Content.source_facts` so a faulted held-out
/// measurement (either explicit `null` or an omitted metric key relative to peer rows) hashes
/// and serializes distinctly from its all-measured healthy twin without coercing to `0.0`.
#[test]
fn source_facts_distinguish_faulted_null_and_absent_metrics_from_healthy_twin() -> Result<()> {
    let mut healthy_j = open_journal("source-fact-healthy")?;
    let tx = healthy_j.db.transaction()?;
    let pre = append_fact(
        &tx,
        "source.fact",
        healthy_j.reservation,
        heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "candidate_reward": 0.875})),
        None,
    )?;
    let healthy_seq = append_fact(
        &tx,
        "source.fact",
        healthy_j.reservation,
        heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "candidate_reward": 0.875})),
        None,
    )?;
    tx.commit()?;

    let mut null_j = open_journal("source-fact-null")?;
    let tx = null_j.db.transaction()?;
    append_fact(&tx, "source.fact", null_j.reservation, heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "candidate_reward": 0.875})), None)?;
    append_fact(
        &tx,
        "source.fact",
        null_j.reservation,
        heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "candidate_reward": null, "error": "timeout"})),
        None,
    )?;
    tx.commit()?;

    let mut absent_j = open_journal("source-fact-absent")?;
    let tx = absent_j.db.transaction()?;
    append_fact(&tx, "source.fact", absent_j.reservation, heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "candidate_reward": 0.875})), None)?;
    append_fact(
        &tx,
        "source.fact",
        absent_j.reservation,
        heldout_source_fact(json!({"episode": "w12838", "baseline_reward": 0.375, "error": "timeout"})),
        None,
    )?;
    tx.commit()?;

    let healthy = build(&healthy_j.db, RUN, MANAGER, pre, "mgr-1", None)?;
    let with_null = build(&null_j.db, RUN, MANAGER, pre, "mgr-1", None)?;
    let with_absent = build(&absent_j.db, RUN, MANAGER, pre, "mgr-1", None)?;

    assert_eq!(healthy.content.source_facts.len(), 1);
    let h_row = &healthy.content.source_facts[0];
    assert_eq!(h_row.seq, healthy_seq);
    assert_eq!(h_row.source.as_deref(), Some("swarm-confirmation"));
    assert_eq!(h_row.dialect.as_deref(), Some("heldout-verification"));
    assert_eq!(h_row.phase.as_deref(), Some("completed"));
    assert_eq!(h_row.row_count, Some(4));
    assert!(h_row.unmeasured_fields.is_empty());

    let expected_missing = BTreeMap::from([("candidate_reward".to_owned(), 1)]);
    for faulted in [&with_null, &with_absent] {
        assert_eq!(faulted.content.source_facts.len(), 1);
        assert_eq!(faulted.content.source_facts[0].row_count, Some(4));
        assert_eq!(faulted.content.source_facts[0].unmeasured_fields, expected_missing);
        assert!(!faulted.content.source_facts[0].fields_truncated);
        assert_ne!(faulted.hash()?, healthy.hash()?);
        let section = faulted.context_section()?;
        assert!(section.contains(r#""unmeasured_fields":{"candidate_reward":1}"#), "{section}");
        assert!(!section.contains("0.0"), "{section}");
    }
    assert_ne!(healthy.hash()?, content_hash(&healthy.content.quiet())?);
    assert!(healthy.content.quiet().source_facts.is_empty());
    Ok(())
}

/// `Content.source_facts` keeps only the newest `SOURCE_FACTS_MAX` rows in ascending `seq` order,
/// flags `Content.truncated`, and caps `unmeasured_fields` at `SOURCE_FACT_FIELDS_MAX`.
#[test]
fn source_facts_respect_fact_and_field_bounds() -> Result<()> {
    let mut journal = open_journal("source-fact-bounds")?;
    let tx = journal.db.transaction()?;
    let mut seqs = Vec::new();
    for index in 0..(SOURCE_FACTS_MAX + 3) {
        let mut row = serde_json::Map::new();
        if index == SOURCE_FACTS_MAX + 2 {
            for field in 0..(SOURCE_FACT_FIELDS_MAX + 2) {
                row.insert(format!("m{field:02}"), Value::Null);
            }
        }
        seqs.push(append_fact(
            &tx,
            "source.fact",
            journal.reservation,
            json!({
                "source": "swarm-confirmation",
                "dialect": "heldout-verification",
                "kind": "measurement",
                "payload": {"status": "ok", "rows": [Value::Object(row)]},
            }),
            None,
        )?);
    }
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert!(digest.content.truncated);
    let got_seqs: Vec<i64> = digest.content.source_facts.iter().map(|row| row.seq).collect();
    assert_eq!(got_seqs, seqs[3..]);
    let last = digest.content.source_facts.last().ok_or_else(|| anyhow::anyhow!("missing row"))?;
    assert_eq!(last.status.as_deref(), Some("ok"));
    assert_eq!(last.unmeasured_fields.len(), SOURCE_FACT_FIELDS_MAX);
    assert!(last.fields_truncated);
    Ok(())
}

/// Non-measurement flat `source.fact` entries (such as seeded playbooks with `supersedes: null`)
/// appear without flagging metadata nulls as unmeasured metrics.
#[test]
fn flat_non_measurement_source_fact_null_is_not_flagged_as_unmeasured() -> Result<()> {
    let mut journal = open_journal("source-fact-playbook")?;
    let tx = journal.db.transaction()?;
    append_fact(
        &tx,
        "source.fact",
        journal.reservation,
        json!({
            "source": "native-playbook",
            "dialect": "playbook",
            "kind": "agent.playbook.revised",
            "payload": {"operation": "seed", "supersedes": null},
        }),
        None,
    )?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(digest.content.source_facts.len(), 1);
    assert_eq!(digest.content.source_facts[0].source.as_deref(), Some("native-playbook"));
    assert!(digest.content.source_facts[0].unmeasured_fields.is_empty());
    Ok(())
}

fn probe_refused(tx: &Transaction<'_>, cause: i64, monitor: &str, stderr: &str) -> Result<i64> {
    append_fact(
        tx,
        crate::monitors::facts::MONITOR_PROBE_REFUSED,
        cause,
        json!({
            "monitor_id": monitor,
            "error": {"code": "probe_non_zero_exit", "exit_code": 1, "signal": null, "stderr_preview": stderr},
            "observed_at": 1,
        }),
        None,
    )
}

fn probe_rows(failures: &[Failure]) -> Vec<(String, Option<String>, Option<String>, bool, u64)> {
    failures
        .iter()
        .filter_map(|failure| match failure {
            Failure::Probe { monitor, code, stderr, quarantined, repeat, .. } => {
                Some((monitor.clone(), code.clone(), stderr.clone(), *quarantined, *repeat))
            }
            _ => None,
        })
        .collect()
}

/// SYN-6707: three refusals of one probe read as one row with repeat 3 and the last stderr
/// line; two refusals of another monitor stay below the threshold and never merge with it.
#[test]
fn repeated_probe_refusals_collapse_into_one_row_with_repeat() -> Result<()> {
    let mut journal = open_journal("probe-repeat")?;
    let tx = journal.db.transaction()?;
    for index in 0..3 {
        probe_refused(&tx, journal.reservation, "mon-score", &format!("Traceback\nValueError: bad row {index}"))?;
    }
    for _ in 0..2 {
        probe_refused(&tx, journal.reservation, "mon-other", "boom")?;
    }
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(
        probe_rows(&digest.content.failures),
        vec![(
            "mon-score".to_owned(),
            Some("probe_non_zero_exit".to_owned()),
            Some("ValueError: bad row 2".to_owned()),
            false,
            3
        )],
    );
    let section = digest.context_section()?;
    assert!(section.contains(r#""kind":"probe""#), "{section}");
    Ok(())
}

/// SYN-6707: a quarantine fact (matched by kind name) lists its monitor at once, and joins the
/// refusals of the same monitor and code.
#[test]
fn probe_quarantine_lists_monitor_and_joins_its_refusals() -> Result<()> {
    let mut journal = open_journal("probe-quarantine")?;
    let tx = journal.db.transaction()?;
    probe_refused(&tx, journal.reservation, "mon-q", "first")?;
    probe_refused(&tx, journal.reservation, "mon-q", "second")?;
    probe_refused(&tx, journal.reservation, "mon-q", "third")?;
    append_fact(
        &tx,
        "monitor.probe.quarantined",
        journal.reservation,
        json!({
            "monitor_id": "mon-q",
            "owner": "core",
            "failure": {"code": "probe_non_zero_exit", "exit_code": 2, "signal": null, "elapsed_ms": 40, "stderr_tail": ["traceback", "fatal: quarantined"]},
            "wake": "probe mon-q quarantined",
        }),
        None,
    )?;
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    assert_eq!(
        probe_rows(&digest.content.failures),
        vec![("mon-q".to_owned(), Some("probe_non_zero_exit".to_owned()), Some("fatal: quarantined".to_owned()), true, 3)],
    );
    Ok(())
}

/// SYN-6707 on the recorded Craftax 0.0.5 run: the probe refusals the Manager's first review
/// covered (seq < 118: three `coop-dev-baseline` exits at 41/49/62 and one diagnostic-probe
/// malformed output at 105), appended as recorded, read as a repeat-3 probe failure row in
/// today's digest. Only the refusal rows are loaded: the other kinds in the window need the
/// turn/job/effect tables the recorded slice does not carry.
#[cfg(not(feature = "public-edition"))]
#[test]
fn craftax_005_first_digest_has_a_repeat_3_probe_failure_row() -> Result<()> {
    use crate::craftax_005_fixture::{FIRST_DIGEST_SEQ, of_kind, seq};
    let mut journal = open_journal("craftax-005")?;
    let tx = journal.db.transaction()?;
    let window: Vec<Value> = of_kind(crate::monitors::facts::MONITOR_PROBE_REFUSED)
        .into_iter()
        .filter(|event| seq(event) < FIRST_DIGEST_SEQ)
        .collect();
    assert!(window.len() >= 3, "fixture window holds the probe burst");
    for event in &window {
        append_fact(&tx, crate::monitors::facts::MONITOR_PROBE_REFUSED, journal.reservation, event["payload"].clone(), None)?;
    }
    tx.commit()?;

    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    let rows = serde_json::to_value(&digest.content.failures)?;
    let rows = rows.as_array().ok_or_else(|| anyhow::anyhow!("expected digest failure rows"))?;
    assert!(
        rows.iter().any(|row| row["kind"] == "probe"
            && row["monitor"] == "coop-dev-baseline"
            && row["code"] == "probe_non_zero_exit"
            && row["stderr"] == "ModuleNotFoundError: No module named 'team'"
            && row["repeat"] == 3),
        "{rows:?}"
    );
    assert!(digest.context_section()?.contains(r#""kind":"probe""#));
    Ok(())
}

/// A failed job reaches the Manager named by its node first (not only by seq), with exit code
/// and attempt; a job with no node by its operation, as the jobs panel shows it (02B qra7);
/// a job with neither is "unnamed job", never its id or hash.
#[test]
fn a_failed_job_is_named_by_its_node_before_its_seq() -> Result<()> {
    let mut journal = open_journal("named-job")?;
    let tx = journal.db.transaction()?;
    let job = "a".repeat(64);
    let seq = append_fact(&tx, "job.failed", journal.reservation, json!({
        "job": job, "operation": "op-1", "state": "failed", "exit_code": 3, "settled_at_ms": 1,
        "launch_seq": 1, "node": {"node_id": "east", "attempt": 2},
    }), None)?;
    append_fact(&tx, "job.failed", journal.reservation, json!({"job": "b".repeat(64), "state": "failed"}), None)?;
    append_fact(&tx, "job.failed", journal.reservation, json!({
        "job": "c".repeat(64), "operation": "weekly-import-02b", "state": "failed", "exit_code": 2,
        "settled_at_ms": 1, "launch_seq": 1,
    }), None)?;
    tx.commit()?;
    let digest = build(&journal.db, RUN, MANAGER, 0, "mgr-1", None)?;
    let section = digest.context_section()?;
    let named = format!(concat!(r#"{{"about":"east failed with exit code 3 on attempt 2","attempt":2,"#,
        r#""exit_code":3,"kind":"job","name":"east","seq":{seq},"state":"failed"}}"#), seq = seq);
    assert!(section.contains(&named), "{section}");
    assert!(section.contains(r#"{"about":"unnamed job failed","kind":"job","name":"unnamed job","seq":"#), "{section}");
    assert!(section.contains(concat!(r#"{"about":"weekly-import-02b failed with exit code 2","exit_code":2,"#,
        r#""kind":"job","name":"weekly-import-02b","seq":"#)), "{section}");
    Ok(())
}
