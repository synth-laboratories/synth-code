use super::*;
use crate::journal::append_test_fact;
use crate::effect_delivery::DeliveryReceipt;
use crate::step_wake::{DENIED_OUTPUT, StepVerdict};
use crate::tool_registry::ToolSurface;
use std::path::PathBuf;

#[derive(Serialize)]
struct Empty {}

async fn drive<J: StepJournal, T: StepTransport>(
    journal: &J,
    registry: &ToolRegistry,
    turn: &StepTurn<'_>,
    transport: &mut T,
) -> Result<StepLoopOutcome> {
    drive_cancellable(journal, registry, turn, transport, &|| false).await
}

/// The owner's verdict through the live settle path.
fn settle_decision(db: &mut Connection, run: &str, _turn: &str, effect_id: &str, verdict: StepVerdict<'_>) -> Result<()> {
    let tx = db.transaction()?;
    crate::step_wake::settle_step_effect(&tx, run, effect_id, verdict)?;
    tx.commit()?;
    Ok(())
}

const RUN: &str = "loop-run";
const TURN: &str = "turn-1";

struct Journal {
    dir: PathBuf,
    db: std::sync::Mutex<Connection>,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn journal(label: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "step-loop-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    #[cfg(feature = "public-edition")] // lane:pubedition: these runs exercise pack-on mechanics (SYN-6299)
    crate::edition::test_pack_on(&tx, RUN)?;
    tx.commit()?;
    Ok(Journal { dir, db: std::sync::Mutex::new(db), cause })
}

/// Runs a borrowed decision on the test connection (the journal trait's phases are `'static`).
fn locked<R>(db: &std::sync::Mutex<Connection>, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
    let mut db = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    work(&mut db)
}

/// A scripted adapter: step N answers with `script[N]` function calls (JSON
/// fragments) and records every request it saw.
struct FakeAdapter {
    script: Vec<&'static str>,
    requests: Vec<String>,
}

impl StepTransport for FakeAdapter {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        self.requests.push(request.get().to_owned());
        let step = self.requests.len() - 1;
        let calls = self.script.get(step).copied().unwrap_or("");
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

fn turn<'a>(journal: &Journal, user: &'a RawValue) -> StepTurn<'a> {
    StepTurn {
        run: RUN,
        turn: TURN,
        actor: "core",
        role: StepRole::Core,
        provider: crate::roles::DispatchProvider::Inkling,
        model: crate::step_receipt::STEP_MODEL,
        effort: None,
        instructions: "be brief",
        user_input: user,
        cause: journal.cause,
        byte_limit: 64 * 1024,
    }
}

#[tokio::test]
async fn loop_settles_refused_call_and_finishes() -> Result<()> {
    let journal = journal("finish")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter {
        script: vec![concat!(
            r#"{"call_id":"c1","name":"no_such_tool","arguments":"{}"},"#,
            r#"{"call_id":"c2","name":"read_file","arguments":"{\"path\":7}"}"#,
        )],
        requests: Vec::new(),
    };
    let spec = turn(&journal, &user);
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    let StepLoopOutcome::Finished(receipt) = outcome else {
        anyhow::bail!("expected the loop to finish");
    };
    assert_eq!(receipt.steps.len(), 2);
    assert_eq!(adapter.requests.len(), 2);
    let second = &adapter.requests[1];
    assert!(second.contains(r#""type":"function_call","call_id":"c1""#), "{second}");
    assert!(second.contains(r#""type":"function_call_output","call_id":"c1""#), "{second}");
    assert!(second.contains("unknown_tool"), "{second}");
    assert!(second.contains("path must be string, not the number 7"), "{second}");
    assert!(second.contains(r#""max_output_tokens":32768"#), "{second}");
    // Resume after finish is a no-op: nothing is re-sent.
    let again = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(again, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.requests.len(), 2);
    Ok(())
}

const CREATE: &str =
    r#"{"call_id":"c1","name":"create_file","arguments":"{\"path\":\"notes/new.txt\",\"content\":\"hello\"}"}"#;

fn parked(outcome: StepLoopOutcome) -> Result<Vec<String>> {
    match outcome {
        StepLoopOutcome::AwaitingApproval { effect_ids } => Ok(effect_ids),
        StepLoopOutcome::Finished(_) | StepLoopOutcome::Cancelled { .. } => {
            anyhow::bail!("expected the turn to park on approval")
        }
    }
}

#[tokio::test]
async fn create_file_parks_then_delivered_decision_finishes_without_redispatch() -> Result<()> {
    let journal = journal("approve")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(effect_ids.len(), 1);
    // A "restart" while parked re-drives without re-sending or re-proposing.
    assert_eq!(parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?, effect_ids);
    assert_eq!(adapter.requests.len(), 1);
    // Approved but not yet delivered: the approval stays open.
    locked(&journal.db, |db| {
        settle_decision(db, RUN, TURN, &effect_ids[0], StepVerdict::Delivered(&DeliveryReceipt::Approved { seq: 1 }))
    })?;
    assert_eq!(parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?, effect_ids);
    let delivered = DeliveryReceipt::Complete { seq: 2, output: None };
    locked(&journal.db, |db| settle_decision(db, RUN, TURN, &effect_ids[0], StepVerdict::Delivered(&delivered)))?;
    let StepLoopOutcome::Finished(receipt) = drive(&journal.db, &registry, &spec, &mut adapter).await? else {
        anyhow::bail!("expected the turn to finish after delivery");
    };
    assert_eq!(receipt.steps.len(), 2);
    assert_eq!(adapter.requests.len(), 2);
    assert!(adapter.requests[1].contains(r#""type":"function_call_output","call_id":"c1""#));
    // A second decision on a settled call changes nothing and re-sends nothing.
    locked(&journal.db, |db| settle_decision(db, RUN, TURN, &effect_ids[0], StepVerdict::Delivered(&delivered)))?;
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.requests.len(), 2);
    Ok(())
}

#[tokio::test]
async fn denied_create_file_answers_denied_status() -> Result<()> {
    let journal = journal("deny")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    locked(&journal.db, |db| settle_decision(db, RUN, TURN, &effect_ids[0], StepVerdict::Denied))?;
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let second = &adapter.requests[1];
    assert!(second.contains(r#"{\"status\":\"denied\"}"#), "{second}");
    Ok(())
}

/// Fails the first send after journaling, as an adapter crash would.
struct FlakyAdapter {
    inner: FakeAdapter,
    keys: Vec<String>,
    fail_next: bool,
}

impl StepTransport for FlakyAdapter {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        self.keys.push(idempotency_key.to_owned());
        if std::mem::take(&mut self.fail_next) {
            anyhow::bail!("adapter_exited: simulated crash");
        }
        self.inner.send(request, idempotency_key).await
    }
}

#[tokio::test]
async fn transport_error_resends_same_key_on_resume() -> Result<()> {
    let journal = journal("resume")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FlakyAdapter {
        inner: FakeAdapter { script: vec![], requests: Vec::new() },
        keys: Vec::new(),
        fail_next: true,
    };
    let spec = turn(&journal, &user);
    assert!(drive(&journal.db, &registry, &spec, &mut adapter).await.is_err());
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.keys.len(), 2);
    assert_eq!(adapter.keys[0], adapter.keys[1]);
    Ok(())
}

/// File delivery resolves targets against the process cwd; serialize the tests
/// that bind it to their journal directory.
pub(crate) static CWD: std::sync::Mutex<()> = std::sync::Mutex::new(());

struct Workspace {
    _guard: std::sync::MutexGuard<'static, ()>,
    previous: PathBuf,
}

impl Drop for Workspace {
    fn drop(&mut self) {
        let _ = std::env::set_current_dir(&self.previous);
    }
}

fn bind_workspace(journal: &Journal) -> Result<Workspace> {
    // Each holder sets the directory itself, so a test that failed under the lock spoils nothing for the next.
    let guard = CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    let previous = std::env::current_dir()?;
    let root = journal.dir.join("workspace");
    std::fs::create_dir_all(root.join("notes"))?;
    std::env::set_current_dir(&root)?;
    Ok(Workspace { _guard: guard, previous })
}

fn effect_digest(journal: &Journal, effect_id: &str) -> Result<String> {
    locked(&journal.db, |db| {
        Ok(db.query_row("SELECT digest FROM effects WHERE run=? AND id=?", [RUN, effect_id], |row| {
            row.get::<_, String>(0)
        })?)
    })
}

fn approve(journal: &Journal, effect_id: &str, digest: &str) -> Result<()> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::approve(&tx, RUN, effect_id, digest)?;
        tx.commit()?;
        Ok(())
    })
}

fn execute(journal: &Journal, effect_id: &str) -> Result<()> {
    locked(&journal.db, |db| {
        let step = crate::effect_delivery::execute(db, RUN, effect_id, &|| {})?;
        crate::effect_worker::settle_inline(db, crate::effect_worker::Step::file(step), &|| {})?;
        Ok(())
    })
}

fn call_state(journal: &Journal, effect_id: &str) -> Result<(String, Option<String>)> {
    locked(&journal.db, |db| {
        Ok(db.query_row(
            "SELECT state,output FROM turn_step_calls WHERE run=? AND effect_id=?",
            [RUN, effect_id],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)),
        )?)
    })
}

fn effect_phase(journal: &Journal, effect_id: &str) -> Result<String> {
    locked(&journal.db, |db| {
        Ok(db.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect_id], |row| row.get(0))?)
    })
}

