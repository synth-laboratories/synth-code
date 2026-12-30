//! A long turn's context checkpoint through the real `step_surface::run_steps`: its text neither
//! streams nor settles as a message, the next step still starts from it, and a journal that holds
//! it as a message reads the same.

use super::step_route::adapter_key;
use super::{request, reserve_provider_turn};
use crate::{
    adapter_frames::{Message, MessagePhase},
    checkpoint_text::{CHECKPOINT_WRITTEN, StepPurpose, WRITING_LABEL},
    history_contract::{Block, DurableEvent},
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
use serde_json::{Value, json, value::RawValue};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

const RUN: &str = "routing";
const TURN: &str = "long";
const NOTE: &str = "Checkpoint: count the apples. Next: count the pears.";
const ANSWER: &str = "There are nine apples.";
/// The first checkpoint may come only after this many steps.
const WORK_STEPS: usize = engine_core::limits::TURN_CONTEXT_CHECKPOINT_STEPS_MIN as usize;

/// Which runtime wrote the journal.
#[derive(Clone, Copy, PartialEq)]
enum Writer {
    Now,
    /// The step's purpose never reached the stream, so the note was journaled as a message.
    Before,
}

struct LongTurn {
    sink: ChannelSink,
    writer: Writer,
    purpose: StepPurpose,
    sent: Arc<Mutex<Vec<String>>>,
}

impl StepTransport for LongTurn {
    fn set_purpose(&mut self, purpose: StepPurpose) {
        if self.writer == Writer::Now {
            self.purpose = purpose;
        }
    }

    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let key = adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        let body: Value = serde_json::from_str(request.get())?;
        let (text, calls) = if body["checkpoint_request"] == true {
            (NOTE.to_owned(), json!([]))
        } else if step < WORK_STEPS {
            (format!("Now basket {step}"), json!([{"call_id":format!("c{step}"),"name":"no_such_tool","arguments":"{}"}]))
        } else {
            (ANSWER.to_owned(), json!([]))
        };
        let said = Message {
            message_id: format!("m{step}"),
            index: 0,
            phase: if step < WORK_STEPS { MessagePhase::Commentary } else { MessagePhase::Final },
            text,
            stream_final: true,
        };
        self.sink.event(StepEvent::StepStarted { purpose: self.purpose })?;
        let (head, tail) = said.text.split_at(5);
        for (offset, text) in [(0, head), (5, tail)] {
            self.sink.event(StepEvent::MessageDelta {
                message_id: said.message_id.clone(),
                phase: MessagePhase::Final,
                offset,
                text: text.to_owned(),
            })?;
        }
        self.sink.event(StepEvent::MessageCompleted(said.clone()))?;
        Ok(serde_json::from_value(json!({
            "provider":"inkling-2-mini","organization":null,"request_idempotency_key":key,
            "shoal_receipt_id":format!("rcpt_{step}"),
            "accounting":{"usage_record":{"status":"unreported","reason":"not_reported_by_shoal"},
                          "funding_source":{"status":"reported","value":"fs_1"}},
            "pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":format!("resp_{step}"),"step":step,
            "messages":[said],"usage":{"input_tokens":200_000,"output_tokens":5,"total_tokens":200_005},
            "fixture":false,"history_verified":false,"function_calls":calls
        }))?)
    }
}

struct Ran {
    directory: std::path::PathBuf,
    live: Vec<Value>,
    sent: Vec<String>,
    reader: Connection,
}

impl Drop for Ran {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.directory);
    }
}

async fn run(writer: Writer) -> Result<Ran> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let directory = std::env::temp_dir().join(format!("step-checkpoint-{}-{nanos}", std::process::id()));
    std::fs::create_dir_all(&directory)?;
    let mut db = crate::journal::open(&directory)?;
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
    let (journal, _writer) = crate::Journal::start(db, &directory, CommitHints::default())?;
    let retries = LiveRetries::default();
    let mut frames = retries.subscribe(RUN)?;
    let turn = Turn::for_test(&journal, &retries, RUN, TURN, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent = Arc::new(Mutex::new(Vec::new()));
    let shared = Arc::clone(&sent);
    let mut transport = move |sink: ChannelSink| {
        Ok((LongTurn { sink, writer, purpose: StepPurpose::Work, sent: Arc::clone(&shared) }, StepCancel::new()))
    };
    crate::step_surface::run_steps(&turn, &dispatch, StepRole::Core, &mut controls, &mut transport).await?;
    let mut live = Vec::new();
    while let Ok(frame) = frames.try_recv() {
        live.push(frame.body.as_ref().clone());
    }
    let sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone();
    let reader = Connection::open(directory.join("journal.sqlite"))?;
    Ok(Ran { directory, live, sent, reader })
}

