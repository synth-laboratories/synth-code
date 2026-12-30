//! SYN-6436: a daemon killed while a stepped Inkling turn waits on the model
//! resumes that turn after restart (TEMPER_TOOL_LOOP.md §1) in every role:
//! `turn_settlement::recover` parks it, the startup sweep wakes it, and
//! `resume_step_turn` re-sends the unanswered step under its journaled
//! idempotency key, or settles answered calls without re-requesting them. A
//! turn reserved and claimed but killed before its first step was saved resumes
//! too, when its input still rebuilds.

use super::{reserve_provider_turn, step_park::locked};
use crate::{
    step_loop::{OwnedStepTurn, StepLoopOutcome, StepTransport, drive_cancellable},
    step_receipt::StepReceipt,
    step_settle::{DrainSurface, RebuildStepTurn, StepResume, StepResumed, resume_step_turn},
    tool_registry::{ToolRegistry, ToolSurface},
};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::{json, value::RawValue};

use std::sync::{Arc, Mutex};

const RUN: &str = "routing";
const CREATE: &str =
    r#"{"call_id":"c1","name":"create_file","arguments":"{\"path\":\"notes/new.txt\",\"content\":\"hello\"}"}"#;

/// `(step, idempotency key)` of every request a transport received, across the
/// killed process and the restarted one.
pub(super) type Sent = Arc<Mutex<Vec<(u32, String)>>>;

#[derive(serde::Deserialize)]
struct Head {
    step: u32,
}

fn push(sent: &Sent, request: &RawValue, key: &str) -> Result<u32> {
    let head: Head = serde_json::from_str(request.get())?;
    sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.push((head.step, key.to_owned()));
    Ok(head.step)
}

fn sends(sent: &Sent) -> Result<Vec<(u32, String)>> {
    Ok(sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone())
}

/// The model never answers: the daemon is SIGKILLed while the step is in flight.
struct Killed(Sent);

impl StepTransport for Killed {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        push(&self.0, request, key)?;
        anyhow::bail!("sigkill_while_awaiting_model")
    }
}

/// Step N answers with `script[N]` function calls.
pub(super) struct Answers {
    script: Vec<&'static str>,
    sent: Sent,
}

impl StepTransport for Answers {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        let step = push(&self.sent, request, key)?;
        let calls = self.script.get(step as usize).copied().unwrap_or("");
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// The restarted node's resume: the production rebuild, a fresh transport per step.
pub(super) fn restarted(sent: &Sent, script: Vec<&'static str>) -> StepResume<Answers> {
    let sent = Arc::clone(sent);
    StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::Workspace),
        transport: Box::new(move |_: &OwnedStepTurn, _| Ok(Answers { script: script.clone(), sent: Arc::clone(&sent) })),
        surface: Box::new(DrainSurface::default()),
    }
}

/// The turn exactly as dispatch builds it (the rebuild is byte-identical by contract).
fn dispatched(db: &Mutex<Connection>, turn: &str) -> Result<OwnedStepTurn> {
    locked(db, |db| crate::step_surface::rebuild_step_turn(db, RUN, turn))
}

/// Drive the turn in the "killed" process until its step is in flight, then drop
/// it the way SIGKILL does: nothing settles the job.
pub(super) async fn kill_mid_step(db: &Mutex<Connection>, turn: &str, sent: &Sent) -> Result<String> {
    let owned = dispatched(db, turn)?;
    let mut transport = Killed(Arc::clone(sent));
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let killed = drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await;
    anyhow::ensure!(killed.is_err(), "the killed step must not finish");
    assert_eq!(phase(db, turn)?, "running");
    let journaled: String = locked(db, |db| {
        Ok(db.query_row(
            "SELECT idempotency_key FROM turn_steps WHERE run=?1 AND turn=?2 AND step=0 AND state='requested'",
            [RUN, turn],
            |row| row.get(0),
        )?)
    })?;
    Ok(journaled)
}

/// What node start does after a restart: recover, then wake the parked sweep.
pub(super) fn restart(db: &Mutex<Connection>) -> Result<Vec<String>> {
    locked(db, |db| {
        crate::turn_settlement::recover(db)?;
        Ok(crate::turn_settlement::sweep_settled_parked_turns(db)?.into_iter().map(|wake| wake.turn).collect())
    })
}

