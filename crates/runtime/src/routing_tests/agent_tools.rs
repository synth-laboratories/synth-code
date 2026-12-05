//! Settlement regressions for agent replies on the live Inkling provider.
//!
//! Native agent tools (`agent.tool`) were reachable only from turns of the
//! retired provider, so their replay/dispatch tests left with it.
use super::{initialize, request, reserve_provider_turn};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

const PROVIDER: &str = "inkling-2-mini";

fn inkling_adapter_result(text: &str) -> Result<crate::worker::AdapterOutcome> {
    Ok(crate::worker::AdapterOutcome::Complete(serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":"provider-turn",
        "messages":[{"message_id":"reply","index":0,"phase":"final","text":text,"stream_final":true}]
    }))?))
}

fn inkling_fixture() -> Result<Connection> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual","turn_limit":12}}),
    )?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    Ok(db)
}

#[test]
fn oversized_legacy_envelope_is_refused_from_the_uncompacted_receipt() -> Result<()> {
    let mut db = inkling_fixture()?;
    // Past the inline limit the stored receipt moves this text to a blob, so
    // only the uncompacted receipt still shows the envelope to `reject_reply`.
    let text = json!({
        "agent_message": "hello",
        "padding": "x".repeat(crate::budgets::LIMITS.inline_text_bytes),
    })
    .to_string();
    let settled =
        crate::turn_settlement::finish(&mut db, "routing", "core-turn", inkling_adapter_result(&text)?)?;
    let stored: SettledMessages = serde_json::from_str(settled.into_raw().get())?;
    let message = stored.first()?;
    assert!(message.text.is_none());
    assert!(message.text_ref.is_some());
    let refused: String = db.query_row(
        "SELECT json_extract(payload,'$.refusal.code') FROM events WHERE run='routing' AND kind='agent.message_refused'",
        [],
        |row| row.get(0),
    )?;
    assert_eq!(refused, "legacy_agent_envelope");
    Ok(())
}

/// The message fields these tests read back from a settled turn result.
#[derive(serde::Deserialize)]
struct SettledMessages {
    messages: Vec<SettledMessage>,
}

#[derive(serde::Deserialize)]
struct SettledMessage {
    text: Option<String>,
    text_ref: Option<crate::blobs::BlobRef>,
}

impl SettledMessages {
    fn first(&self) -> Result<&SettledMessage> {
        self.messages.first().context("settled result has no messages")
    }
}