/// An approved create into folders that do not exist yet makes them (the card named the full
/// path); a symlinked parent still refuses, and no directory is made through it.
#[tokio::test]
async fn approved_create_makes_missing_parents_but_never_follows_a_symlinked_parent() -> Result<()> {
    for (label, path, delivered) in
        [("create-parents", "data/deep/new.txt", true), ("create-linked", "linked/sub/new.txt", false)]
    {
        let journal = journal(label)?;
        let _workspace = bind_workspace(&journal)?;
        let outside = journal.dir.join("outside");
        std::fs::create_dir_all(&outside)?;
        std::os::unix::fs::symlink(&outside, "linked")?;
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let call = format!(
            r#"{{"call_id":"c1","name":"create_file","arguments":"{{\"path\":\"{path}\",\"content\":\"hello\"}}"}}"#
        );
        let mut adapter = FakeAdapter { script: vec![Box::leak(call.into_boxed_str())], requests: Vec::new() };
        let spec = turn(&journal, &user);
        let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
        let effect_id = &effect_ids[0];
        approve(&journal, effect_id, &effect_digest(&journal, effect_id)?)?;
        let _ = execute(&journal, effect_id);
        if delivered {
            assert_eq!(effect_phase(&journal, effect_id)?, "succeeded", "{path}");
            assert_eq!(std::fs::read_to_string(path)?, "hello");
        } else {
            assert_eq!(effect_phase(&journal, effect_id)?, "refused", "{path}");
            assert!(!outside.join("sub").exists(), "a directory was made through the symlinked parent");
        }
    }
    Ok(())
}

/// Crash cut `published`: the approved write is on disk and its witness is
/// committed, but `effect.succeeded` never reached the journal. Recovery must
/// reconcile from the witness (one `effect.reconciled`), settle the step call
/// as delivered, release the parked turn, and never rewrite the file or
/// re-send step 0.
#[tokio::test]
async fn approved_step_edit_crash_after_publish_reconciles_once() -> Result<()> {
    use crate::effect_delivery::{Checkpoint, Step};
    let journal = journal("crash-published")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(adapter.requests.len(), 1);
    let effect_id = &effect_ids[0];
    let digest = effect_digest(&journal, effect_id)?;
    approve(&journal, effect_id, &digest)?;
    // Execute: the witness commits and the file publishes, then the process dies
    // before the dispatch settlement (`effect.succeeded`) commits.
    let crashed = locked(&journal.db, |db| {
        let Step::Perform(pending) = crate::effect_delivery::execute(db, RUN, effect_id, &|| {})? else {
            anyhow::bail!("expected a pending dispatch");
        };
        let mut commit = |checkpoint: Checkpoint| match checkpoint {
            Checkpoint::Dispatched(_) => anyhow::bail!("crash_after_publish"),
            other => other.commit(db, &|| {}),
        };
        Ok(pending.perform(&mut commit).is_err())
    })?;
    assert!(crashed, "the dispatch settlement must be the crash point");
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "hello");
    assert_eq!(call_state(&journal, effect_id)?.0, "awaiting_approval");
    // The job layer's park row (this harness drives the loop without one).
    locked(&journal.db, |db| {
        db.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?1,?2,1,'r','inkling-2-mini','awaiting_approval')",
            [RUN, TURN],
        )?;
        Ok(())
    })?;
    let sweep = || locked(&journal.db, |db| crate::turn_settlement::sweep_settled_parked_turns(db));
    assert!(sweep()?.is_empty(), "an unreconciled call keeps the turn parked");
    // Restart: recovery reconciles the published write from its witness.
    locked(&journal.db, crate::effect_delivery::recover)?;
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "hello");
    let (state, output) = call_state(&journal, effect_id)?;
    assert_eq!(state, "settled");
    let written = crate::file_restore::sha256_hex("hello");
    assert_eq!(output, Some(format!(r#"{{"status":"complete","output":{{"sha256":"{written}"}}}}"#)));
    let receipt = locked(&journal.db, |db| {
        match crate::effect_delivery::execute(db, RUN, effect_id, &|| {})? {
            Step::Settled(receipt) => Ok(receipt),
            Step::Perform(_) => anyhow::bail!("a reconciled effect must not perform again"),
        }
    })?;
    assert!(matches!(receipt, DeliveryReceipt::Complete { .. }));
    let (reconciled, succeeded) = locked(&journal.db, |db| {
        let count = |kind: &str| -> Result<i64> {
            Ok(db.query_row(
                "SELECT count(*) FROM events WHERE run=? AND kind=? AND json_extract(payload,'$.effect')=?",
                [RUN, kind, effect_id.as_str()],
                |row| row.get(0),
            )?)
        };
        Ok((count("effect.reconciled")?, count("effect.succeeded")?))
    })?;
    assert_eq!((reconciled, succeeded), (1, 0));
    // A second restart is a no-op: nothing pending, the file is not rewritten.
    std::fs::write("notes/new.txt", "owner edit")?;
    locked(&journal.db, crate::effect_delivery::recover)?;
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "owner edit");
    assert_eq!(
        sweep()?,
        vec![crate::step_wake::WakeTurn { run: RUN.to_owned(), turn: TURN.to_owned() }]
    );
    let StepLoopOutcome::Finished(receipt) = drive(&journal.db, &registry, &spec, &mut adapter).await? else {
        anyhow::bail!("expected the turn to continue after reconciliation");
    };
    assert_eq!(receipt.steps.len(), 2);
    assert_eq!(adapter.requests.len(), 2);
    let second = &adapter.requests[1];
    assert!(second.contains(r#""type":"function_call_output","call_id":"c1""#), "{second}");
    Ok(())
}

#[tokio::test]
async fn real_approve_execute_writes_once_across_retry_and_restart() -> Result<()> {
    let journal = journal("real-approve")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    let digest = effect_digest(&journal, &effect_ids[0])?;
    approve(&journal, &effect_ids[0], &digest)?;
    // Approve twice is a no-op.
    approve(&journal, &effect_ids[0], &digest)?;
    // "Restart" between approve and execute.
    locked(&journal.db, crate::effect_delivery::recover)?;
    assert_eq!(call_state(&journal, &effect_ids[0])?.0, "awaiting_approval");
    execute(&journal, &effect_ids[0])?;
    let written = std::fs::read_to_string("notes/new.txt")?;
    assert_eq!(written, "hello");
    // The settlement settled the step call in its own transaction.
    let (state, output) = call_state(&journal, &effect_ids[0])?;
    assert_eq!(state, "settled");
    let written = crate::file_restore::sha256_hex("hello");
    assert_eq!(output, Some(format!(r#"{{"status":"complete","output":{{"sha256":"{written}"}}}}"#)));
    // Retried execute + restart re-render the receipt; the file is not rewritten.
    std::fs::write("notes/new.txt", "owner edit")?;
    execute(&journal, &effect_ids[0])?;
    locked(&journal.db, crate::effect_delivery::recover)?;
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "owner edit");
    // Deny after approve+execute is a typed refusal, never a re-execute.
    let denied = locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_ids[0], &digest).map(|_| ())
    });
    assert!(denied.is_err());
    let StepLoopOutcome::Finished(receipt) = drive(&journal.db, &registry, &spec, &mut adapter).await? else {
        anyhow::bail!("expected the turn to continue after delivery");
    };
    assert_eq!(receipt.steps.len(), 2);
    assert_eq!(adapter.requests.len(), 2);
    Ok(())
}

/// One scripted `replace_file` call, as the provider would send it.
fn replace_call(step: usize, arguments: serde_json::Value) -> Result<&'static str> {
    let call = serde_json::json!({
        "call_id": format!("c{step}"), "name": "replace_file", "arguments": arguments.to_string(),
    });
    Ok(Box::leak(serde_json::to_string(&call)?.into_boxed_str()))
}

/// Drives to the next parked call, approves it as the owner would, and executes it.
async fn approve_next(
    journal: &Journal,
    registry: &ToolRegistry,
    spec: &StepTurn<'_>,
    adapter: &mut FakeAdapter,
) -> Result<String> {
    let effect_ids = parked(drive(&journal.db, registry, spec, adapter).await?)?;
    let effect_id = effect_ids.first().cloned().ok_or_else(|| anyhow::anyhow!("no parked effect"))?;
    approve(journal, &effect_id, &effect_digest(journal, &effect_id)?)?;
    execute(journal, &effect_id)?;
    assert_eq!(effect_phase(journal, &effect_id)?, "succeeded");
    Ok(effect_id)
}

/// SYN-6694 end to end: edit, edit again, then an approved restore card puts back the
/// uncommitted session-start bytes exactly, including how the file ends (no trailing newline,
/// or a doubled one) when the edits ended it differently.
#[tokio::test]
async fn approved_restore_returns_the_file_to_session_start_bytes_exactly() -> Result<()> {
    use crate::file_restore::sha256_hex;
    for (label, start) in [
        ("restore-no-newline", "line one\nline two"),
        ("restore-double-newline", "line one\nline two\n\n"),
        ("restore-crlf", "line one\r\nline two\r\n"),
    ] {
        let journal = journal(label)?;
        let _workspace = bind_workspace(&journal)?;
        let path = "notes/team.py";
        std::fs::write(path, start)?;
        let first = "line one\nline two\n";
        let second = "line one\nline 2\n";
        let script = vec![
            replace_call(1, serde_json::json!({
                "path": path, "content": first, "before": sha256_hex(start), "rewrite": true,
            }))?,
            replace_call(2, serde_json::json!({
                "path": path, "content": second, "before": sha256_hex(first), "rewrite": true,
            }))?,
            replace_call(3, serde_json::json!({
                "path": path, "before": sha256_hex(second), "restore_sha256": sha256_hex(start),
            }))?,
        ];
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut adapter = FakeAdapter { script, requests: Vec::new() };
        let spec = turn(&journal, &user);
        approve_next(&journal, &registry, &spec, &mut adapter).await?;
        assert_eq!(std::fs::read(path)?, first.as_bytes(), "{label}: first edit");
        approve_next(&journal, &registry, &spec, &mut adapter).await?;
        assert_eq!(std::fs::read(path)?, second.as_bytes(), "{label}: second edit");
        let restore = approve_next(&journal, &registry, &spec, &mut adapter).await?;
        // Byte for byte: the session start was never committed; only the run's pre-image held it.
        assert_eq!(std::fs::read(path)?, start.as_bytes(), "{label}: restored bytes");
        assert_eq!(call_state(&journal, &restore)?.0, "settled", "{label}");
    }
    Ok(())
}

/// SYN-6717: the restore card pins `before`; when the file changes after the card is made but
/// before approval, executing it refuses with `target_revision_conflict` and keeps the change.
#[tokio::test]
async fn restore_card_refuses_when_the_file_changed_before_approval() -> Result<()> {
    use crate::file_restore::sha256_hex;
    let journal = journal("restore-pin-conflict")?;
    let _workspace = bind_workspace(&journal)?;
    let path = "notes/team.py";
    let start = "line one\n";
    let edited = "line 1\n";
    let outside = "line one, edited by the owner\n";
    std::fs::write(path, start)?;
    let script = vec![
        replace_call(1, serde_json::json!({
            "path": path, "content": edited, "before": sha256_hex(start), "rewrite": true,
        }))?,
        replace_call(2, serde_json::json!({
            "path": path, "before": sha256_hex(edited), "restore_sha256": sha256_hex(start),
        }))?,
    ];
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script, requests: Vec::new() };
    let spec = turn(&journal, &user);
    approve_next(&journal, &registry, &spec, &mut adapter).await?;
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    let restore = effect_ids.first().cloned().ok_or_else(|| anyhow::anyhow!("no restore card"))?;
    std::fs::write(path, outside)?;
    approve(&journal, &restore, &effect_digest(&journal, &restore)?)?;
    let error = execute(&journal, &restore).err().ok_or_else(|| anyhow::anyhow!("restore over a changed file must refuse"))?;
    let refusal = error
        .downcast_ref::<crate::fault::Refusal>()
        .ok_or_else(|| anyhow::anyhow!("expected a typed Refusal, got {error:?}"))?;
    assert_eq!(serde_json::to_value(refusal)?["code"], "target_revision_conflict");
    assert_eq!(std::fs::read(path)?, outside.as_bytes());
    Ok(())
}

