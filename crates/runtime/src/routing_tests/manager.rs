//! SYN-6426 end to end: the Manager's heartbeat and its digest gate. Real journal, the
//! production ticker and claim, `step_surface::run_steps` with a scripted step transport,
//! injected time. The shipped default profile supplies the cadence (120 s), the signals
//! and `skip_when_unchanged`.

use crate::{
    advice::jobs::Claim,
    journal::append_explicit,
    journal_actor::CommitHints,
    roles::DispatchProvider,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    side_digest::gate::{REVIEWED, SKIPPED_UNCHANGED},
    step_loop::{StepJournal, StepTransport},
    step_receipt::StepReceipt,
    step_surface::ChannelSink,
    step_transport::StepCancel,
    turn_actor::{Turn, TurnMsg},
    turn_live::LiveRetries,
    wakes::{self, policy, rearm::CADENCE_KEY},
};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde_json::{Value, json, value::RawValue};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

use super::request;

pub(super) const RUN: &str = "routing";
pub(super) const ROLE: &str = "manager";
const STEER: &str = "job j1 failed 3x with E; check Y";
const QUEUE_STEER: &str = r#"{"call_id":"c1","name":"queue_to","arguments":"{\"role\":\"core\",\"message\":\"job j1 failed 3x with E; check Y\"}"}"#;

/// Records each step request; step `n` returns `script[n]` as its calls (none past the end).
struct Scripted {
    sent: Arc<Mutex<Vec<String>>>,
    script: &'static [&'static str],
}

impl StepTransport for Scripted {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let key = super::step_route::adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        let calls = self.script.get(step).copied().unwrap_or("");
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"ok","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

struct Directory(std::path::PathBuf);

impl Drop for Directory {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

pub(super) struct Harness {
    _directory: Directory,
    pub(super) journal: crate::Journal,
    _writer: tokio::task::JoinHandle<()>,
    pub(super) reader: Connection,
}

/// A started run configured with no `agents`, so the shipped defaults seed version 1.
pub(super) fn configured(name: &str) -> Result<Harness> {
    configured_with(name, None)
}

/// A started run configured with `agents` (or the shipped defaults when `None`).
pub(super) fn configured_with(name: &str, agents: Option<Value>) -> Result<Harness> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "manager-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op":"start"}))?;
    let mut profile = json!({
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"
    });
    if let Some(agents) = agents {
        profile["agents"] = agents;
    }
    request(&mut db, json!({"op":"configure","profile":profile}))?;
    let (journal, writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
    let reader = Connection::open(directory.0.join("journal.sqlite"))?;
    Ok(Harness { _directory: directory, journal, _writer: writer, reader })
}

pub(super) async fn emit(journal: &crate::Journal, kind: &'static str, payload: Value) -> Result<i64> {
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            let seq = append_explicit(&tx, RUN, kind, cause, payload, FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("manager_test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            })?;
            tx.commit()?;
            Ok(seq)
        })
        .await
}

/// Run the claimed woken manager input through the production stepped path; returns
/// `(turn id, step requests sent)`.
pub(super) async fn run_claimed(
    journal: &crate::Journal,
    claim: Option<Claim>,
    script: &'static [&'static str],
) -> Result<(String, Vec<String>)> {
    if let Some(Claim::Dispatch { id, .. }) = &claim {
        assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
    }
    run_claimed_input(journal, claim, script).await
}

