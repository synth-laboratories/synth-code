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
        script: vec![r#"{"call_id":"c1","name":"no_such_tool","arguments":"{}"}"#],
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
    assert!(second.contains(r#""max_output_tokens":12288"#), "{second}");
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
    let guard = CWD.lock().map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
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
    assert!(output.is_some_and(|output| !output.contains("denied")));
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
    assert!(output.is_some_and(|output| !output.contains("denied")));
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