/// SYN-6694 on the recorded Craftax 0.0.5 run, end to end: starting from the saved session-start
/// bytes of `team.py`, the one approved `replace_file` edit applied before the restore (stand-in
/// content; the fixture keeps only its digest) and then the recorded restore to the session-start
/// sha. Recorded, the restore failed "revision unavailable"; today it writes the `.orig` bytes.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn craftax_005_restore_to_session_start_sha_writes_saved_original() -> Result<()> {
    use anyhow::Context;
    use crate::craftax_005_fixture::{SESSION_START_SHA, session_start_team_py};
    use sha2::{Digest, Sha256};
    let sha256_hex = |content: &str| format!("{:x}", Sha256::digest(content.as_bytes()));
    let start = session_start_team_py();
    assert_eq!(sha256_hex(&start), SESSION_START_SHA);
    let journal = journal("craftax-005-restore")?;
    let _workspace = bind_workspace(&journal)?;
    let path = "benchmarks/additions-coop/team.py";
    std::fs::create_dir_all("benchmarks/additions-coop")?;
    std::fs::write(path, &start)?;
    let first = format!("{start}# applied edit (stand-in)\n");
    let script = vec![
        replace_call(1, serde_json::json!({
            "path": path, "content": first, "before": SESSION_START_SHA, "rewrite": true,
        }))?,
        replace_call(2, serde_json::json!({
            "path": path, "before": sha256_hex(&first), "restore_sha256": SESSION_START_SHA,
        }))?,
    ];
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script, requests: Vec::new() };
    let spec = turn(&journal, &user);
    approve_next(&journal, &registry, &spec, &mut adapter).await?;
    assert_eq!(std::fs::read(path)?, first.as_bytes());
    let restore = approve_next(&journal, &registry, &spec, &mut adapter).await
        .with_context(|| format!(
            "recorded restore did not produce an applied approval; recorded_revision_unavailable={}",
            adapter.requests.iter().any(|request| request.contains("recorded_revision_unavailable")),
        ))?;
    assert_eq!(std::fs::read(path)?, start.as_bytes());
    assert_eq!(call_state(&journal, &restore)?.0, "settled");
    Ok(())
}

#[tokio::test]
async fn real_deny_leaves_file_untouched_and_answers_denied() -> Result<()> {
    let journal = journal("real-deny")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    let digest = effect_digest(&journal, &effect_ids[0])?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let (_, wake) = crate::effect_delivery::deny(&tx, RUN, &effect_ids[0], &digest)?;
        tx.commit()?;
        assert!(wake.is_some());
        Ok(())
    })?;
    assert_eq!(call_state(&journal, &effect_ids[0])?, ("settled".to_owned(), Some(DENIED_OUTPUT.to_owned())));
    // Approve after deny is refused; execute after deny is refused.
    assert!(approve(&journal, &effect_ids[0], &digest).is_err());
    assert!(execute(&journal, &effect_ids[0]).is_err());
    assert!(!std::path::Path::new("notes/new.txt").exists());
    assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert!(adapter.requests[1].contains(r#"{\"status\":\"denied\"}"#), "{}", adapter.requests[1]);
    Ok(())
}

#[tokio::test]
async fn cancel_between_steps_sends_nothing_and_denies_pending_approval() -> Result<()> {
    let journal = journal("cancel")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    // Cancelled before the first send: nothing is sent.
    let outcome = drive_cancellable(&journal.db, &registry, &spec, &mut adapter, &|| true).await?;
    assert!(matches!(outcome, StepLoopOutcome::Cancelled { ref denied_effect_ids } if denied_effect_ids.is_empty()));
    assert!(adapter.requests.is_empty());
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(adapter.requests.len(), 1);
    let StepLoopOutcome::Cancelled { denied_effect_ids } =
        drive_cancellable(&journal.db, &registry, &spec, &mut adapter, &|| true).await?
    else {
        anyhow::bail!("expected the turn to cancel");
    };
    assert_eq!(denied_effect_ids, effect_ids);
    assert_eq!(adapter.requests.len(), 1);
    assert_eq!(call_state(&journal, &effect_ids[0])?.0, "settled");
    let digest = effect_digest(&journal, &effect_ids[0])?;
    assert!(approve(&journal, &effect_ids[0], &digest).is_err());
    assert!(!std::path::Path::new("notes/new.txt").exists());
    Ok(())
}

/// SYN-6436, revised by the SYN-6425 decision (side steps carry the class grant intersected
/// with the agent's profile `tools`): today's advisory step runs as `side`, which has no entry in
/// the shipped agent set, so its effective set is empty and it stays one Temper step with no
/// tools, `tool_choice` none, the same output cap as Core (Inkling reasoning shares it; a
/// 160-token cap faulted every staging side step `incomplete_response`) and the side preamble.
#[tokio::test]
async fn side_steps_carry_no_tools_and_finish_in_one_step() -> Result<()> {
    let journal = journal("side")?;
    // The shipped grant is non-empty and the shipped agents are applied: still tool-less.
    locked(&journal.db, |db| seed_agents(db, crate::profile_agents::defaults()?))?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"advise"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter { script: Vec::new(), requests: Vec::new() };
    let spec = StepTurn {
        actor: "side",
        role: StepRole::Side,
        instructions: StepRole::Side.instructions(),
        ..turn(&journal, &user)
    };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    let [request] = adapter.requests.as_slice() else {
        anyhow::bail!("expected one side step, saw {}", adapter.requests.len());
    };
    #[derive(serde::Deserialize)]
    struct SideRequest {
        role: String,
        tools: Vec<Box<RawValue>>,
        tool_choice: String,
        max_output_tokens: u32,
        instructions: String,
    }
    let request: SideRequest = serde_json::from_str(request)?;
    assert_eq!(request.role, "side");
    assert!(request.tools.is_empty());
    assert_eq!(request.tool_choice, "none");
    assert_eq!(request.max_output_tokens, StepRole::Core.max_output_tokens());
    assert_eq!(request.max_output_tokens, 32_768);
    assert_eq!(request.instructions, SIDE_STEP_INSTRUCTIONS);
    Ok(())
}

fn seed_agents(db: &mut Connection, agents: Vec<crate::profile_agents::AgentEntry>) -> Result<()> {
    let tx = db.transaction()?;
    let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
    crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
    tx.commit()?;
    Ok(())
}

#[tokio::test]
async fn scoped_advisor_gets_at_most_one_correction_after_plain_final() -> Result<()> {
    for finishes_on_retry in [false, true] {
        let journal = journal("advisor-typed-finish")?;
        locked(&journal.db, |db| {
            seed_agents(db, crate::profile_agents::defaults()?)?;
            let tx = db.transaction()?;
            let grade = append_test_fact(
                &tx, RUN, "source.fact", journal.cause,
                serde_json::json!({"source":"native-grade","kind":"grade.paired",
                                   "payload":{"pair":{"candidate_hash":"candidate"}}}),
            )?;
            tx.execute(
                "INSERT INTO advice(run,grade,wake,revision,id,state) VALUES(?1,?2,?2,'policy',?3,'running')",
                params![RUN, grade, TURN],
            )?;
            tx.commit()?;
            Ok(())
        })?;
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"review"}"#.to_owned())?;
        let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        let script = if finishes_on_retry {
            vec!["", r#"{"call_id":"review","name":"finish_review","arguments":"{\"outcome\":\"no_change\",\"evidence\":[]}"}"#]
        } else {
            Vec::new()
        };
        let mut adapter = FakeAdapter { script, requests: Vec::new() };
        let spec = StepTurn { actor: "advisor", role: StepRole::Side, ..turn(&journal, &user) };
        let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
        let StepLoopOutcome::Finished(receipt) = outcome else {
            anyhow::bail!("expected the Advisor turn to finish");
        };
        assert_eq!(receipt.steps.len(), if finishes_on_retry { 3 } else { 2 });
        assert!(!adapter.requests[0].contains(ADVISOR_REVIEW_RETRY_INSTRUCTION));
        assert!(adapter.requests[1].contains(ADVISOR_REVIEW_RETRY_INSTRUCTION));
        if finishes_on_retry {
            assert!(!adapter.requests[2].contains(ADVISOR_REVIEW_RETRY_INSTRUCTION));
        }
        locked(&journal.db, |db| {
            assert_eq!(
                db.query_row("SELECT count(*) FROM events WHERE kind=?", [ADVISOR_REVIEW_RETRY],
                              |row| row.get::<_, i64>(0))?, 1
            );
            assert_eq!(
                db.query_row("SELECT count(*) FROM events WHERE kind=?", [crate::review_handoff::FINISHED],
                              |row| row.get::<_, i64>(0))?, i64::from(finishes_on_retry)
            );
            assert_eq!(db.query_row("SELECT count(*) FROM inbox", [], |row| row.get::<_, i64>(0))?, 0);
            Ok(())
        })?;
    }
    Ok(())
}

fn seed_forwarded_advisor_review(journal: &Journal, resolved: bool) -> Result<()> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        // The recommendation that Core forwards: finished, and delivered to Core.
        append_test_fact(&tx, RUN, crate::review_handoff::FINISHED, journal.cause, serde_json::json!({
            "schema_version":1,"outcome":"recommend","review_id":"r","message_seq":17,"recipient":"core"
        }))?;
        tx.execute(
            "INSERT INTO inbox(run,seq,recipient,message,consumed) VALUES(?,17,'core','Add seeds.',?)",
            params![RUN, journal.cause],
        )?;
        crate::journal::append_explicit(
            &tx, RUN, "agent.message", journal.cause,
            serde_json::json!({"from":"core","to":"visualizer","forward_message_seq":17,"review_seq":18}),
            FactMetadata {
                actor: ActorRef::Agent("core"), cause: CauseRef::Turn(TURN),
                subject: SubjectId::Node("visualizer"), turn: Some(TURN), kind_version: 1,
            },
        )?;
        if resolved {
            append_test_fact(&tx, RUN, crate::handoff_disposition::RESOLVED,
                             journal.cause, serde_json::json!({"message_seq":17}))?;
        }
        tx.commit()?;
        Ok(())
    })
}