/// What a client reads: the durable events, the reopened history, and the turn's result.
fn check_reads(ran: &Ran) -> Result<()> {
    let mut events = Vec::new();
    loop {
        let page = crate::stream::trace(&ran.reader, RUN, events.last().map_or(0, |event: &DurableEvent| event.seq), 64)?;
        if page.is_empty() {
            break;
        }
        events.extend(page);
    }
    let says_note = |payload: &str| payload.contains(NOTE);
    for event in &events {
        if event.kind == "message.completed" {
            assert!(!says_note(&serde_json::to_string(&event.payload)?), "the note is a message");
        }
    }
    let notes: Vec<_> = events.iter().filter(|event| event.kind == CHECKPOINT_WRITTEN).collect();
    assert_eq!(notes.len(), 1);
    assert_eq!(
        serde_json::to_value(&notes[0].payload)?,
        json!({"step":WORK_STEPS,"role":"core","message_id":format!("m{WORK_STEPS}"),"index":0,"text":NOTE})
    );
    assert!(notes[0].history_change.as_ref().is_some_and(|change| change.upsert.is_none() && change.display));
    let history = crate::history::snapshot(&ran.reader, RUN, None, None)?;
    assert_eq!(history.rows.iter().filter(|row| row.kind == CHECKPOINT_WRITTEN).count(), 1);
    let said: Vec<&str> = history
        .transcript
        .iter()
        .filter_map(|row| match &row.block {
            Block::Message { text: Some(text), .. } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    assert_eq!(said.len(), WORK_STEPS + 1);
    assert_eq!(said.last(), Some(&ANSWER));
    let result: String =
        ran.reader.query_row("SELECT result FROM turns WHERE run=? AND id=?", [RUN, TURN], |row| row.get(0))?;
    let result: Value = serde_json::from_str(&result)?;
    assert_eq!(result["messages"][0]["text"], ANSWER);
    assert_eq!(result["messages"].as_array().map(Vec::len), Some(1));
    // The model's next step starts from the note, as before.
    let next = ran.sent.get(WORK_STEPS + 1).context("a step after the checkpoint")?;
    let next: Value = serde_json::from_str(next)?;
    assert_eq!(next["input"][1]["content"], crate::step_context::checkpoint_message(NOTE));
    Ok(())
}

#[tokio::test]
async fn a_checkpoint_never_streams_and_settles_as_its_own_fact() -> Result<()> {
    let ran = run(Writer::Now).await?;
    let mut streamed = String::new();
    for frame in &ran.live {
        streamed.push_str(frame["text"].as_str().unwrap_or_default());
    }
    assert!(streamed.contains("Now basket 0") && streamed.contains(ANSWER), "{streamed}");
    assert!(!streamed.contains("Check") && !streamed.contains("pears"), "the note streamed: {streamed}");
    let labels: Vec<_> = ran.live.iter().filter_map(|frame| frame["label"].as_str()).collect();
    assert_eq!(labels, [WRITING_LABEL]);
    check_reads(&ran)?;
    let ids: String = ran.reader.query_row(
        "SELECT json_extract(payload,'$.message_ids') FROM events WHERE run=? AND kind='turn.finished'",
        [RUN],
        |row| row.get(0),
    )?;
    assert!(!ids.contains(&format!("\"m{WORK_STEPS}\"")), "{ids}");
    Ok(())
}

#[tokio::test]
async fn an_older_journal_reads_its_checkpoint_message_as_the_same_fact() -> Result<()> {
    let ran = run(Writer::Before).await?;
    let stored: i64 = ran.reader.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='message.completed' AND json_extract(payload,'$.text')=?",
        [RUN, NOTE],
        |row| row.get(0),
    )?;
    assert_eq!(stored, 1, "the fixture stores the note as a message");
    check_reads(&ran)
}

/// Text before a tool call streams as an answer, because the call is not known yet, and settles
/// as commentary: only the last step's text is the turn's answer.
#[tokio::test]
async fn text_before_a_tool_call_settles_as_commentary() -> Result<()> {
    let ran = run(Writer::Now).await?;
    let phases: Vec<String> = ran
        .reader
        .prepare("SELECT json_extract(payload,'$.phase') FROM events WHERE run=? AND kind='message.completed' ORDER BY seq")?
        .query_map([RUN], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let mut expected = vec!["commentary"; WORK_STEPS];
    expected.push("final");
    assert_eq!(phases, expected);
    Ok(())
}