fn completed(text: &str) -> Result<crate::worker::AdapterOutcome> {
    Ok(crate::worker::AdapterOutcome::Complete(serde_json::from_value(json!({
        "provider":"inkling-2-mini","thread":"thread","turn":"provider-turn",
        "messages":[{"message_id":"reply","index":0,"phase":"final","text":text,"stream_final":true}]
    }))?))
}

fn phase(db: &Mutex<Connection>, turn: &str) -> Result<String> {
    locked(db, |db| Ok(db.query_row("SELECT phase FROM jobs WHERE run=?1 AND id=?2", [RUN, turn], |row| row.get(0))?))
}

fn count(db: &Mutex<Connection>, sql: &str) -> Result<i64> {
    locked(db, |db| Ok(db.query_row(sql, [RUN], |row| row.get(0))?))
}

/// Kill mid-step 0, restart, resume: exactly one re-send under the same key and
/// the turn completes (not `cancelled / daemon_restart`).
async fn kill_and_resume(db: &Mutex<Connection>, turn: &str) -> Result<()> {
    let sent: Sent = Arc::default();
    let key = kill_mid_step(db, turn, &sent).await?;
    assert_eq!(restart(db)?, [turn.to_owned()], "the interrupted turn must be woken");
    let resumed = resume_step_turn(db, &restarted(&sent, vec![""]), RUN, turn, &|| false).await?;
    assert!(matches!(resumed, StepResumed::Settled(_)), "{resumed:?}");
    assert_eq!(phase(db, turn)?, "complete");
    assert_eq!(sends(&sent)?, [(0, key.clone()), (0, key)], "exactly one re-send, same key");
    Ok(())
}

#[tokio::test]
async fn restart_mid_step_resumes_core_turn_with_same_key() -> Result<()> {
    let fixture = super::step_park::fixture("restart-core")?;
    let effects = count(&fixture.db, "SELECT count(*) FROM effects WHERE run=?")?;
    kill_and_resume(&fixture.db, super::step_park::TURN).await?;
    assert_eq!(count(&fixture.db, "SELECT count(*) FROM effects WHERE run=?")?, effects);
    Ok(())
}

#[tokio::test]
async fn restart_after_answer_settles_calls_without_re_requesting() -> Result<()> {
    let fixture = super::step_park::fixture("restart-answered")?;
    let turn = super::step_park::TURN;
    let sent: Sent = Arc::default();
    // Step 0 is answered with a create_file call, then the daemon dies before dispatch.
    let owned = dispatched(&fixture.db, turn)?;
    let mut transport = Answers { script: vec![CREATE], sent: Arc::clone(&sent) };
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let gone = || !sent.lock().map(|sent| sent.is_empty()).unwrap_or(true);
    let stopped = drive_cancellable(&fixture.db, &registry, &owned.view(), &mut transport, &gone).await?;
    assert!(matches!(stopped, StepLoopOutcome::Cancelled { .. }));
    assert_eq!(phase(&fixture.db, turn)?, "running");
    assert_eq!(count(&fixture.db, "SELECT count(*) FROM effects WHERE run=?")?, 0);
    assert_eq!(restart(&fixture.db)?, [turn.to_owned()]);
    let resumed = resume_step_turn(&fixture.db, &restarted(&sent, vec![CREATE]), RUN, turn, &|| false).await?;
    // The answered call is dispatched once (it awaits approval); step 0 is not re-sent.
    assert!(matches!(resumed, StepResumed::Parked), "{resumed:?}");
    assert_eq!(sends(&sent)?.len(), 1, "an answered step is never re-requested");
    assert_eq!(count(&fixture.db, "SELECT count(*) FROM effects WHERE run=?")?, 1);
    // A second restart keeps it parked on the open approval and proposes nothing new.
    assert!(restart(&fixture.db)?.is_empty());
    assert_eq!(phase(&fixture.db, turn)?, "awaiting_approval");
    assert_eq!(count(&fixture.db, "SELECT count(*) FROM effects WHERE run=?")?, 1);
    Ok(())
}