#[tokio::test]
async fn forwarded_advisor_review_gets_at_most_one_core_correction() -> Result<()> {
    for resolved in [false, true] {
        let journal = journal("core-handoff-closeout")?;
        seed_forwarded_advisor_review(&journal, resolved)?;
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"review"}"#.to_owned())?;
        let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        let mut adapter = FakeAdapter { script: Vec::new(), requests: Vec::new() };
        let spec = turn(&journal, &user);
        for _ in 0..2 {
            assert!(matches!(drive(&journal.db, &registry, &spec, &mut adapter).await?,
                             StepLoopOutcome::Finished(_)));
        }
        assert_eq!(adapter.requests.len(), if resolved { 1 } else { 2 });
        assert!(!adapter.requests[0].contains(CORE_HANDOFF_RETRY_INSTRUCTION));
        if !resolved {
            assert!(adapter.requests[1].contains(CORE_HANDOFF_RETRY_INSTRUCTION));
        }
    }
    Ok(())
}

/// The shipped `manager` entry, renamed to the `side` actor this fixture can open.
fn manager_as_side(tools: Option<&[&str]>) -> Result<Vec<crate::profile_agents::AgentEntry>> {
    let mut manager = crate::profile_agents::defaults()?
        .into_iter()
        .find(|entry| entry.name == "manager")
        .ok_or_else(|| anyhow::anyhow!("shipped defaults lack manager"))?;
    manager.name = "side".to_owned();
    if let Some(tools) = tools {
        manager.tools = tools.iter().map(|tool| (*tool).to_owned()).collect();
        manager.grants.manage_monitors = false;
    }
    Ok(vec![manager])
}

#[derive(serde::Deserialize)]
struct OfferedSide {
    tools: Vec<NamedTool>,
    tool_choice: String,
    max_output_tokens: u32,
}

#[derive(serde::Deserialize)]
struct NamedTool {
    name: String,
}

/// SYN-6425 decision: a Manager side step carries exactly the `sideagent` grant intersected with
/// its profile `tools` (read_file and count_bytes are workspace tools outside the grant), with
/// `tool_choice` auto and the step output cap.
#[tokio::test]
async fn manager_side_step_carries_exactly_its_intersected_tools() -> Result<()> {
    // Guard: advertising the class grant alone adds set_workflow_status/hide_monitor/
    // open_side_agent_panel; advertising the profile list alone adds read_file/count_bytes.
    let journal = journal("side-manager")?;
    locked(&journal.db, |db| seed_agents(db, manager_as_side(None)?))?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter { script: Vec::new(), requests: Vec::new() };
    let spec = StepTurn { actor: "side", role: StepRole::Side, instructions: StepRole::Side.instructions(), ..turn(&journal, &user) };
    drive(&journal.db, &registry, &spec, &mut adapter).await?;
    let request: OfferedSide = serde_json::from_str(&adapter.requests[0])?;
    let mut names: Vec<String> = request.tools.into_iter().map(|tool| tool.name).collect();
    names.sort();
    let mut expected = [
        "cancel_wake", "monitor_create", "monitor_delete", "monitor_list", "monitor_update",
        "notify_user", "queue_to", "read_journal", "schedule_wake",
        "playbook_append_lesson", "playbook_revise", "playbook_rollback", // lane:playbook
    ];
    expected.sort();
    assert_eq!(names, expected);
    assert_eq!(request.tool_choice, "auto");
    assert_eq!(request.max_output_tokens, StepRole::Core.max_output_tokens());
    Ok(())
}

