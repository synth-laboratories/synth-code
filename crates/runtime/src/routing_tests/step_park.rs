//! Stepped Inkling turns through the real reservation fixture: park on a
//! `create_file` approval, survive restart recovery, resume through the real
//! rebuild, and settle with a `steps[]` receipt (TEMPER_TOOL_LOOP.md §3).

use super::{request, reserve_provider_turn, super::initialize};
use crate::{
    step_loop::{StepLoopOutcome, StepRole, StepTransport, drive_cancellable},
    step_receipt::StepReceipt,
    step_settle::{
        DrainSurface, ForwardFuture, RebuildStepTurn, ResumeSurface, StepPark, StepResume, StepResumed, park_step_turn,
        resume_step_turn,
    },
    step_surface::StepSurface,
    step_transport::StepEvent,
    tool_registry::{ToolRegistry, ToolSurface},
};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::{json, value::RawValue};
use std::sync::{Arc, Mutex};

pub(super) const RUN: &str = "routing";
pub(super) const TURN: &str = "stepped";
const CREATE: &str =
    r#"{"call_id":"c1","name":"create_file","arguments":"{\"path\":\"notes/new.txt\",\"content\":\"hello\"}"}"#;

/// Every request the scripted adapter received, shared across the fresh
/// transport each resumed step builds.
type Sent = Arc<Mutex<Vec<String>>>;

/// Step N answers with `script[N]` function calls and records the request bytes;
/// with a sink, each step first streams two deltas through it, as the adapter does.
struct Fake {
    script: Vec<&'static str>,
    sent: Sent,
    sink: Option<crate::step_surface::ChannelSink>,
}

impl StepTransport for Fake {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let idempotency_key = &super::step_route::adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        if let Some(sink) = self.sink.as_mut() {
            for (offset, text) in [(0, "said "), (5, "step")] {
                crate::step_transport::StepSink::event(sink, crate::step_transport::StepEvent::MessageDelta {
                    message_id: format!("m{step}"),
                    phase: crate::adapter_frames::MessagePhase::Final,
                    offset,
                    text: text.to_owned(),
                })?;
            }
        }
        scripted_receipt(idempotency_key, step, self.script.get(step).copied().unwrap_or(""))
    }
}

/// The adapter's receipt for `step`, answering with the function `calls` (a JSON list body).
fn scripted_receipt(idempotency_key: &str, step: usize, calls: &str) -> Result<StepReceipt> {
    let wire = format!(
        r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
    );
    Ok(serde_json::from_str(&wire)?)
}

/// Record one request; returns its step index.
fn record(sent: &Sent, request: &RawValue) -> Result<usize> {
    let mut sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
    sent.push(request.get().to_owned());
    Ok(sent.len() - 1)
}

/// Every step is throttled by the supplier: the adapter's typed `rate_limit_exceeded` fault.
struct Throttled {
    sent: Sent,
}

impl StepTransport for Throttled {
    async fn send(&mut self, request: &RawValue, _idempotency_key: &str) -> Result<StepReceipt> {
        record(&self.sent, request)?;
        Err(crate::step_transport::StepTransportError::Fault {
            fault: crate::fault::ProviderFault {
                code: crate::fault::FaultCode::RateLimitExceeded,
                stage: crate::fault::Stage::Provider,
                retryable: true,
                upstream_status: Some(429),
                shoal_response_id: None,
                said: None,
                cause: "supplier throttled the step".to_owned(),
            },
            partial: None,
            output_observed: false,
        }
        .into())
    }
}

fn sent_len(sent: &Sent) -> Result<usize> {
    Ok(sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.len())
}

pub(super) fn locked<R>(db: &Mutex<Connection>, work: impl FnOnce(&mut Connection) -> Result<R>) -> Result<R> {
    let mut db = db.lock().map_err(|_| anyhow::anyhow!("test_journal_poisoned"))?;
    work(&mut db)
}

