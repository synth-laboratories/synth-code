//! A stepped Inkling turn end to end through the real `step_surface::run_steps`:
//! a real journal actor, live feed and `Turn`, with only the step transport
//! scripted. Deltas reach the surface in order, an unknown tool call comes back
//! refused in the next request, and the turn settles with a `steps[]` receipt.

use super::{request, reserve_provider_turn};
use crate::{
    checkpoint_text::StepPurpose,
    journal_actor::CommitHints,
    roles::{DispatchProvider, ProviderDispatch},
    step_loop::{StepRole, StepTransport},
    step_receipt::StepReceipt,
    step_surface::ChannelSink,
    step_transport::{StepCancel, StepEvent, StepSink},
    turn_actor::{Turn, TurnMsg},
    turn_live::LiveRetries,
};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{json, value::RawValue};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

const RUN: &str = "routing";
const TURN: &str = "stepped";
const UNKNOWN: &str = r#"{"call_id":"c1","name":"no_such_tool","arguments":"{}"}"#;

type Sent = Arc<Mutex<Vec<String>>>;

/// Step N streams `said N` as two deltas through the surface sink, then answers
/// with `script[N]` function calls.
struct Fake {
    sink: ChannelSink,
    script: Vec<&'static str>,
    sent: Sent,
    /// Stream like the real transport: a `StepStarted` boundary, then `message.completed`
    /// for the step's message, which every provider response numbers from index 0.
    completes: bool,
    purpose: StepPurpose,
}

/// The key the adapter answers with: `shoal.py` hashes the *request's*
/// `identity` and `step`, never the journal. A request whose identity does not
/// reproduce the journaled `step.requested.idempotency_key` would be refused by
/// the real transport (`step_receipt_idempotency_key_mismatch`) on every turn.
pub(super) fn adapter_key(request: &RawValue, journaled: &str) -> Result<String> {
    #[derive(Deserialize)]
    struct Head {
        identity: String,
        step: u32,
    }
    let head: Head = serde_json::from_str(request.get())?;
    let key = crate::turn_steps::idempotency_key(&head.identity, head.step);
    anyhow::ensure!(
        key == journaled,
        "step_request_identity_mismatch: identity={} step={} hashes to {key}, journal has {journaled}",
        head.identity,
        head.step
    );
    Ok(key)
}