/// A side step's call outside its effective set is a typed refusal the model sees: an agent tool
/// granted to the class but not in the entry's `tools` is `tool_not_granted`; a workspace tool is
/// `tool_unavailable`. An in-set call dispatches.
#[tokio::test]
async fn side_step_call_outside_its_effective_set_is_refused_typed() -> Result<()> {
    // Guard: dropping the `side_tools` check in `dispatch_calls` lets read_journal dispatch
    // (class-granted); dropping the workspace check runs read_file.
    let journal = journal("side-refuse")?;
    locked(&journal.db, |db| seed_agents(db, manager_as_side(Some(&["notify_user"]))?))?;
    // notify_user appends a turn-scoped fact; the side turn must exist.
    locked(&journal.db, |db| {
        db.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", rusqlite::params![RUN, TURN, journal.cause])?;
        Ok(())
    })?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter {
        script: vec![concat!(
            r#"{"call_id":"c1","name":"read_journal","arguments":"{\"kinds\":[],\"since\":0}"},"#,
            r#"{"call_id":"c2","name":"read_file","arguments":"{\"path\":\"a\"}"},"#,
            r#"{"call_id":"c3","name":"notify_user","arguments":"{\"text\":\"hi\",\"level\":\"info\"}"}"#,
        )],
        requests: Vec::new(),
    };
    let spec = StepTurn { actor: "side", role: StepRole::Side, instructions: StepRole::Side.instructions(), ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    let outputs: Vec<(String, Option<String>)> = locked(&journal.db, |db| {
        let mut statement = db.prepare("SELECT call_id,output FROM turn_step_calls WHERE run=? ORDER BY call_id")?;
        let rows = statement
            .query_map([RUN], |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows)
    })?;
    assert_eq!(outputs[0], ("c1".to_owned(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#.to_owned())));
    assert_eq!(outputs[1], ("c2".to_owned(), Some(r#"{"status":"refused","code":"tool_unavailable"}"#.to_owned())));
    assert!(outputs[2].1.as_deref().is_some_and(|out| !out.contains("refused")), "{outputs:?}");
    Ok(())
}

/// A workspace policy that grants the `sideagent` class `read_file`, for an agent whose entry
/// lists it, offers exactly that tool and runs it on a workspace-relative path. An absolute path
/// is `tool_not_granted` (the 2026-12-10 outside-read ruling covers Core and delegates, not side
/// agents) and a write tool stays `tool_unavailable`, granted or not.
#[tokio::test]
async fn side_step_granted_read_file_reads_relative_workspace_paths_only() -> Result<()> {
    // Guard: dropping `is_side_read_tool` from `side_definitions` offers nothing; dropping the
    // absolute-path check in `dispatch_calls` reads (or proposes) the outside file; letting a
    // `..` component through `files::validate_target` reads the file above the workspace.
    let journal = journal("side-read")?;
    std::fs::write(
        journal.dir.join("synth-code.toml"),
        crate::agent_tools::policy_with_side_grant(r#""read_file", "create_file""#)?,
    )?;
    let _workspace = bind_workspace(&journal)?;
    std::fs::write(std::env::current_dir()?.join("notes").join("record.md"), "a dated record line\n")?;
    let outside = journal.dir.join("outside.md");
    std::fs::write(&outside, "outside the workspace\n")?;
    // A relative path that climbs out of the workspace names a real file, so only the shared
    // target check (no `.`-led component) stands between the side step and its content.
    let above = std::env::current_dir()?.join("..").join("above.md");
    std::fs::write(&above, "above the workspace\n")?;
    locked(&journal.db, |db| seed_agents(db, manager_as_side(Some(&["read_file", "create_file"]))?))?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let absolute = serde_json::json!({ "path": outside.display().to_string() }).to_string();
    let call = |id: &str, name: &str, arguments: &str| {
        serde_json::json!({ "call_id": id, "name": name, "arguments": arguments }).to_string()
    };
    let script = [
        call("c1", "read_file", r#"{"path":"notes/record.md"}"#),
        call("c2", "read_file", &absolute),
        call("c3", "create_file", r#"{"path":"notes/new.md","content":"x"}"#),
        call("c4", "read_file", r#"{"path":"../above.md"}"#),
        call("c5", "read_file", r#"{"path":"notes/../../above.md"}"#),
    ]
    .join(",");
    let mut adapter = FakeAdapter { script: vec![Box::leak(script.into_boxed_str())], requests: Vec::new() };
    let spec = StepTurn { actor: "side", role: StepRole::Side, instructions: StepRole::Side.instructions(), ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    let request: OfferedSide = serde_json::from_str(&adapter.requests[0])?;
    let names: Vec<String> = request.tools.into_iter().map(|tool| tool.name).collect();
    assert_eq!(names, ["read_file"]);
    let outputs: Vec<(String, Option<String>)> = locked(&journal.db, |db| {
        let mut statement = db.prepare("SELECT call_id,output FROM turn_step_calls WHERE run=? ORDER BY call_id")?;
        let rows = statement
            .query_map([RUN], |row| Ok((row.get::<_, String>(0)?, row.get::<_, Option<String>>(1)?)))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows)
    })?;
    assert!(outputs[0].1.as_deref().is_some_and(|out| out.contains("a dated record line")), "{outputs:?}");
    assert_eq!(outputs[1], ("c2".to_owned(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#.to_owned())));
    assert_eq!(outputs[2], ("c3".to_owned(), Some(r#"{"status":"refused","code":"tool_unavailable"}"#.to_owned())));
    assert!(!std::env::current_dir()?.join("notes").join("new.md").exists());
    for (id, output) in &outputs[3..] {
        assert_eq!(output.as_deref(), Some(r#"{"status":"refused","code":"invalid_target"}"#), "{id}");
    }
    std::fs::remove_file(&above)?;
    Ok(())
}

/// Manual mode reads an outside-workspace file directly: no approval card, the content reaches
/// the next step (owner ruling 2026-12-10, Codex's default; SYN-6688).
#[tokio::test]
async fn manual_mode_reads_outside_files_without_a_card() -> Result<()> {
    let journal = journal("external-manual")?;
    let _workspace = bind_workspace(&journal)?;
    let outside = journal.dir.join("outside.toml");
    std::fs::write(&outside, "mode = manual_approved_payload\n")?;
    let call_json = serde_json::json!({
        "call_id": "c1",
        "name": "read_file",
        "arguments": serde_json::json!({"path": outside.to_string_lossy()}).to_string(),
    })
    .to_string();
    let call_static: &'static str = Box::leak(call_json.into_boxed_str());
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"read outside"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![call_static], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "the outside read should not park the turn");
    assert_eq!(adapter.requests.len(), 2);
    assert!(adapter.requests[1].contains("mode = manual_approved_payload"), "{}", adapter.requests[1]);
    let proposed: i64 = locked(&journal.db, |db| {
        Ok(db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='effect.proposed'", [RUN], |row| row.get(0))?)
    })?;
    assert_eq!(proposed, 0);
    Ok(())
}

fn append_reserved(journal: &Journal, role: &str, workspace_write: bool) -> Result<i64> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let seq = crate::journal::append_explicit(
            &tx,
            RUN,
            "turn.reserved",
            journal.cause,
            serde_json::json!({"role": role, "workspace_write": workspace_write}),
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine,
                cause: crate::run_facts::CauseRef::Turn(TURN),
                subject: crate::run_facts::SubjectId::Turn(TURN),
                turn: Some(TURN),
                kind_version: 1,
            },
        )?;
        tx.commit()?;
        Ok(seq)
    })
}

/// Beta YOLO mode auto-approves core workspace writes without pausing on approval modals,
/// recording explicit `yolo_policy` approval facts; the outside-workspace read after it needs no
/// approval at all (owner ruling 2026-12-10, SYN-6688).
/// Public edition NEVER auto-approves, even if a stored reservation sets `workspace_write: true`.
#[tokio::test]
async fn yolo_mode_auto_approves_core_effects_in_beta_and_parks_in_public() -> Result<()> {
    let journal = journal("yolo-core")?;
    let _workspace = bind_workspace(&journal)?;
    let outside = journal.dir.join("external.toml");
    std::fs::write(&outside, "secret = yolo_read_ok\n")?;
    let reservation = append_reserved(&journal, "core", true)?;
    let read_call = serde_json::json!({
        "call_id": "c2",
        "name": "read_file",
        "arguments": serde_json::json!({"path": outside.to_string_lossy()}).to_string(),
    })
    .to_string();
    let read_static: &'static str = Box::leak(read_call.into_boxed_str());
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"go"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE, read_static], requests: Vec::new() };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    #[cfg(feature = "public-edition")]
    {
        let effect_ids = parked(outcome)?;
        assert_eq!(effect_ids.len(), 1);
    }
    #[cfg(not(feature = "public-edition"))]
    {
        assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
        assert_eq!(std::fs::read_to_string("notes/new.txt")?, "hello");
        assert_eq!(adapter.requests.len(), 3);
        assert!(adapter.requests[2].contains("secret = yolo_read_ok"), "{}", adapter.requests[2]);
        let actors: Vec<String> = locked(&journal.db, |db| {
            let mut stmt = db.prepare(
                "SELECT json_extract(payload,'$.actor') FROM events WHERE run=? AND kind='effect.approved' ORDER BY seq",
            )?;
            let rows = stmt
                .query_map([RUN], |row| row.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            Ok(rows)
        })?;
        assert_eq!(actors, vec!["yolo_policy".to_owned()]);
    }
    Ok(())
}

const READ_ONLY_COMMAND: &str = r#"{"call_id":"c1","name":"command_run","arguments":"{\"argv\":[\"true\"],\"command\":null,\"cwd\":\".\",\"timeout_seconds\":60,\"writes\":[],\"network\":\"off\"}"}"#;
const WRITING_COMMAND: &str = r#"{"call_id":"c1","name":"command_run","arguments":"{\"argv\":[\"true\"],\"command\":null,\"cwd\":\".\",\"timeout_seconds\":60,\"writes\":[\"out\"],\"network\":\"off\"}"}"#;

fn approval_actors(journal: &Journal) -> Result<Vec<String>> {
    locked(&journal.db, |db| {
        let mut stmt = db.prepare(
            "SELECT json_extract(payload,'$.actor') FROM events WHERE run=? AND kind='effect.approved' ORDER BY seq",
        )?;
        let rows = stmt.query_map([RUN], |row| row.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(rows)
    })
}

/// Owner, 2026-12-11: a read-only `command_run` (writes=[], network off) starts without a
/// card, in both editions, and the turn steps on instead of parking.
#[tokio::test]
async fn a_read_only_command_runs_without_a_card() -> Result<()> {
    let journal = journal("read-only-command")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"inspect"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![READ_ONLY_COMMAND], requests: Vec::new() };
    let turn = turn(&journal, &user);
    let phase = Phase {
        turn: std::sync::Arc::new(OwnedStepTurn::new(&turn)),
        registry: registry.clone(),
    };
    run_step(&journal.db, &phase, 0, &mut adapter).await?;
    // Read the committed proposal before the delivery loop can start the job.
    // In the old two-transaction flow this made a real owner card visible.
    locked(&journal.db, |db| {
        let action = {
            let tx = db.transaction()?;
            next_action(&tx, RUN, TURN)?
        };
        let NextAction::DispatchCalls { step, cause, calls } = action else {
            anyhow::bail!("expected read-only command dispatch");
        };
        dispatch_calls(db, &registry, &turn, step, cause, &calls)?;
        let pending: i64 = db.query_row(
            "SELECT COUNT(*) FROM effects WHERE run=? AND phase='proposed'",
            [RUN],
            |row| row.get(0),
        )?;
        assert_eq!(pending, 0, "the owner sees no pending card after commit");
        Ok(())
    })?;
    assert_eq!(approval_actors(&journal)?, vec![crate::effect_delivery::READ_ONLY_COMMAND_ACTOR.to_owned()]);
    let outcome = drive(&journal.db, &registry, &turn, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)), "a read-only command never parks");
    assert_eq!(adapter.requests.len(), 2);
    assert_eq!(approval_actors(&journal)?, vec![crate::effect_delivery::READ_ONLY_COMMAND_ACTOR.to_owned()]);
    Ok(())
}

/// A command that writes still waits for the owner's card, in both editions.
#[tokio::test]
async fn a_writing_command_still_parks_for_the_owner() -> Result<()> {
    let journal = journal("writing-command")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"build"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![WRITING_COMMAND], requests: Vec::new() };
    let effect_ids = parked(drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?)?;
    assert_eq!(effect_ids.len(), 1);
    assert!(approval_actors(&journal)?.is_empty(), "nothing approved it");
    Ok(())
}

/// Guard: without the newest profile in `turn_workspace_write` the running turn goes on under YOLO.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn a_running_turn_asks_again_once_the_owner_left_yolo() -> Result<()> {
    let journal = journal("yolo-left")?;
    let _workspace = bind_workspace(&journal)?;
    choose(&journal, "yolo")?;
    let reservation = append_reserved(&journal, "core", true)?;
    locked(&journal.db, |db| {
        db.execute("INSERT INTO jobs(run,id,phase) VALUES(?1,'other-job','running')", [RUN])?;
        Ok(())
    })?;
    choose(&journal, "manual")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"go"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    let card = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(card.len(), 1);
    // The turn is taken up again, as after a restart: the card still waits for the owner.
    assert_eq!(parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?, card);
    assert_eq!(approvals(&journal)?, 0);
    Ok(())
}

/// YOLO and back while a card waits: the card is the owner's to answer, before and after.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn a_card_that_waits_is_not_answered_by_a_change_of_the_mode() -> Result<()> {
    let journal = journal("yolo-card")?;
    let _workspace = bind_workspace(&journal)?;
    choose(&journal, "manual")?;
    let reservation = append_reserved(&journal, "core", false)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"go"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    let card = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    for mode in ["yolo", "manual"] {
        choose(&journal, mode)?;
        assert_eq!(parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?, card, "{mode}");
        assert_eq!(approvals(&journal)?, 0, "{mode}");
    }
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
fn choose(journal: &Journal, permissions: &str) -> Result<()> {
    let profile = serde_json::from_value(serde_json::json!({
        "protocol": 1, "core": "inkling-2-mini", "side": "inkling-2-mini", "wake": "manual", "permissions": permissions,
    }))?;
    locked(&journal.db, |db| crate::profiles::configure(db, RUN, profile, None).map(drop))
}

#[cfg(not(feature = "public-edition"))]
fn approvals(journal: &Journal) -> Result<i64> {
    locked(&journal.db, |db| {
        Ok(db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='effect.approved'", [RUN], |row| row.get(0))?)
    })
}

/// Delegated turns never receive YOLO auto-approval even if a reservation carries `workspace_write`.
#[tokio::test]
async fn delegated_turn_never_gets_yolo_auto_approve() -> Result<()> {
    let journal = journal("yolo-delegate")?;
    let _workspace = bind_workspace(&journal)?;
    locked(&journal.db, |db| {
        crate::topology::spawn(db, RUN, "worker", "core", crate::topology::NodeKind::Subagent, "work")?;
        Ok(())
    })?;
    let reservation = append_reserved(&journal, "worker", true)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"work"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = StepTurn {
        actor: "worker",
        role: StepRole::Delegate,
        cause: reservation,
        ..turn(&journal, &user)
    };
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(effect_ids.len(), 1);
    Ok(())
}

/// SYN-6492: the per-agent list binds on the tool-loop path too. The same Manager entry running
/// as a delegate (e.g. disabled, so `run_step_role` does not make it a side step) skips the side
/// step's `side_tools` filter, so only the registry's grant check can refuse it; it must check
/// the entry's `tools`, not the class grant alone.
#[tokio::test]
async fn manager_on_the_tool_loop_is_refused_unlisted_agent_tool() -> Result<()> {
    // Guard: `agent_tools::check_grant` reading `granted` (class only) dispatches the call.
    let journal = journal("delegate-manager-allowlist")?;
    let manager = manager_as_side(Some(&["notify_user"]))?;
    locked(&journal.db, |db| seed_agents(db, manager))?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", rusqlite::params![RUN, TURN, journal.cause])?;
        let granted = crate::agent_tools::granted(&tx, RUN, "side")?;
        anyhow::ensure!(granted.iter().any(|tool| tool == "read_journal"), "class grant lacks the tool: {granted:?}");
        tx.commit()?;
        Ok(())
    })?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter {
        script: vec![r#"{"call_id":"c1","name":"read_journal","arguments":"{\"kinds\":[],\"since\":0}"}"#],
        requests: Vec::new(),
    };
    let spec = StepTurn { actor: "side", role: StepRole::Delegate, instructions: StepRole::Delegate.instructions(), ..turn(&journal, &user) };
    drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(!adapter.requests[0].contains("\"read_journal\""), "offered to the manager");
    assert!(adapter.requests[0].contains("\"notify_user\""), "missing allowed tool");
    let output: Option<String> = locked(&journal.db, |db| {
        Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=? AND call_id='c1'", [RUN], |row| row.get(0))?)
    })?;
    assert_eq!(output.as_deref(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#));
    Ok(())
}

/// SYN-6492: the shipped Manager is refused `hillclimb_evidence` when it calls it, not only left
/// out of its offered tools. The `sideagent` class grant includes the tool and a run is bound, so
/// only the Manager entry's `tools` can refuse it, and nothing is read.
#[tokio::test]
async fn manager_is_refused_hillclimb_evidence_even_with_a_bound_run() -> Result<()> {
    // Guard: dropping the `side_tools` check in `dispatch_calls` lets the class grant dispatch
    // it, and the bound run makes the call complete instead of `run_out_of_scope`.
    let journal = journal("side-manager-evidence")?;
    let manager = manager_as_side(None)?;
    assert!(!manager[0].tools.iter().any(|tool| tool == "hillclimb_evidence"), "shipped manager lists the tool");
    locked(&journal.db, |db| seed_agents(db, manager))?;
    let evidence = journal.dir.join("evidence");
    std::fs::create_dir_all(&evidence)?;
    std::fs::write(evidence.join("glyph.ndjson"), "{\"seq\":14,\"kind\":\"judgment\"}\n")?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", rusqlite::params![RUN, TURN, journal.cause])?;
        let scope = crate::agent_tools::evidence::Scope { hillclimb_run: "hc-run".into(), directory: evidence.clone() };
        crate::agent_tools::evidence::bind(&tx, RUN, &scope)?;
        let granted = crate::agent_tools::granted(&tx, RUN, "side")?;
        anyhow::ensure!(granted.iter().any(|tool| tool == "hillclimb_evidence"), "class grant lacks the tool: {granted:?}");
        tx.commit()?;
        Ok(())
    })?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter {
        script: vec![r#"{"call_id":"c1","name":"hillclimb_evidence","arguments":"{\"query\":\"cite_seq\",\"seq\":14}"}"#],
        requests: Vec::new(),
    };
    let spec = StepTurn { actor: "side", role: StepRole::Side, instructions: StepRole::Side.instructions(), ..turn(&journal, &user) };
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    let offered: OfferedSide = serde_json::from_str(&adapter.requests[0])?;
    assert!(!offered.tools.iter().any(|tool| tool.name == "hillclimb_evidence"), "offered to the manager");
    let output: Option<String> = locked(&journal.db, |db| {
        Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=? AND call_id='c1'", [RUN], |row| row.get(0))?)
    })?;
    assert_eq!(output.as_deref(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#));
    Ok(())
}

/// SYN-6492: the per-agent list binds on the tool-loop path too. The same Manager entry running
/// as a delegate (e.g. disabled, so `run_step_role` does not make it a side step) skips the side
/// step's `side_tools` filter, so only the registry's grant check can refuse it; it must check
/// the entry's `tools`, not the class grant alone.
#[tokio::test]
async fn manager_on_the_tool_loop_is_refused_hillclimb_evidence() -> Result<()> {
    // Guard: `agent_tools::check_grant` reading `granted` (class only) dispatches the call.
    let journal = journal("delegate-manager-evidence")?;
    let manager = manager_as_side(None)?;
    locked(&journal.db, |db| seed_agents(db, manager))?;
    let evidence = journal.dir.join("evidence");
    std::fs::create_dir_all(&evidence)?;
    std::fs::write(evidence.join("glyph.ndjson"), "{\"seq\":14,\"kind\":\"judgment\"}\n")?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", rusqlite::params![RUN, TURN, journal.cause])?;
        let scope = crate::agent_tools::evidence::Scope { hillclimb_run: "hc-run".into(), directory: evidence.clone() };
        crate::agent_tools::evidence::bind(&tx, RUN, &scope)?;
        let granted = crate::agent_tools::granted(&tx, RUN, "side")?;
        anyhow::ensure!(granted.iter().any(|tool| tool == "hillclimb_evidence"), "class grant lacks the tool: {granted:?}");
        tx.commit()?;
        Ok(())
    })?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"tick"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter {
        script: vec![r#"{"call_id":"c1","name":"hillclimb_evidence","arguments":"{\"query\":\"cite_seq\",\"seq\":14}"}"#],
        requests: Vec::new(),
    };
    let spec = StepTurn { actor: "side", role: StepRole::Delegate, instructions: StepRole::Delegate.instructions(), ..turn(&journal, &user) };
    drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(!adapter.requests[0].contains("\"hillclimb_evidence\""), "offered to the manager");
    let output: Option<String> = locked(&journal.db, |db| {
        Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=? AND call_id='c1'", [RUN], |row| row.get(0))?)
    })?;
    assert_eq!(output.as_deref(), Some(r#"{"status":"refused","code":"tool_not_granted"}"#));
    Ok(())
}

/// SYN-6539: when a turn faults (`jobs.phase='unknown'`, inferred `tool.finished` `incomplete`,
/// `turn.finished`) while its approved effect is still `dispatching`, startup
/// `effect_delivery::recover` reconciles the effect and settles `turn_step_calls` idempotently
/// instead of aborting daemon startup with `Tool refuses finish from finished`.
#[tokio::test]
async fn recover_reconciles_dispatching_effect_after_inferred_incomplete_tool_finish() -> Result<()> {
    use crate::effect_delivery::{Checkpoint, Step};
    let journal = journal("syn6539-recover")?;
    let _workspace = bind_workspace(&journal)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = FakeAdapter { script: vec![CREATE], requests: Vec::new() };
    let spec = turn(&journal, &user);
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    let effect_id = &effect_ids[0];
    let digest = effect_digest(&journal, effect_id)?;
    approve(&journal, effect_id, &digest)?;
    let crashed = locked(&journal.db, |db| {
        let Step::Perform(pending) = crate::effect_delivery::execute(db, RUN, effect_id, &|| {})? else {
            anyhow::bail!("expected a pending dispatch");
        };
        let mut commit = |checkpoint: Checkpoint| match checkpoint {
            Checkpoint::Dispatched(_) => anyhow::bail!("crash_after_publish"),
            other => other.commit(db, &|| {}),
        };
        Ok(pending.perform(&mut commit).is_err())
    })?;
    assert!(crashed);
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        tx.execute(
            "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?1,?2,?3,'r','chatgpt-subscription','unknown')",
            rusqlite::params![RUN, TURN, journal.cause],
        )?;
        crate::turn_facts::TurnFacts {
            tx: &tx,
            run: RUN,
            turn: TURN,
            reservation: journal.cause,
            provider: "chatgpt-subscription",
            role: "core",
        }
        .close_open_tools(false)?;
        crate::journal::append_explicit(
            &tx,
            RUN,
            "turn.finished",
            journal.cause,
            serde_json::json!({"outcome":{"kind":"failed"},"provider":"chatgpt-subscription","role":"core","message_ids":[]}),
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine,
                cause: crate::run_facts::CauseRef::Turn(TURN),
                subject: crate::run_facts::SubjectId::Turn(TURN),
                turn: Some(TURN),
                kind_version: 1,
            },
        )?;
        tx.commit()?;
        Ok(())
    })?;
    locked(&journal.db, crate::effect_delivery::recover)?;
    locked(&journal.db, crate::effect_delivery::recover)?;
    assert_eq!(call_state(&journal, effect_id)?.0, "settled");
    let (effect_phase, step_state, tool_finishes): (String, String, i64) = locked(&journal.db, |db| {
        Ok((
            db.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect_id.as_str()], |r| r.get(0))?,
            db.query_row("SELECT state FROM turn_steps WHERE run=? AND turn=? AND step=0", [RUN, TURN], |r| r.get(0))?,
            db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='tool.finished'", [RUN], |r| r.get(0))?,
        ))
    })?;
    assert_eq!(effect_phase, "succeeded");
    assert_eq!(step_state, "closed");
    assert_eq!(tool_finishes, 1);
    let wakes = locked(&journal.db, |db| crate::turn_settlement::sweep_settled_parked_turns(db))?;
    assert!(wakes.is_empty(), "aborted unknown turn must not be woken: {wakes:?}");
    Ok(())
}

// lane:steerstep
#[path = "step_inbox_tests.rs"]
mod step_inbox_tests;

/// A long turn's adapter reports input near Inkling's window at steps 9 and 10.
#[derive(Default)]
struct LongTurnAdapter {
    empty_checkpoint: bool,
    plain_answer_step: Option<usize>,
    requests: Vec<serde_json::Value>,
}

impl StepTransport for LongTurnAdapter {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let body: serde_json::Value = serde_json::from_str(request.get())?;
        let step = self.requests.len();
        let checkpoint = body["tool_choice"] == "none";
        let model = body["model"].as_str().unwrap_or(crate::step_receipt::STEP_MODEL).to_owned();
        self.requests.push(body);
        let (text, calls) = match step {
            _ if checkpoint => ("Checkpoint: goal hi. Next: call no_such_tool once, then answer.".to_owned(), String::new()),
            _ if self.plain_answer_step == Some(step) => (format!("said {step}"), String::new()),
            0..=11 => (format!("said {step}"), format!(r#"{{"call_id":"c{step}","name":"no_such_tool","arguments":"{{}}"}}"#)),
            _ => ("final answer".to_owned(), String::new()),
        };
        let input_tokens = match step {
            0..=8 => 90_000,
            9 | 10 => 200_000,
            _ => 3_000,
        };
        let messages = if checkpoint && self.empty_checkpoint {
            String::new()
        } else {
            serde_json::json!({
                "message_id": format!("m{step}"), "index": 0, "phase": "final",
                "text": text, "stream_final": true,
            }).to_string()
        };
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"{model}","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{messages}],"usage":{{"input_tokens":{input_tokens},"output_tokens":40,"total_tokens":{input_tokens}}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// Owner, 2026-12-11: near the window the loop sends a checkpoint step (tools kept, `tool_choice`
/// none, the instruction last), its call-less answer does not finish the turn, the next step
/// starts from the checkpoint, and the turn's answer is its last step's, never the checkpoint.
#[tokio::test]
async fn a_long_turn_checkpoints_and_continues_to_its_own_answer() -> Result<()> {
    let journal = journal("long-turn")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = LongTurnAdapter::default();
    let spec = turn(&journal, &user);
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    let StepLoopOutcome::Finished(receipt) = outcome else {
        anyhow::bail!("expected the turn to finish");
    };
    assert_eq!(adapter.requests.len(), 13);
    let checkpoint = &adapter.requests[10];
    assert_eq!(checkpoint["tool_choice"], "none");
    assert!(checkpoint["tools"].as_array().is_some_and(|tools| !tools.is_empty()), "{checkpoint}");
    let last = checkpoint["input"].as_array().and_then(|input| input.last()).cloned().unwrap_or_default();
    assert_eq!(last["content"], crate::step_context::CHECKPOINT_INSTRUCTION);
    for (step, request) in adapter.requests.iter().enumerate() {
        assert_eq!(request["tool_choice"] == "none", step == 10, "step {step}");
    }
    let after = &adapter.requests[11];
    let input = after["input"].as_array().cloned().unwrap_or_default();
    assert_eq!(input.len(), 2, "{after}");
    assert_eq!(input[0]["content"], "hi");
    assert_eq!(
        input[1]["content"],
        crate::step_context::checkpoint_message("Checkpoint: goal hi. Next: call no_such_tool once, then answer.")
    );
    assert_eq!(receipt.steps.len(), 13);
    let answer = serde_json::to_string(&receipt.messages)?;
    assert!(answer.contains("final answer") && !answer.contains("Checkpoint:"), "{answer}");
    // Resume after finish re-sends nothing.
    let again = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(again, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.requests.len(), 13);
    Ok(())
}

#[tokio::test]
async fn core_withdrawal_refuses_the_step_after_a_context_checkpoint() -> Result<()> {
    struct WithdrawAfterCheckpoint<'a> {
        inner: LongTurnAdapter,
        journal: &'a Journal,
    }

    impl StepTransport for WithdrawAfterCheckpoint<'_> {
        async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
            let receipt = self.inner.send(request, idempotency_key).await?;
            if self.inner.requests.len() == 11 {
                assert_eq!(self.inner.requests[10]["checkpoint_request"], true);
                locked(&self.journal.db, |db| crate::model_catalog::withdraw_core_for_test(
                    db, RUN, "inkling-2-mini", crate::step_receipt::STEP_MODEL,
                ))?;
            }
            Ok(receipt)
        }
    }

    let journal = journal("withdraw-after-checkpoint")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = WithdrawAfterCheckpoint { inner: LongTurnAdapter::default(), journal: &journal };
    let spec = turn(&journal, &user);
    let error = drive(&journal.db, &registry, &spec, &mut adapter).await.err()
        .ok_or_else(|| anyhow::anyhow!("withdrawn Core model continued past the checkpoint"))?;
    assert_eq!(
        error.downcast_ref::<crate::fault::Refusal>().map(|refusal| refusal.failed_check),
        Some("model_dispatch_authorized"),
    );
    assert_eq!(adapter.inner.requests.len(), 11);
    locked(&journal.db, |db| {
        let next_step_exists: bool = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=?1 AND turn=?2 AND step=11)",
            [RUN, TURN],
            |row| row.get(0),
        )?;
        assert!(!next_step_exists);
        Ok(())
    })
}

#[tokio::test]
async fn an_empty_checkpoint_receipt_continues_without_erasing_context() -> Result<()> {
    let journal = journal("empty-checkpoint-transport")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = LongTurnAdapter { empty_checkpoint: true, ..LongTurnAdapter::default() };
    let outcome = drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?;
    let StepLoopOutcome::Finished(receipt) = outcome else {
        anyhow::bail!("expected the turn to finish");
    };
    assert_eq!(adapter.requests.len(), 13);
    assert_eq!(adapter.requests[10]["checkpoint_request"], true);
    assert_eq!(adapter.requests[11]["tool_choice"], "auto");
    let input = serde_json::to_string(&adapter.requests[11]["input"])?;
    assert!(input.contains("said 0") && !input.contains("Your checkpoint of them follows"));
    assert!(receipt.steps[10].messages.is_empty());
    let answer = serde_json::to_string(&receipt.messages)?;
    assert!(answer.contains("final answer"), "{answer}");
    Ok(())
}

#[tokio::test]
async fn core_handoff_retry_keeps_tools_and_defers_checkpoint() -> Result<()> {
    let journal = journal("core-handoff-checkpoint")?;
    seed_forwarded_advisor_review(&journal, false)?;
    let user = to_raw_value(&serde_json::json!({"type":"message","role":"user","content":"review"}))?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = LongTurnAdapter { plain_answer_step: Some(9), ..LongTurnAdapter::default() };
    let outcome = drive(&journal.db, &registry, &turn(&journal, &user), &mut adapter).await?;
    let StepLoopOutcome::Finished(receipt) = outcome else {
        anyhow::bail!("expected the turn to finish");
    };

    assert_eq!(adapter.requests.len(), 13);
    let retry = &adapter.requests[10];
    assert_eq!(retry["tool_choice"], "auto", "the Core handoff retry needs tools");
    assert_eq!(retry["checkpoint_request"], serde_json::Value::Null);
    assert_eq!(retry["instructions"], format!("be brief\n\n{CORE_HANDOFF_RETRY_INSTRUCTION}"));
    let tools = retry["tools"].as_array().ok_or_else(|| anyhow::anyhow!("expected retry tools"))?;
    assert!(tools.iter().any(|tool| tool["name"] == "resolve_handoff"));

    let checkpoint = &adapter.requests[11];
    assert_eq!(checkpoint["tool_choice"], "none");
    assert_eq!(checkpoint["checkpoint_request"], true);
    assert_eq!(checkpoint["instructions"], "be brief");
    let after = &adapter.requests[12];
    assert_eq!(after["tool_choice"], "auto");
    assert_eq!(after["instructions"], "be brief");
    let answer = serde_json::to_string(&receipt.messages)?;
    assert!(answer.contains("final answer"), "{answer}");
    Ok(())
}

#[tokio::test]
async fn hosted_ember_checkpoints_on_bytes_before_the_reported_token_trigger() -> Result<()> {
    let journal = journal("ember-byte-pressure")?;
    let user = crate::step_surface::user_input(&"é".repeat(100_000))?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = LongTurnAdapter::default();
    let mut spec = turn(&journal, &user);
    spec.model = "ember-1.1";
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.requests[7]["tool_choice"], "auto");
    assert_eq!(adapter.requests[8]["tool_choice"], "none");
    assert_eq!(adapter.requests[8]["checkpoint_request"], true);
    assert_eq!(adapter.requests[9]["tool_choice"], "auto");
    locked(&journal.db, |db| {
        let payload: String = db.query_row(
            "SELECT payload FROM events WHERE run=? AND kind=?",
            params![RUN, crate::step_context::CHECKPOINT_REQUESTED],
            |row| row.get(0),
        )?;
        let payload: serde_json::Value = serde_json::from_str(&payload)?;
        assert!(payload["projected_input_tokens"].as_u64().is_some_and(|count| count < 96_000));
        assert!(payload["projected_input_bytes"].as_u64().is_some_and(|count| count > 200_000));
        Ok(())
    })?;
    Ok(())
}

#[path = "completed_empty_step_tests.rs"]
mod completed_empty_step_tests;


#[cfg(feature = "public-edition")]
#[path = "step_owner_steering_tests.rs"]
mod owner_steering;

// These dispatch from exactly the same durable pending-call action the loop resumes.
fn assert_capacity_receipt(
    journal: &Journal,
    actor: &str,
    expected: serde_json::Value,
    failed_settle: bool,
) -> Result<()> {
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"review"}"#.into())?;
    let role = if actor == "core" { StepRole::Core } else { StepRole::Delegate };
    let spec = StepTurn { actor, role, ..turn(journal, &user) };
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    locked(&journal.db, |db| {
        let key = StepKey { run: RUN, turn: TURN, step: 0 };
        let body = RawValue::from_string("{}".into())?;
        let call = StepCall {
            call_id: "capacity-call".into(),
            name: "delegate_subagents".into(),
            arguments: r#"{"assignments":[{"id":"new-review","goal":"unpublished goal"}]}"#.into(),
        };
        let tx = db.transaction()?;
        record_requested(&tx, &key, journal.cause, &body)?;
        let answer = record_answered(&tx, &key, &body, &[], &[call])?;
        let NextAction::DispatchCalls { step, cause, calls } = next_action(&tx, RUN, TURN)? else {
            anyhow::bail!("expected the pending delegation");
        };
        assert_eq!(cause, answer.cause);
        tx.commit()?;

        if failed_settle {
            db.execute_batch(
                "CREATE TEMP TRIGGER test_refusal_settle BEFORE INSERT ON events
                 WHEN NEW.kind='tool.settled'
                 BEGIN SELECT RAISE(ABORT, 'test settlement failure'); END;",
            )?;
            assert!(dispatch_calls(db, &registry, &spec, step, cause, &calls).is_err());
            let count: i64 = db.query_row(
                "SELECT count(*) FROM events WHERE run=? AND kind=?",
                params![RUN, crate::delegation::REFUSED],
                |row| row.get(0),
            )?;
            assert_eq!(count, 0, "rolled-back settlement leaked a refusal");
            db.execute_batch("DROP TRIGGER test_refusal_settle;")?;
        }

        dispatch_calls(db, &registry, &spec, step, cause, &calls)?;

        let output: String = db.query_row(
            "SELECT output FROM turn_step_calls WHERE run=? AND turn=? AND call_id='capacity-call'",
            params![RUN, TURN], |row| row.get(0),
        )?;
        assert_eq!(output, r#"{"status":"refused","code":"agent_assignment_limit"}"#);
        let (seq, parent_cause, payload, actor_ref, subject, cause_ref, turn):
            (i64, i64, String, String, String, String, String) = db.query_row(
            "SELECT e.seq,e.cause,e.payload,m.actor,m.subject,m.cause,m.turn
             FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=? AND e.kind=?",
            params![RUN, crate::delegation::REFUSED],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?,
                      row.get(5)?, row.get(6)?)),
        )?;
        assert_eq!(parent_cause, cause);
        assert_eq!(turn, TURN);
        assert_eq!(serde_json::from_str::<serde_json::Value>(&payload)?, expected);
        assert_eq!(actor_ref, r#"{"kind":"engine"}"#);
        assert_eq!(subject, r#"{"kind":"tool","id":"capacity-call"}"#);
        assert_eq!(cause_ref, subject);
        let settled: i64 = db.query_row(
            "SELECT seq FROM events WHERE run=? AND kind='tool.settled'", [RUN], |row| row.get(0),
        )?;
        assert!(seq < settled);
        let display: bool = db.query_row(
            "SELECT json_extract(change,'$.display') FROM history_events WHERE run=? AND seq=?",
            params![RUN, seq], |row| row.get(0),
        )?;
        assert!(display);

        let tx = db.transaction()?;
        assert!(matches!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 1 }));
        let count: i64 = tx.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind=?",
            params![RUN, crate::delegation::REFUSED], |row| row.get(0),
        )?;
        assert_eq!(count, 1);
        let opened: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM nodes WHERE run=? AND id='new-review')",
            [RUN], |row| row.get(0),
        )?;
        assert!(!opened);
        tx.commit()?;
        Ok(())
    })
}

fn write_capacity_policy(journal: &Journal, overrides: &[(&str, &str)]) -> Result<()> {
    let mut policy = include_str!("../synth-code.toml").to_owned();
    for (before, after) in overrides {
        anyhow::ensure!(policy.matches(before).count() == 1, "capacity policy anchor {before:?}");
        policy = policy.replacen(before, after, 1);
    }
    std::fs::write(journal.dir.join("synth-code.toml"), policy)?;
    Ok(())
}

fn seed_capacity_assignment(journal: &Journal, completed: bool) -> Result<()> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::topology::delegate(
            &tx,
            RUN,
            "core",
            "prior-review",
            "Prior review",
            crate::topology::DelegatedBy {
                turn: "prior-turn",
                tool_id: "prior-call",
                parent_tool_id: None,
                cause: journal.cause,
                profile: "test-profile",
                index: 0,
            },
        )?;
        if completed {
            tx.execute(
                "UPDATE nodes SET state='complete' WHERE run=? AND id='prior-review'", [RUN],
            )?;
        }
        tx.commit()?;
        Ok(())
    })
}