/// A started Inkling run with a reserved, running core turn; the cwd is bound
/// to a fresh workspace so file delivery lands in it.
pub(super) struct Fixture {
    pub(super) db: Mutex<Connection>,
    root: std::path::PathBuf,
    previous: std::path::PathBuf,
    _cwd: std::sync::MutexGuard<'static, ()>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::env::set_current_dir(&self.previous);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

pub(super) fn fixture(label: &str) -> Result<Fixture> {
    fixture_on(label, None)
}

/// As [`fixture`], with the turn reserved on a spawned `subagent` node instead of core.
fn fixture_on(label: &str, node: Option<&str>) -> Result<Fixture> {
    // A failed sibling test poisons the cwd lock; the guard holds no state, so
    // recover it rather than cascade one failure into every later test.
    let cwd = crate::step_loop::tests::CWD.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op": "start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    }}))?;
    if let Some(node) = node {
        request(&mut db, json!({"op":"spawn","id":node,"parent":"core","kind":"subagent","goal":node}))?;
    }
    reserve_provider_turn(&mut db, TURN, node.unwrap_or("core"), "inkling-2-mini")?;
    let root = std::env::temp_dir().join(format!(
        "step-park-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(root.join("notes"))?;
    let previous = std::env::current_dir()?;
    std::env::set_current_dir(&root)?;
    Ok(Fixture { db: Mutex::new(db), root, previous, _cwd: cwd })
}

/// The turn exactly as dispatch builds it.
fn dispatched(db: &Mutex<Connection>) -> Result<crate::step_loop::OwnedStepTurn> {
    let reservation: i64 = locked(db, |db| {
        Ok(db.query_row("SELECT seq FROM jobs WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?)
    })?;
    let instructions = locked(db, |db| crate::turn_context::docs::instructions(db, RUN, TURN, StepRole::Core))?;
    crate::step_surface::step_turn(RUN, TURN, "core", StepRole::Core, &instructions, "Routing fixture context", reservation)
}

fn phase(db: &Mutex<Connection>) -> Result<String> {
    locked(db, |db| {
        Ok(db.query_row("SELECT phase FROM jobs WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?)
    })
}

fn effect_digest(db: &Mutex<Connection>, effect_id: &str) -> Result<String> {
    locked(db, |db| {
        Ok(db.query_row("SELECT digest FROM effects WHERE run=?1 AND id=?2", [RUN, effect_id], |row| row.get(0))?)
    })
}

/// Drive step 0 as dispatch does and park; returns the awaited effect id.
async fn park(fixture: &Fixture, sent: &Sent) -> Result<String> {
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let owned = dispatched(&fixture.db)?;
    let mut transport = Fake { script: vec![CREATE], sent: Arc::clone(sent), sink: None };
    let StepLoopOutcome::AwaitingApproval { effect_ids } =
        drive_cancellable(&fixture.db, &registry, &owned.view(), &mut transport, &|| false).await?
    else {
        anyhow::bail!("expected step 0 to park on create_file");
    };
    assert_eq!(park_step_turn(&fixture.db, RUN, TURN, effect_ids.clone()).await?, StepPark::Parked);
    assert_eq!(phase(&fixture.db)?, "awaiting_approval");
    assert!(!std::path::Path::new("notes/new.txt").exists());
    // Restart while parked: recovery leaves the turn parked and sends nothing.
    locked(&fixture.db, crate::turn_settlement::recover)?;
    assert_eq!(phase(&fixture.db)?, "awaiting_approval");
    assert_eq!(sent_len(sent)?, 1);
    effect_ids.into_iter().next().context("one awaited effect")
}

/// The resume surface, shared so a test can read what each step streamed.
struct Shared(Arc<DrainSurface>);

impl ResumeSurface for Shared {
    fn begin(&self, run: &str, turn: &str, after: u64) -> Result<()> {
        self.0.begin(run, turn, after)
    }

    fn forward<'a>(&'a self, run: &'a str, turn: &'a str, surface: StepSurface) -> ForwardFuture<'a> {
        self.0.forward(run, turn, surface)
    }

    fn end(&self, run: &str, turn: &str) -> Result<()> {
        self.0.end(run, turn)
    }
}

fn resume_with(sent: &Sent) -> (StepResume<Fake>, Arc<DrainSurface>) {
    let sent = Arc::clone(sent);
    let surface = Arc::new(DrainSurface::default());
    let resume = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::Workspace),
        transport: Box::new(move |_: &crate::step_loop::OwnedStepTurn, sink| {
            Ok(Fake { script: vec![CREATE], sent: Arc::clone(&sent), sink: Some(sink) })
        }),
        surface: Box::new(Shared(Arc::clone(&surface))),
    };
    (resume, surface)
}

#[derive(serde::Deserialize, PartialEq, Debug)]
struct RequestHead {
    identity: String,
    instructions: String,
    role: String,
}

#[tokio::test]
async fn step_park_approve_resume_writes_once_and_settles() -> Result<()> {
    let fixture = fixture("approve")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        let step = crate::effect_delivery::execute(db, RUN, &effect_id, &|| {})?;
        crate::effect_worker::settle_inline(db, crate::effect_worker::Step::file(step), &|| {})?;
        Ok(())
    })?;
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "hello");
    // The waker's resume: real rebuild, fresh transport per step.
    let (resume, surface) = resume_with(&sent);
    let StepResumed::Settled(result) = resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await? else {
        anyhow::bail!("expected the resumed turn to settle");
    };
    assert!(result.get().contains(r#""steps""#), "{}", result.get());
    assert_eq!(phase(&fixture.db)?, "complete");
    assert_eq!(sent_len(&sent)?, 2, "step 0 must not be redispatched");
    // The resumed step streamed through the surface, in adapter order.
    let streamed: Vec<(String, usize, String)> = surface
        .events
        .lock()
        .map_err(|_| anyhow::anyhow!("test_surface_poisoned"))?
        .iter()
        .filter_map(|event| match event {
            StepEvent::MessageDelta { message_id, offset, text, .. } => {
                Some((message_id.clone(), *offset, text.clone()))
            }
            _ => None,
        })
        .collect();
    assert_eq!(
        streamed,
        vec![("m1".to_owned(), 0, "said ".to_owned()), ("m1".to_owned(), 5, "step".to_owned())]
    );
    // Written exactly once: an owner edit survives a duplicate wake.
    std::fs::write("notes/new.txt", "owner edit")?;
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::NotParked
    ));
    assert_eq!(std::fs::read_to_string("notes/new.txt")?, "owner edit");
    assert_eq!(sent_len(&sent)?, 2);
    Ok(())
}