impl StepTransport for Fake {
    fn set_purpose(&mut self, purpose: StepPurpose) {
        self.purpose = purpose;
    }

    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let idempotency_key = &adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        if self.completes {
            self.sink.event(StepEvent::StepStarted { purpose: self.purpose })?;
        }
        for (offset, text) in [(0, "said ".to_owned()), (5, step.to_string())] {
            self.sink.event(StepEvent::MessageDelta {
                message_id: format!("m{step}"),
                phase: crate::adapter_frames::MessagePhase::Final,
                offset,
                text,
            })?;
        }
        if self.completes {
            self.sink.event(StepEvent::MessageCompleted(crate::adapter_frames::Message {
                message_id: format!("m{step}"),
                index: 0,
                phase: crate::adapter_frames::MessagePhase::Final,
                text: format!("said {step}"),
                stream_final: true,
            }))?;
        }
        let calls = self.script.get(step).copied().unwrap_or("");
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{idempotency_key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"said {step}","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// A journal directory removed on drop.
struct Directory(std::path::PathBuf);

impl Drop for Directory {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[derive(Deserialize)]
struct Settled {
    steps: Vec<SettledStep>,
}

#[derive(Deserialize)]
struct SettledStep {
    model: String,
    shoal_receipt_id: String,
    usage: Box<RawValue>,
    accounting: Box<RawValue>,
}

#[derive(Deserialize)]
struct Delta {
    kind: String,
    message_id: String,
    offset: usize,
    text: String,
}

#[tokio::test]
async fn step_route_run_steps_streams_refuses_unknown_tool_and_settles_steps() -> Result<()> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "step-route-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op": "start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    }}))?;
    reserve_provider_turn(&mut db, TURN, "core", "inkling-2-mini")?;
    let revision: String =
        db.query_row("SELECT revision FROM jobs WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?;
    let dispatch: ProviderDispatch = serde_json::from_str(&format!(
        r#"{{"activity_updates":true,"active_nodes":{{"nodes":[],"truncated":false}},"active_sources":[],
        "agent_tools":false,"workspace_write":false,"provider":"inkling-2-mini","role":"core","model":null,
        "effort":null,"service_tier":null,"thread":null,"provider_thread_binding":null,
        "context":"Routing fixture context","service":null,"identity":"{RUN}/core/{TURN}/{revision}",
        "request_identity":"journal/{RUN}/core/{TURN}/{revision}"}}"#
    ))?;
    let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
    let live = LiveRetries::default();
    let mut frames = live.subscribe(RUN)?;
    let turn = Turn::for_test(&journal, &live, RUN, TURN, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent: Sent = Arc::default();
    let shared = Arc::clone(&sent);
    let mut transport = move |sink: ChannelSink| {
        Ok((Fake { sink, script: vec![UNKNOWN], sent: Arc::clone(&shared), completes: false, purpose: StepPurpose::Work }, StepCancel::new()))
    };
    crate::step_surface::run_steps(&turn, &dispatch, StepRole::Core, &mut controls, &mut transport).await?;

    // Deltas reached the live surface in adapter order, step by step.
    let mut deltas = Vec::new();
    while let Ok(frame) = frames.try_recv() {
        let delta: Delta = serde_json::from_value(frame.body.as_ref().clone())?;
        assert_eq!(delta.kind, "message.delta");
        deltas.push((delta.message_id, delta.offset, delta.text));
    }
    let expected: Vec<(String, usize, String)> = vec![
        ("m0".into(), 0, "said ".into()),
        ("m0".into(), 5, "0".into()),
        ("m1".into(), 0, "said ".into()),
        ("m1".into(), 5, "1".into()),
    ];
    assert_eq!(deltas, expected);

    // Step 1's request carries step 0's unknown call and its refused output.
    let sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone();
    assert_eq!(sent.len(), 2);
    let second = &sent[1];
    assert!(second.contains(r#""type":"function_call","call_id":"c1""#), "{second}");
    assert!(second.contains(r#""name":"no_such_tool""#), "{second}");
    assert!(second.contains(r#""type":"function_call_output","call_id":"c1""#), "{second}");
    assert!(second.contains("unknown_tool"), "{second}");

    // The turn settled with a per-step receipt, and was journaled as stepped.
    let reader = Connection::open(directory.0.join("journal.sqlite"))?;
    let (phase, result): (String, String) = reader.query_row(
        "SELECT j.phase,t.result FROM jobs j JOIN turns t USING(run,id) WHERE j.run=?1 AND j.id=?2",
        [RUN, TURN],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    assert_eq!(phase, "complete");
    let settled: Settled = serde_json::from_str(&result).with_context(|| result.clone())?;
    assert_eq!(settled.steps.len(), 2, "{result}");
    for (index, step) in settled.steps.iter().enumerate() {
        assert_eq!(step.model, "inkling-2-mini");
        assert_eq!(step.shoal_receipt_id, format!("rcpt_{index}"));
        assert!(step.usage.get().contains(r#""total_tokens":25"#), "{}", step.usage.get());
        assert!(step.accounting.get().contains("usage_record"), "{}", step.accounting.get());
    }
    let stepped: Option<bool> = reader.query_row(
        "SELECT json_extract(payload,'$.stepped') FROM events WHERE run=?1 AND kind='turn.started'",
        [RUN],
        |row| row.get(0),
    )?;
    assert_eq!(stepped, Some(true));
    // SYN-6422: the stepped turn's start recorded the agent-set version it ran under.
    let version: i64 = reader.query_row(
        "SELECT version FROM agent_profile_turns WHERE run=?1 AND turn=?2",
        [RUN, TURN],
        |row| row.get(0),
    )?;
    assert_eq!(version, 1, "a stepped turn started without recording its version");
    Ok(())
}

/// Live 01a25125 seq 266: a stepped turn whose steps each completed a text message
/// failed `invalid_message_completion_identity`, because the turn's one stream expected
/// a turn-wide index while each step's response numbers its messages from 0. With the
/// per-step boundary both messages complete and the turn settles.
#[tokio::test]
async fn step_route_text_in_two_steps_completes_both_messages() -> Result<()> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "step-route-text-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op": "start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
    }}))?;
    reserve_provider_turn(&mut db, TURN, "core", "inkling-2-mini")?;
    let revision: String =
        db.query_row("SELECT revision FROM jobs WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?;
    let dispatch: ProviderDispatch = serde_json::from_str(&format!(
        r#"{{"activity_updates":true,"active_nodes":{{"nodes":[],"truncated":false}},"active_sources":[],
        "agent_tools":false,"workspace_write":false,"provider":"inkling-2-mini","role":"core","model":null,
        "effort":null,"service_tier":null,"thread":null,"provider_thread_binding":null,
        "context":"Routing fixture context","service":null,"identity":"{RUN}/core/{TURN}/{revision}",
        "request_identity":"journal/{RUN}/core/{TURN}/{revision}"}}"#
    ))?;
    let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
    let live = LiveRetries::default();
    let turn = Turn::for_test(&journal, &live, RUN, TURN, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent: Sent = Arc::default();
    let mut transport = move |sink: ChannelSink| {
        Ok((Fake { sink, script: vec![UNKNOWN], sent: Arc::clone(&sent), completes: true, purpose: StepPurpose::Work }, StepCancel::new()))
    };
    crate::step_surface::run_steps(&turn, &dispatch, StepRole::Core, &mut controls, &mut transport).await?;

    let reader = Connection::open(directory.0.join("journal.sqlite"))?;
    let phase: String =
        reader.query_row("SELECT phase FROM jobs WHERE run=?1 AND id=?2", [RUN, TURN], |row| row.get(0))?;
    let mut statement = reader.prepare(
        "SELECT json_extract(payload,'$.message_id'), json_extract(payload,'$.index')
         FROM events WHERE run=?1 AND kind='message.completed' ORDER BY seq",
    )?;
    let completed = statement
        .query_map([RUN], |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    assert_eq!(completed, vec![("m0".to_owned(), 0), ("m1".to_owned(), 0)]);
    assert_eq!(phase, "complete");
    Ok(())
}