#[test]
fn delegation_capacity_per_run_refusal_is_atomic_and_replay_safe() -> Result<()> {
    let journal = journal("capacity-per-run")?;
    write_capacity_policy(&journal, &[("max_subagents_per_run = 24", "max_subagents_per_run = 1")])?;
    seed_capacity_assignment(&journal, true)?;
    assert_capacity_receipt(&journal, "core", serde_json::json!({
        "code": "agent_assignment_limit", "parent": "core", "scope": "per_run",
        "limit": 1, "current": 1, "requested": 1,
    }), true)
}

#[test]
fn delegation_capacity_concurrent_refusal_reports_open_assignments() -> Result<()> {
    let journal = journal("capacity-concurrent")?;
    write_capacity_policy(&journal, &[("max_concurrent_subagents = 4", "max_concurrent_subagents = 1")])?;
    seed_capacity_assignment(&journal, false)?;
    assert_capacity_receipt(&journal, "core", serde_json::json!({
        "code": "agent_assignment_limit", "parent": "core", "scope": "concurrent",
        "limit": 1, "current": 1, "requested": 1,
    }), false)
}

#[test]
fn delegation_capacity_turns_refusal_names_the_delegated_parent() -> Result<()> {
    let journal = journal("capacity-turns")?;
    write_capacity_policy(&journal, &[("max_turns = 12", "max_turns = 1")])?;
    locked(&journal.db, |db| {
        crate::topology::spawn(db, RUN, "worker", "core", crate::topology::NodeKind::Subagent, "Review")?;
        for id in ["worker-before", "worker-current"] {
            db.execute(
                "INSERT INTO module_jobs VALUES(?,?,'worker',?,'test-profile','ready')",
                params![RUN, id, journal.cause],
            )?;
        }
        Ok(())
    })?;
    assert_capacity_receipt(&journal, "worker", serde_json::json!({
        "code": "agent_assignment_limit", "parent": "worker", "scope": "turns",
        "limit": 1, "current": 2, "requested": 1,
    }), false)
}