#[tokio::test]
async fn superseded_edit_cannot_repropose_until_a_new_turn() -> Result<()> {
    const RETRY: &str = r#"{"call_id":"retry","name":"create_file","arguments":"{\"path\":\"notes/new.txt\",\"content\":\"retry content\"}"}"#;
    const REPLACEMENT: &str = "owner-replacement";
    let fixture = fixture("superseded-reproposal")?;
    let sent: Sent = Arc::default();
    let original = park(&fixture, &sent).await?;
    locked(&fixture.db, |db| {
        request(db, json!({
            "op": "propose", "cause": 1, "action": "create", "before": null,
            "effect": REPLACEMENT, "name": "notes/new.txt", "content": "replacement",
        }))?;
        let digest: String = db.query_row(
            "SELECT digest FROM effects WHERE run=?1 AND id=?2", [RUN, REPLACEMENT],
            |row| row.get(0),
        )?;
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, REPLACEMENT, &digest)?;
        tx.commit()?;
        Ok(())
    })?;

    let (mut resume, _) = resume_with(&sent);
    let shared = Arc::clone(&sent);
    resume.transport = Box::new(move |_, sink| {
        Ok(Fake { script: vec![CREATE, RETRY], sent: Arc::clone(&shared), sink: Some(sink) })
    });
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::Settled(_)
    ));

    locked(&fixture.db, |db| {
        let first: String = db.query_row(
            "SELECT output FROM turn_step_calls WHERE run=?1 AND turn=?2 AND effect_id=?3",
            [RUN, TURN, original.as_str()], |row| row.get(0),
        )?;
        let first: serde_json::Value = serde_json::from_str(&first)?;
        assert_eq!(first["status"], "superseded");
        assert_eq!(first["replaced_by"], REPLACEMENT);
        let retry: (Option<String>, String) = db.query_row(
            "SELECT effect_id,output FROM turn_step_calls WHERE run=?1 AND turn=?2 AND call_id='retry'",
            [RUN, TURN], |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        assert!(retry.0.is_none(), "retry must not create an effect");
        let output: serde_json::Value = serde_json::from_str(&retry.1)?;
        assert_eq!(output["status"], "refused");
        assert_eq!(output["refusal"]["code"], "superseded_edit_reproposal");
        let replacement_phase: String = db.query_row(
            "SELECT phase FROM effects WHERE run=?1 AND id=?2", [RUN, REPLACEMENT],
            |row| row.get(0),
        )?;
        assert_eq!(replacement_phase, "denied");
        assert!(!std::path::Path::new("notes/new.txt").exists());
        reserve_provider_turn(db, "fresh-edit", "core", "inkling-2-mini")
    })?;

    let fresh = locked(&fixture.db, |db| crate::step_surface::rebuild_step_turn(db, RUN, "fresh-edit"))?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut transport = Fake { script: vec![CREATE], sent: Arc::default(), sink: None };
    assert!(matches!(
        drive_cancellable(&fixture.db, &registry, &fresh.view(), &mut transport, &|| false).await?,
        StepLoopOutcome::AwaitingApproval { effect_ids } if effect_ids.len() == 1
    ));
    assert!(!std::path::Path::new("notes/new.txt").exists());
    Ok(())
}

