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
    assert_eq!(request.max_output_tokens, 12_288);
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

#[tokio::test]
async fn forwarded_advisor_review_gets_at_most_one_core_correction() -> Result<()> {
    for resolved in [false, true] {
        let journal = journal("core-handoff-closeout")?;
        locked(&journal.db, |db| {
            let tx = db.transaction()?;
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
        })?;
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

/// Manual mode escalates an outside-workspace absolute regular file read to an approval card,
/// then returns the exact file content after owner approval and execution.
#[tokio::test]
async fn manual_mode_escalates_external_read_to_approval_and_delivers_after_approve() -> Result<()> {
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
    let effect_ids = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    assert_eq!(effect_ids.len(), 1);
    let digest = effect_digest(&journal, &effect_ids[0])?;
    approve(&journal, &effect_ids[0], &digest)?;
    execute(&journal, &effect_ids[0])?;
    let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(adapter.requests.len(), 2);
    assert!(adapter.requests[1].contains("mode = manual_approved_payload"), "{}", adapter.requests[1]);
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

/// Beta YOLO mode auto-approves core workspace writes AND outside-workspace regular file reads
/// without pausing on approval modals, recording explicit `yolo_policy` approval facts.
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
        assert_eq!(actors, vec!["yolo_policy".to_owned(), "yolo_policy".to_owned()]);
    }
    Ok(())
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