#[test]
fn cancel_turn_skips_dispatching_and_in_doubt_effects_and_denies_siblings() -> Result<()> {
    let journal = journal("cancel-dispatching")?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        for (effect, name) in [("eff-disp", "notes/disp.txt"), ("eff-doubt", "notes/doubt.txt"), ("eff-open", "notes/open.txt")] {
            crate::effect_delivery::propose(
                &tx,
                RUN,
                crate::journal::ProposalInput {
                    cause: journal.cause,
                    origin: crate::effect_delivery::ProposalOrigin::Turn { id: TURN, actor: "core" },
                    action: crate::files::Action::Create,
                    before: None,
                    effect: effect.to_owned(),
                    name: name.to_owned(),
                    content: "hello".to_owned(),
                },
            )?;
        }
        tx.execute(
            "UPDATE effects SET phase=?1 WHERE run=?2 AND id='eff-disp'",
            params![engine_core::lifecycle::EffectPhase::Dispatching.as_str(), RUN],
        )?;
        tx.execute(
            "UPDATE effects SET phase=?1 WHERE run=?2 AND id='eff-doubt'",
            params![engine_core::lifecycle::EffectPhase::InDoubt.as_str(), RUN],
        )?;
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
             VALUES(?1,?2,0,'dig','idem-0','answered',1,1)",
            params![RUN, TURN],
        )?;
        for (ordinal, call_id, effect) in [(0, "c-disp", "eff-disp"), (1, "c-doubt", "eff-doubt"), (2, "c-open", "eff-open")] {
            tx.execute(
                "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id,output)
                 VALUES(?1,?2,0,?3,?4,'create_file','{}',?5,?6,NULL)",
                params![RUN, TURN, ordinal, call_id, CallState::AwaitingApproval.as_str(), effect],
            )?;
        }
        tx.commit()?;

        let outcome = cancel_turn(db, &spec, None)?;
        let StepLoopOutcome::Cancelled { denied_effect_ids } = outcome else {
            anyhow::bail!("expected Cancelled outcome");
        };
        assert_eq!(denied_effect_ids, vec!["eff-open".to_owned()]);
        let phase_of = |effect: &str| -> Result<String> {
            Ok(db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", params![RUN, effect], |r| r.get(0))?)
        };
        assert_eq!(phase_of("eff-disp")?, engine_core::lifecycle::EffectPhase::Dispatching.as_str());
        assert_eq!(phase_of("eff-doubt")?, engine_core::lifecycle::EffectPhase::InDoubt.as_str());
        assert_eq!(phase_of("eff-open")?, engine_core::lifecycle::EffectPhase::Denied.as_str());
        let open_state: String = db.query_row(
            "SELECT state FROM turn_step_calls WHERE run=?1 AND turn=?2 AND effect_id='eff-open'",
            params![RUN, TURN],
            |r| r.get(0),
        )?;
        assert_eq!(open_state, CallState::Settled.as_str());
        Ok(())
    })
}

#[path = "step_loop_supersede_tests.rs"]
mod supersede;

#[path = "step_loop_revoke_tests.rs"]
pub(crate) mod revoke;

#[path = "step_loop_awaiting_tests.rs"]
mod awaiting;

#[path = "step_loop_tool_rows_tests.rs"]
mod tool_rows;

#[path = "step_loop_revision_tests.rs"]
mod revision_tests;
#[path = "step_loop_upgrade_tests.rs"]
mod upgrade;
#[path = "credential_read_step_tests.rs"]
mod credential_read;
#[path = "advisor_read_step_tests.rs"]
mod advisor_read;
#[path = "manager_reach_step_tests.rs"]
mod manager_reach;