#[tokio::test]
async fn step_park_deny_resume_leaves_file_and_answers_denied() -> Result<()> {
    let fixture = fixture("deny")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;
    let (resume, _) = resume_with(&sent);
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::Settled(_)
    ));
    assert!(!std::path::Path::new("notes/new.txt").exists());
    let step1 = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.get(1).cloned().context("step 1")?;
    assert!(step1.contains(r#"{\"status\":\"denied\"}"#), "{step1}");
    assert_eq!(phase(&fixture.db)?, "complete");
    Ok(())
}

/// The bytes the adapter received at step 0 are what the journal recorded, and
/// the resumed step 1 (from the real rebuild) carries the same turn head and
/// the same user input prefix: a rebuild that re-derived different bytes fails.
#[tokio::test]
async fn step_park_resume_rebuild_does_not_drift() -> Result<()> {
    let fixture = fixture("drift")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;
    let step0 = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.first().cloned().context("step 0")?;
    let received = crate::turn_steps::request_digest(&RawValue::from_string(step0.clone())?)?;
    let journaled: String = locked(&fixture.db, |db| {
        Ok(db.query_row(
            "SELECT request_digest FROM turn_steps WHERE run=?1 AND turn=?2 AND step=0",
            [RUN, TURN],
            |row| row.get(0),
        )?)
    })?;
    assert_eq!(received, journaled);
    // Re-derive step 0 from the rebuilt turn: the drift guard would refuse a mismatch.
    let rebuilt = locked(&fixture.db, |db| crate::step_surface::rebuild_step_turn(db, RUN, TURN))?;
    let dispatched = dispatched(&fixture.db)?;
    assert_eq!(rebuilt.view().user_input.get(), dispatched.view().user_input.get());
    let (resume, _) = resume_with(&sent);
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::Settled(_)
    ));
    let step1 = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.get(1).cloned().context("step 1")?;
    let (head0, head1): (RequestHead, RequestHead) = (serde_json::from_str(&step0)?, serde_json::from_str(&step1)?);
    assert_eq!(head0, head1);
    assert!(step1.contains(dispatched.view().user_input.get()), "{step1}");
    Ok(())
}

fn effect_phase(db: &Mutex<Connection>, effect_id: &str) -> Result<String> {
    locked(db, |db| {
        Ok(db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", [RUN, effect_id], |row| row.get(0))?)
    })
}

/// A parked turn a cancel settled: approval denied as cancelled, file untouched,
/// turn `cancelled`, and a later wake finds nothing to resume.
async fn assert_cancelled_parked(fixture: &Fixture, sent: &Sent, effect_id: &str) -> Result<()> {
    assert_eq!(phase(&fixture.db)?, "cancelled");
    assert_eq!(effect_phase(&fixture.db, effect_id)?, "denied");
    assert!(!std::path::Path::new("notes/new.txt").exists());
    let (resume, _surface) = resume_with(sent);
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::NotParked
    ));
    assert_eq!(sent_len(sent)?, 1);
    Ok(())
}