#[tokio::test]
async fn restart_mid_step_resumes_side_turn_with_same_key() -> Result<()> {
    let fixture = super::step_park::fixture("restart-side")?;
    locked(&fixture.db, |db| reserve_provider_turn(db, "wake-6", "side", "inkling-2-mini"))?;
    // Only the side turn is in flight.
    locked(&fixture.db, |db| {
        crate::turn_settlement::finish(db, RUN, super::step_park::TURN, completed("core done")?).map(drop)
    })?;
    let role: String = locked(&fixture.db, |db| {
        Ok(db.query_row("SELECT role FROM turns WHERE run=?1 AND id='wake-6'", [RUN], |row| row.get(0))?)
    })?;
    assert_eq!(role, "side");
    kill_and_resume(&fixture.db, "wake-6").await
}

#[tokio::test]
async fn restart_keeps_cancel_for_stops_other_providers_and_lost_input() -> Result<()> {
    let fixture = super::step_park::fixture("restart-guards")?;
    let db = &fixture.db;
    // The other-provider turn was stepped (its step 0 is in flight) before its provider changes.
    kill_mid_step(db, super::step_park::TURN, &Sent::default()).await?;
    locked(db, |db| {
        for turn in ["unstepped", "stopping", "lost", "never-lost", "adapter"] {
            reserve_provider_turn(db, turn, "core", "inkling-2-mini")?;
        }
        // Stopping and lost turns had journaled a step; the others never started stepped.
        for turn in ["stopping", "lost"] {
            db.execute(
                "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
                 VALUES(?1,?2,0,'d','k','requested',(SELECT seq FROM jobs WHERE run=?1 AND id=?2))",
                [RUN, turn],
            )?;
        }
        db.execute("UPDATE jobs SET phase='stopping' WHERE run=?1 AND id='stopping'", [RUN])?;
        // The lost turns' reservations no longer name their context blob.
        db.execute(
            "UPDATE events SET payload=json_set(payload,'$.context_ref.sha256','gone')
             WHERE run=?1 AND seq IN (SELECT seq FROM jobs WHERE run=?1 AND id IN ('lost','never-lost'))",
            [RUN],
        )?;
        // An adapter process group started this one: it is adapter-stream, not stepped.
        db.execute(
            "INSERT INTO adapter_groups(run,id,reservation,pgid)
             SELECT run,id,seq,999999 FROM jobs WHERE run=?1 AND id='adapter'",
            [RUN],
        )?;
        // A non-stepped provider's running turn.
        db.execute("UPDATE jobs SET provider='synth-swarms' WHERE run=?1 AND id=?2", [RUN, super::step_park::TURN])?;
        Ok(())
    })?;
    // Changed expectation (SYN-6436 follow-up): `unstepped` was reserved and claimed but
    // killed before its first step was saved. It used to be cancelled; its input still
    // rebuilds, so it now resumes like any stepped turn. Every other turn keeps its cancel.
    assert_eq!(restart(db)?, ["unstepped".to_owned()], "only the never-stepped rebuildable turn resumes");
    assert_eq!(phase(db, "unstepped")?, "awaiting_approval");
    for turn in ["stopping", "lost", "never-lost", "adapter", super::step_park::TURN] {
        assert_eq!(phase(db, turn)?, "cancelled", "{turn}");
    }
    let cause: String = locked(db, |db| {
        Ok(db.query_row(
            "SELECT payload FROM events WHERE run=?1 AND payload LIKE '%no longer rebuilds%'",
            [RUN],
            |row| row.get(0),
        )?)
    })
    .context("the lost-input cancel names its rebuild refusal")?;
    assert!(cause.contains("step_turn_rebuild_missing_context"), "{cause}");
    assert!(cause.contains("\"turn\":\"lost\""), "only the stepped lost turn names the refusal: {cause}");
    Ok(())
}