/// [`run_claimed`] for any claimed manager input, an owner's own input included. // lane:revise
pub(super) async fn run_claimed_input(
    journal: &crate::Journal,
    claim: Option<Claim>,
    script: &'static [&'static str],
) -> Result<(String, Vec<String>)> {
    let Some(Claim::Dispatch { id, work, .. }) = claim else {
        anyhow::bail!("the ticker pass did not dispatch a manager input");
    };
    assert_eq!(work.role(), ROLE);
    let role_name = work.role().to_owned();
    let stepped = journal.transact(move |db| crate::step_surface::run_step_role(db, RUN, &role_name)).await?;
    let live = LiveRetries::default();
    let turn = Turn::for_test(journal, &live, RUN, &id, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent = Arc::new(Mutex::new(Vec::new()));
    let shared = Arc::clone(&sent);
    let mut transport = move |_sink: ChannelSink| {
        Ok((Scripted { sent: Arc::clone(&shared), script }, StepCancel::new()))
    };
    crate::step_surface::run_steps(&turn, &work, stepped, &mut controls, &mut transport).await?;
    let sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone();
    Ok((id, sent))
}

/// `(job phase, settled)` of `turn`.
fn settled(reader: &Connection, turn: &str) -> Result<(String, bool)> {
    Ok(reader.query_row(
        "SELECT j.phase,t.result IS NOT NULL FROM turns t JOIN jobs j USING(run,id) WHERE t.run=? AND t.id=?",
        [RUN, turn],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

/// The digest-gate fact kind journaled for `turn`.
pub(super) fn decision(reader: &Connection, turn: &str) -> Result<String> {
    Ok(reader.query_row(
        "SELECT e.kind FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         WHERE e.run=? AND m.turn=? AND e.kind IN (?,?)",
        params![RUN, turn, REVIEWED, SKIPPED_UNCHANGED],
        |r| r.get(0),
    )?)
}

fn cadence_due(reader: &Connection) -> Result<(String, Option<i64>)> {
    Ok(reader.query_row(
        "SELECT state,due_ms FROM wakes WHERE run=? AND role=? AND key=?",
        params![RUN, ROLE, CADENCE_KEY],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

/// Arm at 1 s, fire the first heartbeat at 121 s and review it (no checkpoint yet), then
/// re-arm at 130 s for 250 s. Returns the first review's step requests.
pub(super) async fn first_review(h: &Harness) -> Result<Vec<String>> {
    assert_eq!(wakes::ticker::pass(&h.journal, 1_000).await?.wakes.next_due_ms, Some(121_000));
    let fired = wakes::ticker::pass(&h.journal, 121_000).await?;
    let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
    assert_eq!(sent.len(), 1, "the first heartbeat has no checkpoint and must review");
    assert_eq!(decision(&h.reader, &id)?, REVIEWED);
    wakes::ticker::pass(&h.journal, 130_000).await?;
    assert_eq!(cadence_due(&h.reader)?, ("live".to_owned(), Some(250_000)));
    Ok(sent)
}

/// A claim reserves a provider turn, which needs an absolute provider interpreter; re-run
/// in a child whose interpreter is this binary (as the other routing tests do).
pub(super) fn in_child(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", test, "--include-ignored"])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its child");
    Ok(true)
}

pub(super) fn block_on<F: std::future::Future<Output = Result<()>>>(future: F) -> Result<()> {
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(future)
}

#[test]
fn unchanged_heartbeat_settles_skipped_with_no_model_call_and_rearms() -> Result<()> {
    if in_child("journal::routing_tests::manager::unchanged_heartbeat_settles_skipped_with_no_model_call_and_rearms")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("unchanged")?;
        emit(&h.journal, "job.finished", json!({"id": "j-healthy"})).await?;
        let first = first_review(&h).await?;
        assert!(first[0].contains("Journal digest since your checkpoint"), "the digest is not in the side turn's context");
        assert!(first[0].contains("j-healthy"), "the first healthy review ran on an empty digest: {}", first[0]);
        let (reviewed_hash, reviewed_checkpoint): (String, String) = h.reader.query_row(
            "SELECT json_extract(payload,'$.hash'),json_extract(payload,'$.checkpoint_hash') FROM events
             WHERE run=? AND kind=? ORDER BY seq LIMIT 1",
            params![RUN, REVIEWED],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_ne!(reviewed_hash, reviewed_checkpoint, "the initial healthy manager review matched the quiet/empty digest hash");
        let fired = wakes::ticker::pass(&h.journal, 250_000).await?;
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
        assert!(sent.is_empty(), "an unchanged heartbeat called the model");
        assert_eq!(decision(&h.reader, &id)?, SKIPPED_UNCHANGED);
        assert_eq!(settled(&h.reader, &id)?, ("complete".to_owned(), true));
        let (hash, checkpoint): (String, String) = h.reader.query_row(
            "SELECT json_extract(payload,'$.hash'),json_extract(payload,'$.checkpoint_hash') FROM events
             WHERE run=? AND kind=? AND json_extract(payload,'$.turn')=?",
            params![RUN, SKIPPED_UNCHANGED, id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_eq!(hash, checkpoint, "the skip fact does not carry the unchanged hash");
        assert_eq!(checkpoint, reviewed_checkpoint, "the skip checkpoint drifted from the reviewed quiet digest");
        // Settled like a completed turn: the cadence re-arms at observed + 120 s.
        wakes::ticker::pass(&h.journal, 260_000).await?;
        assert_eq!(cadence_due(&h.reader)?, ("live".to_owned(), Some(380_000)), "a skipped heartbeat did not re-arm");
        Ok(())
    })
}

#[test]
fn changed_digest_calls_the_model_once() -> Result<()> {
    if in_child("journal::routing_tests::manager::changed_digest_calls_the_model_once")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("changed")?;
        first_review(&h).await?;
        emit(&h.journal, "job.finished", json!({"id":"j1"})).await?;
        let fired = wakes::ticker::pass(&h.journal, 250_000).await?;
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
        assert_eq!(sent.len(), 1, "a changed digest must call the model exactly once");
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        assert!(sent[0].contains(r#"\"kind\":\"job.finished\""#), "the new job fact is not in the digest");
        Ok(())
    })
}

/// A core turn that is still running: its job is active and it has no result.
async fn open_core_turn(h: &Harness, id: &'static str) -> Result<i64> {
    h.journal
        .transact(move |db| {
            let seq: i64 = db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            db.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, id, seq])?;
            db.execute("INSERT INTO jobs VALUES(?,?,?,NULL,'inkling-2-mini','running')", params![RUN, id, seq])?;
            Ok(seq)
        })
        .await
}

/// SYN-6426, Harbor r5 (`evidence/sa14-harbor/harbor3`): core held one turn open for the
/// whole 720 s phase, and a Manager woken only by `turn.settled:core` never reviewed. Guard:
/// the claim blocks a woken input only on an active turn of its *own* role
/// (`input_queue::claim`, `t.role=q.target`), so the cadence heartbeat reviews while core's
/// turn is still running, and the next cadence beat (no signal) reviews again with the call that open turn made.
#[test]
fn heartbeat_reviews_while_a_long_core_turn_is_still_open() -> Result<()> {
    if in_child("journal::routing_tests::manager::heartbeat_reviews_while_a_long_core_turn_is_still_open")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("long-core")?;
        let reservation = open_core_turn(&h, "core-long").await?;
        let first = first_review(&h).await?;
        assert!(first[0].contains("core-long"), "the open core turn is not in the digest: {}", first[0]);
        assert_eq!(settled(&h.reader, "core-long")?, ("running".to_owned(), false));
        // The open turn keeps working: a stepped tool call, no signal any Manager wake listens for.
        super::manager_planted::stepped_calls(&h, "core-long", reservation, &[("call-a", "read_file", r#"{"path":"policy.py"}"#)]).await?;
        let fired = wakes::ticker::pass(&h.journal, 250_000).await?;
        let keys: Vec<&str> = fired.wakes.fired.iter().map(|wake| wake.key.as_str()).collect();
        assert_eq!(keys, [CADENCE_KEY], "the second beat was not the cadence alone");
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
        assert_eq!(sent.len(), 1, "the cadence beat during the open core turn did not review its new call");
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        assert!(sent[0].contains("read_file"), "the open turn's call is not in the digest: {}", sent[0]);
        assert_eq!(
            settled(&h.reader, "core-long")?,
            ("running".to_owned(), false),
            "both reviews must happen while core's turn is open"
        );
        Ok(())
    })
}

#[test]
fn a_signal_wake_with_an_unchanged_digest_still_reviews() -> Result<()> {
    if in_child("journal::routing_tests::manager::a_signal_wake_with_an_unchanged_digest_still_reviews")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("signal")?;
        first_review(&h).await?;
        // `input.received` is not a digest fact, so the digest is unchanged.
        emit(&h.journal, "input.received", json!({
            "id": "ask-1", "from": "owner", "target": ROLE, "role": ROLE,
            "parts": [{"type": "text", "text": "status?"}]
        }))
        .await?;
        let fired = wakes::ticker::pass(&h.journal, 140_000).await?;
        let keys: Vec<&str> = fired.wakes.fired.iter().map(|w| w.key.as_str()).collect();
        assert_eq!(keys, [policy::signal_key("user.asked:manager")]);
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
        assert_eq!(sent.len(), 1, "a signal-woken turn was skipped");
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        Ok(())
    })
}

#[test]
fn scripted_steer_reaches_core() -> Result<()> {
    if in_child("journal::routing_tests::manager::scripted_steer_reaches_core")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("steer")?;
        wakes::ticker::pass(&h.journal, 1_000).await?;
        let fired = wakes::ticker::pass(&h.journal, 121_000).await?;
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[QUEUE_STEER]).await?;
        assert_eq!(sent.len(), 2, "queue_to then a final step");
        assert_eq!(settled(&h.reader, &id)?, ("complete".to_owned(), true));
        let (to, summary): (String, String) = h.reader.query_row(
            "SELECT json_extract(payload,'$.to'),json_extract(payload,'$.summary') FROM events
             WHERE run=? AND kind='agent.message' AND json_extract(payload,'$.from')=?",
            [RUN, ROLE],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_eq!((to.as_str(), summary.as_str()), ("core", STEER));
        let queued: String = h.reader.query_row(
            "SELECT message FROM inbox WHERE run=? AND recipient='core' AND consumed IS NULL",
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(queued, STEER, "the steer is not queued in core's inbox");
        Ok(())
    })
}

#[test]
fn a_failed_job_wakes_the_manager_immediately() -> Result<()> {
    if in_child("journal::routing_tests::manager::a_failed_job_wakes_the_manager_immediately")? {
        return Ok(());
    }
    block_on(async {
        let h = configured("failed")?;
        assert_eq!(wakes::ticker::pass(&h.journal, 1_000).await?.wakes.next_due_ms, Some(121_000));
        emit(&h.journal, "job.failed", json!({"id":"j1"})).await?;
        // Long before the heartbeat is due.
        let fired = wakes::ticker::pass(&h.journal, 2_000).await?;
        let woken: Vec<(&str, &str)> = fired.wakes.fired.iter().map(|w| (w.role.as_str(), w.key.as_str())).collect();
        let key = policy::signal_key("job.failed");
        assert_eq!(woken, [(ROLE, key.as_str())]);
        let (id, sent) = run_claimed(&h.journal, fired.claim, &[]).await?;
        assert_eq!(sent.len(), 1);
        assert_eq!(decision(&h.reader, &id)?, REVIEWED);
        assert!(sent[0].contains(r#"\"kind\":\"job.failed\""#), "the failed job is not in the digest");
        Ok(())
    })
}

#[test]
fn cancelled_core_turn_does_not_wake_manager_on_settlement() -> Result<()> {
    block_on(async {
        use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
        use crate::worker::AdapterOutcome;

        let mut agents = serde_json::to_value(crate::profile_agents::defaults()?)?;
        let manager = agents.as_array_mut().and_then(|agents| {
            agents.iter_mut().find(|agent| agent["name"] == ROLE)
        }).ok_or_else(|| anyhow::anyhow!("default manager missing"))?;
        manager["wake"]["signals"] = json!(["turn.settled:core"]);
        let h = configured_with("cancelled-core", Some(agents))?;
        let armed = crate::journal_actor::tick_wakes(&h.journal, 1_000).await?;
        assert_eq!(armed.next_due_ms, Some(121_000));

        h.journal.transact(move |db| {
            for (id, code) in [
                ("core-cancelled", FaultCode::Deadline),
                ("core-failed", FaultCode::ProviderUnavailable),
            ] {
                super::reserve_provider_turn(db, id, "core", "inkling-2-mini")?;
                let fault = EngineFault::new(
                    "inkling-2-mini", Stage::Provider, code, "test provider fault", FaultIds::turn(RUN, id),
                );
                crate::turn_settlement::finish(db, RUN, id, AdapterOutcome::Failed { fault, partial: None })?;
                if code == FaultCode::Deadline {
                    let tx = db.transaction()?;
                    let tick = wakes::tick(&tx, 2_000)?;
                    assert!(tick.fired.is_empty(), "Core cancellation queued a Manager wake");
                    assert_eq!(tick.next_due_ms, Some(121_000));
                    tx.commit()?;
                }
            }
            Ok(())
        }).await?;

        let failure_seq: i64 = h.reader.query_row(
            "SELECT e.seq FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=? AND e.kind='turn.finished' AND m.turn='core-failed'",
            [RUN],
            |row| row.get(0),
        )?;
        let fired = crate::journal_actor::tick_wakes(&h.journal, 3_000).await?;
        let [wake] = fired.fired.as_slice() else {
            anyhow::bail!("expected a single Manager wake for the Core failure");
        };
        assert_eq!(wake.role, ROLE);
        assert_eq!(wake.key, policy::signal_key("turn.settled:core"));
        assert_eq!(wake.trigger, wakes::Trigger::Signal { kind: "turn.finished".into(), seq: failure_seq });
        assert_eq!(fired.next_due_ms, Some(121_000));
        Ok(())
    })
}