#[tokio::test]
async fn step_park_turn_cancel_denies_and_settles_cancelled() -> Result<()> {
    let fixture = fixture("cancel")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    locked(&fixture.db, |db| crate::turn_settlement::cancel(db, RUN, TURN).map(drop))?;
    assert_cancelled_parked(&fixture, &sent, &effect_id).await?;
    // A repeated cancel is a no-op on the settled turn.
    locked(&fixture.db, |db| crate::turn_settlement::cancel(db, RUN, TURN).map(drop))?;
    assert_eq!(phase(&fixture.db)?, "cancelled");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[tokio::test]
async fn step_park_node_cancel_denies_and_settles_cancelled() -> Result<()> {
    let fixture = fixture_on("close", Some("worker"))?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    locked(&fixture.db, |db| crate::topology::close(db, RUN, "worker", true, "cancelled").map(drop))?;
    assert_cancelled_parked(&fixture, &sent, &effect_id).await
}

#[cfg(feature = "public-edition")]
#[test]
fn step_park_subagent_fixture_is_refused_by_public_edition() -> Result<()> {
    let Err(error) = fixture_on("close", Some("worker")) else {
        anyhow::bail!("public edition admitted a subagent");
    };
    crate::edition::assert_refused(&error, crate::edition::EditionFeature::Subagents);
    Ok(())
}

#[tokio::test]
async fn step_park_failed_resume_settles_failed_with_adapter_start() -> Result<()> {
    let fixture = fixture("resume-fail")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;
    let resume: StepResume<Fake> = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::Workspace),
        transport: Box::new(|_: &crate::step_loop::OwnedStepTurn, _| {
            Err(anyhow::Error::new(crate::step_settle::ProviderInterpreterRequired))
        }),
        surface: Box::new(Shared(Arc::new(DrainSurface::default()))),
    };
    assert!(matches!(
        resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?,
        StepResumed::Failed
    ));
    // A non-refusal failure settles the job `unknown` with the typed fault.
    assert_eq!(phase(&fixture.db)?, "unknown");
    let result: String = locked(&fixture.db, |db| {
        Ok(db.query_row("SELECT result FROM turns WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?)
    })?;
    assert!(result.contains(r#""adapter_start""#), "{result}");
    assert_eq!(sent_len(&sent)?, 1);
    Ok(())
}

/// Park on `create_file`, deny the card, and return the settled turn's saved result after
/// resuming through `transport` (the factory runs once per resumed step).
async fn deny_and_resume<T: StepTransport>(
    fixture: &Fixture,
    sent: &Sent,
    transport: Box<crate::step_settle::StepTransportFn<T>>,
) -> Result<String> {
    let effect_id = park(fixture, sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;
    let resume = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::Workspace),
        transport,
        surface: Box::new(Shared(Arc::new(DrainSurface::default()))),
    };
    assert!(matches!(resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false).await?, StepResumed::Failed));
    locked(&fixture.db, |db| {
        Ok(db.query_row("SELECT result FROM turns WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?)
    })
}

/// SYN-6660: a supplier throttle during an approval resume keeps its typed code and
/// upstream status; the resume path does not relabel it `adapter_transport`.
#[tokio::test]
async fn step_park_resume_keeps_a_typed_provider_fault() -> Result<()> {
    let fixture = fixture("resume-throttled")?;
    let sent: Sent = Arc::default();
    let throttled = Arc::clone(&sent);
    let result = deny_and_resume(
        &fixture,
        &sent,
        Box::new(move |_: &crate::step_loop::OwnedStepTurn, _| Ok(Throttled { sent: Arc::clone(&throttled) })),
    )
    .await?;
    assert!(result.contains(r#""rate_limit_exceeded""#), "{result}");
    assert!(result.contains(r#""upstream_status":429"#), "{result}");
    assert!(!result.contains(r#""adapter_transport""#), "{result}");
    assert_eq!(sent_len(&sent)?, 2, "step 0 parked; step 1 was throttled once");
    Ok(())
}

#[tokio::test]
async fn step_park_resume_waits_at_capacity_then_proceeds() -> Result<()> {
    let fixture = fixture("capacity")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        // Fill every worker slot with running turns of another run.
        db.execute_batch("PRAGMA foreign_keys=OFF")?;
        for slot in 0..8 {
            db.execute(
                "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES('busy',?1,?2,'r','inkling-2-mini','running')",
                rusqlite::params![format!("busy-{slot}"), 1000 + slot],
            )?;
        }
        Ok(())
    })?;
    let (resume, _surface) = resume_with(&sent);
    let free = async {
        tokio::time::sleep(std::time::Duration::from_millis(600)).await;
        let parked = phase(&fixture.db)?;
        locked(&fixture.db, |db| {
            db.execute("UPDATE jobs SET phase='complete' WHERE run='busy' AND id='busy-0'", [])?;
            Ok(())
        })?;
        Ok::<_, anyhow::Error>((parked, sent_len(&sent)?))
    };
    let (resumed, waited) = tokio::join!(resume_step_turn(&fixture.db, &resume, RUN, TURN, &|| false), free);
    let (parked, sent_while_full) = waited?;
    assert_eq!(parked, "awaiting_approval", "resume must wait for a free worker slot");
    assert_eq!(sent_while_full, 1);
    assert!(matches!(resumed?, StepResumed::Settled(_)));
    assert_eq!(phase(&fixture.db)?, "complete");
    Ok(())
}

#[tokio::test]
async fn step_park_sweep_wakes_only_once_approvals_settle() -> Result<()> {
    let fixture = fixture("sweep")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let sweep = || locked(&fixture.db, |db| crate::turn_settlement::sweep_settled_parked_turns(db));
    assert!(sweep()?.is_empty(), "a turn still awaiting approval gets no wake");
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;
    assert_eq!(
        sweep()?,
        vec![crate::step_wake::WakeTurn { run: RUN.to_owned(), turn: TURN.to_owned() }]
    );
    Ok(())
}

#[tokio::test]
async fn step_park_resumed_turn_cancels_in_flight_step_on_control_wake() -> Result<()> {
    struct BlockingCancelTransport {
        cancel: crate::step_transport::StepCancel,
        started: Arc<tokio::sync::Notify>,
        sent_count: Arc<std::sync::atomic::AtomicUsize>,
        _sink: crate::step_surface::ChannelSink,
    }

    impl StepTransport for BlockingCancelTransport {
        fn step_cancel(&self) -> Option<crate::step_transport::StepCancel> {
            Some(self.cancel.clone())
        }

        async fn send(&mut self, _request: &RawValue, _idempotency_key: &str) -> Result<StepReceipt> {
            self.sent_count.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.started.notify_one();
            let mut rx = self.cancel.subscribe();
            while !*rx.borrow() {
                rx.changed().await?;
            }
            Err(crate::step_transport::StepTransportError::Cancelled { partial: None }.into())
        }
    }

    let fixture = fixture("cancel-resumed")?;
    let sent: Sent = Arc::default();
    let effect_id = park(&fixture, &sent).await?;
    let digest = effect_digest(&fixture.db, &effect_id)?;
    locked(&fixture.db, |db| {
        let tx = db.transaction()?;
        crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
        tx.commit()?;
        Ok(())
    })?;

    let started = Arc::new(tokio::sync::Notify::new());
    let started_tx = Arc::clone(&started);
    let sent_count = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let sent_count_tx = Arc::clone(&sent_count);
    let resume = StepResume {
        rebuild: crate::step_surface::rebuild_step_turn as RebuildStepTurn,
        registry: ToolRegistry::new(ToolSurface::Workspace),
        transport: Box::new(move |_: &crate::step_loop::OwnedStepTurn, sink| {
            Ok(BlockingCancelTransport {
                cancel: crate::step_transport::StepCancel::new(),
                started: Arc::clone(&started_tx),
                sent_count: Arc::clone(&sent_count_tx),
                _sink: sink,
            })
        }),
        surface: Box::new(DrainSurface::default()),
    };

    let (control_tx, control_rx) = tokio::sync::watch::channel(crate::turn_actor::TurnMsg::ControlsCommitted);
    let cancel_task = async {
        started.notified().await;
        locked(&fixture.db, |db| {
            crate::turn_settlement::cancel(db, RUN, TURN)?;
            Ok(())
        })?;
        control_tx.send_replace(crate::turn_actor::TurnMsg::ControlsCommitted);
        Ok::<_, anyhow::Error>(())
    };
    let (resumed, cancelled) = tokio::join!(
        crate::step_settle::resume_step_turn_with_controls(
            &fixture.db,
            &resume,
            RUN,
            TURN,
            &|| false,
            Some(control_rx),
        ),
        cancel_task
    );
    cancelled?;
    assert!(matches!(resumed?, StepResumed::Failed));
    assert_eq!(phase(&fixture.db)?, "cancelled");
    assert_eq!(sent_count.load(std::sync::atomic::Ordering::SeqCst), 1);
    let result_json: String = locked(&fixture.db, |db| {
        Ok(db.query_row(
            "SELECT result FROM turns WHERE run=?1 AND id=?2",
            rusqlite::params![RUN, TURN],
            |row| row.get(0),
        )?)
    })?;
    assert!(result_json.contains("cancel_requested"), "{result_json}");
    Ok(())
}