/// A turn reserved and claimed but killed before its first step was saved resumes
/// after restart: the resume starts it stepped and sends step 0 once.
#[tokio::test]
async fn restart_before_first_step_resumes_the_claimed_turn() -> Result<()> {
    let fixture = super::step_park::fixture("restart-never-stepped")?;
    let turn = super::step_park::TURN;
    assert_eq!(count(&fixture.db, "SELECT count(*) FROM turn_steps WHERE run=?")?, 0);
    assert_eq!(restart(&fixture.db)?, [turn.to_owned()], "the claimed turn must be woken");
    let sent: Sent = Arc::default();
    let resumed = resume_step_turn(&fixture.db, &restarted(&sent, vec![""]), RUN, turn, &|| false).await?;
    assert!(matches!(resumed, StepResumed::Settled(_)), "{resumed:?}");
    assert_eq!(phase(&fixture.db, turn)?, "complete");
    assert_eq!(sends(&sent)?.len(), 1, "step 0 is sent once");
    let started = count(
        &fixture.db,
        "SELECT count(*) FROM events WHERE run=? AND kind='turn.started' AND json_extract(payload,'$.stepped')=1",
    )?;
    assert_eq!(started, 1, "the resume starts the never-started turn stepped");
    Ok(())
}

/// A failed "ever stepped" query settles the turn with its own typed message, not
/// the rebuild refusal.
#[tokio::test]
async fn restart_names_a_failed_step_check_not_a_lost_input() -> Result<()> {
    let fixture = super::step_park::fixture("restart-step-check")?;
    let turn = super::step_park::TURN;
    locked(&fixture.db, |db| Ok(db.execute_batch("ALTER TABLE turn_steps RENAME TO turn_steps_unreadable")?))?;
    assert!(restart(&fixture.db)?.is_empty());
    assert_eq!(phase(&fixture.db, turn)?, "cancelled");
    let finished: String = locked(&fixture.db, |db| {
        Ok(db.query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='turn.finished' ORDER BY seq DESC LIMIT 1",
            [RUN],
            |row| row.get(0),
        )?)
    })?;
    assert!(finished.contains("whether the turn ever stepped could not be read"), "{finished}");
    assert!(!finished.contains("no longer rebuilds"), "{finished}");
    Ok(())
}

/// The node waker wakes the claim loop after every resume, once the resume committed
/// (`install_node_waker`'s `after_resume`), so the work the resume scheduled is admitted.
#[tokio::test]
async fn woken_resume_wakes_the_claim_loop_after_it_commits() -> Result<()> {
    let fixture = super::step_park::fixture("restart-claim-wake")?;
    let turn = super::step_park::TURN;
    let sent: Sent = Arc::default();
    kill_mid_step(&fixture.db, turn, &sent).await?;
    assert_eq!(restart(&fixture.db)?, [turn.to_owned()]);
    let seen: Mutex<Vec<String>> = Mutex::default();
    let after_resume = || {
        let phase = phase(&fixture.db, turn).unwrap_or_else(|error| format!("{error:#}"));
        if let Ok(mut seen) = seen.lock() {
            seen.push(phase);
        }
    };
    crate::step_settle::resume_woken(&fixture.db, &restarted(&sent, vec![""]), RUN, turn, &after_resume).await;
    let seen = seen.lock().map_err(|_| anyhow::anyhow!("test_seen_poisoned"))?.clone();
    assert_eq!(seen, ["complete"], "the claim loop is woken once, after the resume settled");
    Ok(())
}

/// Claiming reserves a provider turn, which needs `SYNTH_CODE_PROVIDER_PYTHON`; without
/// it the test re-runs itself in a child with it set (process env is shared).
#[cfg(not(feature = "public-edition"))]
fn reran_with_provider(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::step_restart::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn restart_mid_step_resumes_delegates_and_wakes_the_parent() -> Result<()> {
    if reran_with_provider("restart_mid_step_resumes_delegates_and_wakes_the_parent")? {
        return Ok(());
    }
    let fixture = super::step_park::fixture("restart-delegate")?;
    let db = &fixture.db;
    let turns = delegate_pair(db)?;
    let sent: Sent = Arc::default();
    let mut keys = Vec::new();
    for turn in &turns {
        assert_eq!(phase(db, turn)?, "running");
        keys.push(kill_mid_step(db, turn, &sent).await?);
    }
    let mut woken = restart(db)?;
    woken.sort();
    let mut expected = turns.clone();
    expected.sort();
    assert_eq!(woken, expected, "both subagent turns resume");
    assert_eq!(count(db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core'")?, 0);
    for turn in &turns {
        let resumed = resume_step_turn(db, &restarted(&sent, vec![""]), RUN, turn, &|| false).await?;
        assert!(matches!(resumed, StepResumed::Settled(_)), "{resumed:?}");
        assert_eq!(phase(db, turn)?, "complete");
    }
    let sent = sends(&sent)?;
    assert_eq!(sent.len(), 4, "one kill send and one re-send per subagent: {sent:?}");
    for key in &keys {
        assert_eq!(sent.iter().filter(|(step, k)| *step == 0 && k == key).count(), 2, "{key}");
    }
    // The last subagent settling after resume fires the parent's delegation wake.
    assert_eq!(count(db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core'")?, 1);
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 2);
    Ok(())
}

// lane:steerstep (SYN-6469): delegate results settle while Core's turn keeps stepping.
#[cfg(not(feature = "public-edition"))]
struct CoreWithChildren<'a> {
    db: &'a Mutex<Connection>,
    bodies: Vec<(u32, String)>,
    /// lane:wakefix: steers queued to Core in step 1, before the children settle.
    fillers: usize,
    /// lane:wakefix: the children already settled (a resumed turn).
    settled: bool,
    /// lane:wakefix: Ready `delegation-*` wakes for Core at each send.
    ready: Vec<(u32, i64)>,
    /// lane:wakefix: journal an `agent.message_refused` from scout once the children settle.
    refuse: bool,
    /// lane:wakefix: this step's first send crashes after its request committed.
    fail_at: Option<u32>,
}

#[cfg(not(feature = "public-edition"))]
impl<'a> CoreWithChildren<'a> {
    fn new(db: &'a Mutex<Connection>) -> Self {
        Self { db, bodies: Vec::new(), fillers: 0, settled: false, ready: Vec::new(), refuse: false, fail_at: None }
    }

    fn body(&self, step: u32) -> String {
        self.bodies.iter().rev().find(|(at, _)| *at == step).map(|(_, b)| b.clone()).unwrap_or_default()
    }
}

#[cfg(not(feature = "public-edition"))]
const READY_WAKES: &str =
    "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND id LIKE 'delegation-%' AND state='ready'";

#[cfg(not(feature = "public-edition"))]
impl StepTransport for CoreWithChildren<'_> {
    async fn send(&mut self, request: &RawValue, key: &str) -> Result<StepReceipt> {
        let head: Head = serde_json::from_str(request.get())?;
        let step = head.step;
        self.bodies.push((step, request.get().to_owned()));
        self.ready.push((step, count(self.db, READY_WAKES)?));
        if self.fail_at == Some(step) {
            self.fail_at = None;
            anyhow::bail!("adapter_exited: simulated crash after the request committed");
        }
        if step == 1 && !self.settled {
            self.settled = true;
            for n in 0..self.fillers {
                locked(self.db, |db| queue_to_core(db, &format!("FILLER-{n}-")))?;
            }
            // Both delegated children run and settle while Core's step 1 is in flight.
            for _ in 0..2 {
                let child = locked(self.db, |db| match crate::composition::claim(db)? {
                    Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => Ok(id),
                    _ => anyhow::bail!("expected a dispatched subagent claim"),
                })?;
                locked(self.db, |db| crate::turn_settlement::finish(db, RUN, &child, completed(&format!("{child} done"))?).map(drop))?;
            }
            if self.refuse {
                locked(self.db, refuse_from_scout)?;
            }
        }
        let calls = match step {
            0 => r#"{"call_id":"d1","name":"delegate_subagents","arguments":"{\"assignments\":[{\"id\":\"scout\",\"goal\":\"Map\"},{\"id\":\"tester\",\"goal\":\"Test\"}]}"}"#,
            1 => r#"{"call_id":"c1","name":"no_such_tool","arguments":"{}"}"#,
            _ => "",
        };
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// lane:wakefix: a steer to Core through the production path (`agent.message`, then the mailbox).
#[cfg(not(feature = "public-edition"))]
fn queue_to_core(db: &mut Connection, text: &str) -> Result<()> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let seq = crate::journal::append_explicit(
        &tx,
        RUN,
        "agent.message",
        cause,
        json!({"from":"advisor","to":"core","summary":text,"mode":"queue"}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Agent("advisor"),
            cause: crate::run_facts::CauseRef::Node("advisor"),
            subject: crate::run_facts::SubjectId::Node("core"),
            turn: None,
            kind_version: 1,
        },
    )?;
    crate::node_actor::NodeActor { run: RUN, id: "core" }
        .deliver(&tx, seq, crate::node_actor::MailboxMessage::Queue { text })?;
    tx.commit()?;
    Ok(())
}

/// lane:wakefix: the fact `messaging::checked` journals when a child's result is refused.
#[cfg(not(feature = "public-edition"))]
fn refuse_from_scout(db: &mut Connection) -> Result<()> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    crate::journal::append_explicit(
        &tx,
        RUN,
        "agent.message_refused",
        cause,
        json!({"from":"scout","reason":"node_mailbox_full"}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Engine,
            cause: crate::run_facts::CauseRef::Node("scout"),
            subject: crate::run_facts::SubjectId::Node("scout"),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(())
}

/// lane:wakefix: settle Core's driven turn, then what the supervisor's next claim does:
/// `None`, or the claimed turn's id and its serialized dispatch.
#[cfg(not(feature = "public-edition"))]
fn settle_core_then_claim(db: &Mutex<Connection>, core: &str) -> Result<Option<(String, String)>> {
    locked(db, |db| crate::turn_settlement::finish(db, RUN, core, completed("Answered.")?).map(drop))?;
    assert_eq!(phase(db, core)?, "complete", "Core's turn settled before the claim");
    locked(db, |db| match crate::composition::claim(db)? {
        None => Ok(None),
        Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) => Ok(Some((id, serde_json::to_string(&work)?))),
        Some(_) => anyhow::bail!("expected a dispatch or nothing"),
    })
}

/// The real delegate path (`delegation::report_settled` -> Core's inbox): results that
/// settle mid-turn reach Core's next step once and are never re-delivered at turn start.
/// lane:wakefix: that step's request transaction retires the Ready `delegation-*` wake,
/// so no Core turn opens with an empty `Delivered messages []`.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn delegate_results_reach_the_open_core_turn_at_the_next_step_once() -> Result<()> {
    // Spawn the provider child while no fixture has moved (or deleted) the shared cwd.
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    if reran_with_provider("delegate_results_reach_the_open_core_turn_at_the_next_step_once")? {
        return Ok(());
    }
    drop(cwd);
    let fixture = super::step_park::fixture("steerstep-delegate")?;
    let db = &fixture.db;
    let core = super::step_park::TURN;
    let owned = dispatched(db, core)?;
    let mut transport = CoreWithChildren::new(db);
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let outcome = drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    for child in ["Subagent scout", "Subagent tester"] {
        assert_eq!(transport.body(1).matches(child).count(), 0, "{child} not before it settled");
        assert_eq!(transport.body(2).matches(child).count(), 1, "{child} once in step 2: {}", transport.body(2));
    }
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 2);
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL")?, 0);
    let pending = locked(db, |db| {
        let tx = db.transaction()?;
        Ok(serde_json::to_string(&crate::node_actor::NodeActor { run: RUN, id: "core" }.pending(&tx)?)?)
    })?;
    assert_eq!(pending, "[]", "not re-delivered at the next turn start");
    assert_retired_once(db)?;
    assert_eq!(settle_core_then_claim(db, core)?, None, "no delegation turn opens with nothing to deliver");
    Ok(())
}

/// lane:wakefix: the wake was scheduled, then retired by step 2's own request fact.
#[cfg(not(feature = "public-edition"))]
fn assert_retired_once(db: &Mutex<Connection>) -> Result<()> {
    assert_eq!(count(db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core' AND id LIKE 'delegation-%'")?, 1);
    assert_eq!(count(db, READY_WAKES)?, 0);
    assert_eq!(count(db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.superseded'")?, 1);
    assert_eq!(
        count(
            db,
            "SELECT count(*) FROM events WHERE run=? AND kind='advice.completed'
             AND json_extract(payload,'$.reason')='delivered_at_step'"
        )?,
        1
    );
    assert_eq!(
        count(db, "SELECT cause FROM events WHERE run=? AND kind='advice.completed' AND json_extract(payload,'$.reason')='delivered_at_step'")?,
        count(db, "SELECT requested_seq FROM turn_steps WHERE run=? AND step=2")?,
        "retired by step 2's own request transaction"
    );
    Ok(())
}

/// lane:wakefix: step 2's caps take three steers and scout; tester is still unread, so
/// the wake survives Core's turn, fires, and delivers tester once and scout never again.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn partial_delivery_keeps_the_wake_and_it_delivers_the_rest_once() -> Result<()> {
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    if reran_with_provider("partial_delivery_keeps_the_wake_and_it_delivers_the_rest_once")? {
        return Ok(());
    }
    drop(cwd);
    let fixture = super::step_park::fixture("wakefix-partial")?;
    let db = &fixture.db;
    let core = super::step_park::TURN;
    let owned = dispatched(db, core)?;
    let mut transport = CoreWithChildren::new(db);
    transport.fillers = engine_core::limits::STEP_INBOX_MESSAGES - 1;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let outcome = drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    let step2 = transport.body(2);
    assert_eq!(step2.matches("Subagent scout").count(), 1, "{step2}");
    assert_eq!(step2.matches("Subagent tester").count(), 0, "over the count cap: {step2}");
    assert_eq!(transport.ready, vec![(0, 0), (1, 0), (2, 1)], "the wake waits through step 2");
    assert_eq!(count(db, READY_WAKES)?, 1, "tester is unread: the wake is kept");
    assert_eq!(count(db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.superseded'")?, 0);
    let (woken, work) = settle_core_then_claim(db, core)?.context("the delegation wake fires")?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    assert_eq!(work.matches("Subagent tester").count(), 1, "the rest, once: {work}");
    assert_eq!(work.matches("Subagent scout").count(), 0, "never re-delivered: {work}");
    Ok(())
}

/// lane:wakefix: the retirement fails inside step 2's request transaction (a crash
/// between delivery and retirement): nothing commits, the results stay pending and
/// the wake stays Ready. The resumed step delivers both once and retires the wake once.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn crash_between_delivery_and_wake_retirement_commits_neither() -> Result<()> {
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    if reran_with_provider("crash_between_delivery_and_wake_retirement_commits_neither")? {
        return Ok(());
    }
    drop(cwd);
    let fixture = super::step_park::fixture("wakefix-crash")?;
    let db = &fixture.db;
    let core = super::step_park::TURN;
    let owned = dispatched(db, core)?;
    locked(db, |db| {
        Ok(db.execute_batch(
            "CREATE TEMP TRIGGER wakefix_crash BEFORE UPDATE OF state ON module_jobs
             WHEN OLD.state='ready' AND NEW.state<>'ready' AND NEW.id LIKE 'delegation-%'
             BEGIN SELECT RAISE(ABORT,'wakefix_crash'); END;",
        )?)
    })?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut transport = CoreWithChildren::new(db);
    let crashed = drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await;
    assert!(crashed.as_ref().is_err_and(|error| format!("{error:#}").contains("wakefix_crash")), "{:?}", crashed.err());
    assert!(transport.bodies.iter().all(|(step, _)| *step < 2), "step 2 was never sent");
    assert_eq!(count(db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 0);
    assert_eq!(count(db, "SELECT count(*) FROM turn_steps WHERE run=? AND step=2")?, 0);
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL")?, 2);
    assert_eq!(count(db, READY_WAKES)?, 1, "no wake is lost");
    locked(db, |db| Ok(db.execute_batch("DROP TRIGGER wakefix_crash")?))?;
    let mut resumed = CoreWithChildren::new(db);
    resumed.settled = true;
    let outcome = drive_cancellable(db, &registry, &owned.view(), &mut resumed, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    for child in ["Subagent scout", "Subagent tester"] {
        assert_eq!(resumed.body(2).matches(child).count(), 1, "{child} once: {}", resumed.body(2));
    }
    assert_eq!(count(db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 1);
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL")?, 0);
    assert_retired_once(db)?;
    assert_eq!(settle_core_then_claim(db, core)?, None);
    Ok(())
}

/// lane:wakefix: a result refused during Core's turn never reached the mailbox, so the
/// step delivery cannot have shown it: the wake is kept even though the inbox is empty.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn refused_result_keeps_the_wake_after_an_emptying_delivery() -> Result<()> {
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    if reran_with_provider("refused_result_keeps_the_wake_after_an_emptying_delivery")? {
        return Ok(());
    }
    drop(cwd);
    let fixture = super::step_park::fixture("wakefix-refused")?;
    let db = &fixture.db;
    let core = super::step_park::TURN;
    let owned = dispatched(db, core)?;
    let mut transport = CoreWithChildren::new(db);
    transport.refuse = true;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let outcome = drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(count(db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL")?, 0);
    assert_eq!(count(db, READY_WAKES)?, 1, "the refusal is unseen: the wake is kept");
    let (woken, _) = settle_core_then_claim(db, core)?.context("the delegation wake fires")?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    Ok(())
}

/// lane:wakefix: a crash after step 2's request committed (delivery and retirement
/// together) resends byte-identical bytes, drains nothing new and retires nothing twice.
#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn crash_after_the_retiring_request_resends_identical_bytes() -> Result<()> {
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    if reran_with_provider("crash_after_the_retiring_request_resends_identical_bytes")? {
        return Ok(());
    }
    drop(cwd);
    let fixture = super::step_park::fixture("wakefix-resend")?;
    let db = &fixture.db;
    let core = super::step_park::TURN;
    let owned = dispatched(db, core)?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut transport = CoreWithChildren::new(db);
    transport.fail_at = Some(2);
    assert!(drive_cancellable(db, &registry, &owned.view(), &mut transport, &|| false).await.is_err());
    assert_retired_once(db)?;
    let sent = transport.body(2);
    let mut resumed = CoreWithChildren::new(db);
    resumed.settled = true;
    let outcome = drive_cancellable(db, &registry, &owned.view(), &mut resumed, &|| false).await?;
    assert!(matches!(outcome, StepLoopOutcome::Finished(_)));
    assert_eq!(resumed.body(2), sent, "the resend is byte-identical");
    assert_eq!(count(db, "SELECT count(*) FROM turn_step_inbox WHERE run=?")?, 1);
    assert_retired_once(db)?;
    assert_eq!(settle_core_then_claim(db, core)?, None);
    Ok(())
}

#[path = "step_restart_tool.rs"]
mod tool;

#[path = "durability.rs"]
mod durability;


#[cfg(not(feature = "public-edition"))]
fn delegate_pair(db: &Mutex<Connection>) -> Result<Vec<String>> {
    let core = super::step_park::TURN;
    locked(db, |db| {
        let cause: i64 = db.query_row("SELECT seq FROM jobs WHERE run=?1 AND id=?2", [RUN, core], |row| row.get(0))?;
        let arguments = json!({"assignments":[{"id":"scout","goal":"Map"},{"id":"tester","goal":"Test"}]}).to_string();
        let step = crate::tool_registry::StepContext {
            run: RUN, identity: "routing/stepped", step: 0, turn: core, actor: "core", cause,
        };
        let call = crate::tool_registry::ToolCall { call_id: "d1", name: "delegate_subagents", arguments: &arguments };
        let tx = db.transaction()?;
        ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(&tx, &step, &call)?;
        tx.commit()?;
        crate::turn_settlement::finish(db, RUN, core, completed("Delegated.")?).map(drop)
    })?;
    // Both subagent turns are claimed and in flight when the daemon dies.
    let mut turns = Vec::new();
    for _ in 0..2 {
        let claimed = locked(db, |db| match crate::composition::claim(db)? {
            Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => Ok(id),
            _ => anyhow::bail!("expected a dispatched subagent claim"),
        })?;
        turns.push(claimed);
    }
    Ok(turns)
}

#[cfg(not(feature = "public-edition"))]
#[path = "interleave.rs"]
mod interleave;
