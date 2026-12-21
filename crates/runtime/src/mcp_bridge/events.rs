//! First-class MCP server events (`mcp.event`): durable journal facts, idempotent
//! deduplication (`mcp_events`), daemon command `mcp.event.record`, piggybacked host-step
//! ingestion, and wake signal matching (`mcp:<server>[/<kind>]`).

use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use engine_core::limits::{
    MCP_BRIDGE_CARD_PREVIEW_CHARS_MAX, MCP_BRIDGE_NAME_BYTES_MAX, MCP_EVENT_ID_BYTES_MAX,
    MCP_EVENT_METHOD_BYTES_MAX, MCP_EVENT_PAYLOAD_BYTES_MAX, MCP_STEP_EVENTS_MAX,
};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::domain_refusal::{DomainRefusalCode as Code, ValidationRefusal};
use crate::journal::append_explicit;
use crate::journal_reply::CommandReply;
use crate::provider_receipt::canonical;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// The journal event kind every MCP server notification fact uses.
pub(crate) const EVENT_KIND: &str = "mcp.event";

const NAME_BYTES_MAX: usize = MCP_BRIDGE_NAME_BYTES_MAX;
const SUMMARY_CHARS_MAX: usize = MCP_BRIDGE_CARD_PREVIEW_CHARS_MAX;
const EVENT_ID_BYTES_MAX: usize = MCP_EVENT_ID_BYTES_MAX;
const METHOD_BYTES_MAX: usize = MCP_EVENT_METHOD_BYTES_MAX;
const PAYLOAD_BYTES_MAX: usize = MCP_EVENT_PAYLOAD_BYTES_MAX;
const STEP_EVENTS_MAX: usize = MCP_STEP_EVENTS_MAX;
const RESOURCE_URI_BYTES_MAX: usize = 1024;
const LEVEL_BYTES_MAX: usize = 32;
const CURSOR_BYTES_MAX: usize = 512;

/// Migration step `mcp_events_v1`: per-run, subscription-scoped deduplication index for `mcp.event` facts.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS mcp_events(
    run TEXT NOT NULL,
    server TEXT NOT NULL,
    subscription_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    method TEXT NOT NULL,
    event_name TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY(run, server, subscription_id, event_id)
);";

/// The closed set of `mcp.event` notification kinds (core MCP + SEP-3415 Events Extension).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) enum McpEventKind {
    #[serde(rename = "tools.list_changed")]
    ToolsListChanged,
    #[serde(rename = "resources.updated")]
    ResourcesUpdated,
    #[serde(rename = "resources.list_changed")]
    ResourcesListChanged,
    #[serde(rename = "prompts.list_changed")]
    PromptsListChanged,
    #[serde(rename = "logging.message")]
    LoggingMessage,
    #[serde(rename = "progress")]
    Progress,
    #[serde(rename = "cancelled")]
    Cancelled,
    #[serde(rename = "events.event")]
    EventsEvent,
    #[serde(rename = "events.list_changed")]
    EventsListChanged,
    #[serde(rename = "events.terminated")]
    EventsTerminated,
    #[serde(rename = "events.truncated")]
    EventsTruncated,
    #[serde(rename = "custom")]
    Custom,
}

impl McpEventKind {
    pub(crate) const ALL: [Self; 12] = [
        Self::ToolsListChanged,
        Self::ResourcesUpdated,
        Self::ResourcesListChanged,
        Self::PromptsListChanged,
        Self::LoggingMessage,
        Self::Progress,
        Self::Cancelled,
        Self::EventsEvent,
        Self::EventsListChanged,
        Self::EventsTerminated,
        Self::EventsTruncated,
        Self::Custom,
    ];

    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::ToolsListChanged => "tools.list_changed",
            Self::ResourcesUpdated => "resources.updated",
            Self::ResourcesListChanged => "resources.list_changed",
            Self::PromptsListChanged => "prompts.list_changed",
            Self::LoggingMessage => "logging.message",
            Self::Progress => "progress",
            Self::Cancelled => "cancelled",
            Self::EventsEvent => "events.event",
            Self::EventsListChanged => "events.list_changed",
            Self::EventsTerminated => "events.terminated",
            Self::EventsTruncated => "events.truncated",
            Self::Custom => "custom",
        }
    }

    pub(crate) fn parse(raw: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|kind| kind.as_str() == raw)
    }

    pub(crate) fn from_mcp_method(method: &str) -> Self {
        match method {
            "notifications/tools/list_changed" => Self::ToolsListChanged,
            "notifications/resources/updated" => Self::ResourcesUpdated,
            "notifications/resources/list_changed" => Self::ResourcesListChanged,
            "notifications/prompts/list_changed" => Self::PromptsListChanged,
            "notifications/message" => Self::LoggingMessage,
            "notifications/progress" => Self::Progress,
            "notifications/cancelled" => Self::Cancelled,
            "notifications/events/event" | "events/poll" => Self::EventsEvent,
            "notifications/events/list_changed" => Self::EventsListChanged,
            "notifications/events/terminated" => Self::EventsTerminated,
            "notifications/events/active" => Self::EventsTruncated,
            _ => Self::Custom,
        }
    }
}

/// Wire body of daemon command `mcp.event.record` (and piggybacked host-step events).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct RecordRequest {
    pub(crate) server: String,
    pub(crate) event_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) kind: Option<McpEventKind>,
    pub(crate) method: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) event_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) subscription_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) cursor: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) truncated: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) resource_uri: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) level: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) summary: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) payload: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) observed_at: Option<i64>,
}

/// Reply returned by `mcp.event.record` and `record_event`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct RecordReceipt {
    pub(crate) recorded: bool,
    pub(crate) duplicate: bool,
    pub(crate) seq: i64,
}

#[derive(Serialize)]
struct EventFact<'a> {
    server: &'a str,
    event_id: &'a str,
    kind: McpEventKind,
    method: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    event_name: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    subscription_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cursor: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    truncated: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    resource_uri: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    level: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    summary: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    payload: Option<&'a Value>,
    observed_at: i64,
}

fn bounded_text(value: &str, max_bytes: usize) -> bool {
    !value.is_empty() && value.len() <= max_bytes && !value.chars().any(char::is_control)
}

fn invalid(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::InvalidMcpEvent, Some(run), requirement).into()
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|duration| i64::try_from(duration.as_millis()).ok())
        .unwrap_or(0)
}

fn validate_request(run: &str, request: &RecordRequest) -> Result<(McpEventKind, i64)> {
    let check = |ok: bool, requirement| if ok { Ok(()) } else { Err(invalid(run, requirement)) };
    check(
        bounded_text(&request.server, NAME_BYTES_MAX) && !request.server.contains('/'),
        "mcp_event_server",
    )?;
    check(bounded_text(&request.event_id, EVENT_ID_BYTES_MAX), "mcp_event_id")?;
    check(bounded_text(&request.method, METHOD_BYTES_MAX), "mcp_event_method")?;
    if let Some(event_name) = request.event_name.as_deref() {
        check(
            bounded_text(event_name, NAME_BYTES_MAX) && !event_name.contains('/'),
            "mcp_event_name",
        )?;
    }
    if let Some(sub_id) = request.subscription_id.as_deref() {
        check(bounded_text(sub_id, EVENT_ID_BYTES_MAX), "mcp_event_subscription_id")?;
    }
    if let Some(cursor) = request.cursor.as_deref() {
        check(bounded_text(cursor, CURSOR_BYTES_MAX), "mcp_event_cursor")?;
    }
    if let Some(uri) = request.resource_uri.as_deref() {
        check(bounded_text(uri, RESOURCE_URI_BYTES_MAX), "mcp_event_resource_uri")?;
    }
    if let Some(level) = request.level.as_deref() {
        check(bounded_text(level, LEVEL_BYTES_MAX), "mcp_event_level")?;
    }
    if let Some(summary) = request.summary.as_deref() {
        check(
            summary.chars().count() <= SUMMARY_CHARS_MAX && !summary.chars().any(char::is_control),
            "mcp_event_summary",
        )?;
    }
    if let Some(payload) = request.payload.as_ref() {
        let canon = canonical(payload).map_err(|_| invalid(run, "mcp_event_payload_json"))?;
        check(canon.get().len() <= PAYLOAD_BYTES_MAX, "mcp_event_payload_bytes")?;
    }
    let observed_at = match request.observed_at {
        Some(ts) => {
            check(ts >= 0, "mcp_event_observed_at")?;
            ts
        }
        None => now_ms(),
    };
    let kind = request.kind.unwrap_or_else(|| McpEventKind::from_mcp_method(&request.method));
    Ok((kind, observed_at))
}

/// Record one `mcp.event` idempotently inside an open transaction.
///
/// If `(run, server, event_id)` is already in `mcp_events`, returns
/// `RecordReceipt { recorded: false, duplicate: true, seq }` without appending a duplicate row.
pub(crate) fn record_event(
    tx: &Transaction<'_>,
    run: &str,
    request: &RecordRequest,
) -> Result<RecordReceipt> {
    let cause: i64 = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
    record_event_with_context(tx, run, cause, None, CauseRef::System("mcp_bridge"), request)
}

/// Record one `mcp.event` idempotently with an explicit cause and optional turn context.
pub(crate) fn record_event_with_context(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    turn: Option<&str>,
    cause_ref: CauseRef<'_>,
    request: &RecordRequest,
) -> Result<RecordReceipt> {
    let (kind, observed_at) = validate_request(run, request)?;
    let sub_key = request.subscription_id.as_deref().unwrap_or("");
    if let Some(seq) = tx
        .query_row(
            "SELECT seq FROM mcp_events WHERE run=?1 AND server=?2 AND subscription_id=?3 AND event_id=?4",
            params![run, &request.server, sub_key, &request.event_id],
            |row| row.get::<_, i64>(0),
        )
        .optional()?
    {
        let raw: String = tx.query_row(
            "SELECT payload FROM events WHERE run=? AND seq=? AND kind=?",
            params![run, seq, EVENT_KIND],
            |r| r.get(0),
        )?;
        let old: RecordRequest = serde_json::from_str(&raw)?;
        let mut replay = request.clone();
        // A push can resume over poll. Transport metadata may differ across attempts.
        replay.kind = Some(kind);
        replay.observed_at = old.observed_at;
        replay.cursor.clone_from(&old.cursor);
        if replay.summary.is_none() {
            replay.summary.clone_from(&old.summary);
        }
        if kind == McpEventKind::EventsEvent && McpEventKind::from_mcp_method(&replay.method) == kind {
            replay.method.clone_from(&old.method);
        }
        if old != replay {
            return Err(invalid(run, "mcp_event_conflict"));
        }
        return Ok(RecordReceipt { recorded: false, duplicate: true, seq });
    }
    let fact = EventFact {
        server: &request.server,
        event_id: &request.event_id,
        kind,
        method: &request.method,
        event_name: request.event_name.as_deref(),
        subscription_id: request.subscription_id.as_deref(),
        cursor: request.cursor.as_deref(),
        truncated: request.truncated,
        resource_uri: request.resource_uri.as_deref(),
        level: request.level.as_deref(),
        summary: request.summary.as_deref(),
        payload: request.payload.as_ref(),
        observed_at,
    };
    let seq = append_explicit(
        tx,
        run,
        EVENT_KIND,
        cause,
        &fact,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: cause_ref,
            subject: SubjectId::Source(&request.server),
            turn,
            kind_version: 1,
        },
    )?;
    let event_name_key = request.event_name.as_deref().unwrap_or("");
    tx.execute(
        "INSERT INTO mcp_events(run,server,subscription_id,event_id,kind,method,event_name,seq,observed_at)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
        params![
            run,
            &request.server,
            sub_key,
            &request.event_id,
            kind.as_str(),
            &request.method,
            event_name_key,
            seq,
            observed_at,
        ],
    )?;
    Ok(RecordReceipt { recorded: true, duplicate: false, seq })
}

/// Daemon command handler for `mcp.event.record`.
pub(crate) fn handle(db: &mut Connection, run: &str, request: &RecordRequest) -> Result<CommandReply> {
    // Validate before opening a write transaction so invalid requests fail immediately.
    let _ = validate_request(run, request)?;
    let tx = db.transaction()?;
    let receipt = record_event(&tx, run, request)?;
    tx.commit()?;
    CommandReply::encoded(&receipt)
}

/// Whether an `mcp.event` payload matches the wake signal `mcp:<server>[/<kind>|/event:<name>|/<name>]`.
pub(crate) fn signal_matches(
    payload: &str,
    server: &str,
    kind: Option<McpEventKind>,
    event_name: Option<&str>,
) -> Result<bool> {
    let payload: Value = serde_json::from_str(payload).context("mcp_event_payload_invalid")?;
    let same_server = payload.get("server").and_then(Value::as_str) == Some(server);
    let effective_kind = match (kind, event_name) {
        (None, Some(_)) => Some(McpEventKind::EventsEvent),
        (k, _) => k,
    };
    let same_kind =
        effective_kind.is_none_or(|kind| payload.get("kind").and_then(Value::as_str) == Some(kind.as_str()));
    let same_name =
        event_name.is_none_or(|name| payload.get("event_name").and_then(Value::as_str) == Some(name));
    Ok(same_server && same_kind && same_name)
}

#[derive(Deserialize)]
struct HostReplyEvents {
    #[serde(default)]
    events: Vec<Value>,
}

/// Extract bounded piggybacked `RecordRequest`s from a host op JSON reply.
///
/// Malformed entries are skipped and the batch is capped at [`STEP_EVENTS_MAX`] so a noisy
/// or non-conforming MCP server can never fail a tool call settlement.
pub(crate) fn extract_host_events(raw_reply: &str) -> Vec<RecordRequest> {
    let Ok(parsed) = serde_json::from_str::<HostReplyEvents>(raw_reply) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for entry in parsed.events {
        if out.len() >= STEP_EVENTS_MAX {
            break;
        }
        if let Ok(req) = serde_json::from_value::<RecordRequest>(entry) {
            out.push(req);
        }
    }
    out
}

/// Journal piggybacked host-step events in the settlement transaction, ignoring individual
/// validation failures while propagating storage errors.
pub(crate) fn record_piggybacked(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    turn: Option<&str>,
    call_id: Option<&str>,
    events: &[RecordRequest],
) -> Result<()> {
    for event in events.iter().take(STEP_EVENTS_MAX) {
        if validate_request(run, event).is_err() {
            continue;
        }
        let cause_ref = match (call_id, turn) {
            (Some(id), _) => CauseRef::Tool(id),
            (None, Some(turn_id)) => CauseRef::Turn(turn_id),
            (None, None) => CauseRef::System("mcp_bridge"),
        };
        record_event_with_context(tx, run, cause, turn, cause_ref, event)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::protocol::{Command, Request, WIRE_VERSION};
    use serde_json::json;
    use std::path::PathBuf;

    struct TempDir(PathBuf);

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn test_db() -> Result<(TempDir, Connection)> {
        let path = std::env::temp_dir().join(format!(
            "mcp-events-test-{}-{}",
            std::process::id(),
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&path)?;
        let dir = TempDir(path);
        let mut db = crate::journal::open(&dir.0)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES('r1')", [])?;
        tx.execute("INSERT INTO run_state VALUES('r1','active')", [])?;
        crate::journal::append_test_fact(&tx, "r1", "run.started", 0, json!({}))?;
        tx.commit()?;
        Ok((dir, db))
    }

    #[test]
    fn kinds_round_trip_and_map_standard_mcp_methods() {
        for kind in McpEventKind::ALL {
            assert_eq!(McpEventKind::parse(kind.as_str()), Some(kind));
        }
        assert_eq!(McpEventKind::parse("not_a_kind"), None);
        assert_eq!(McpEventKind::from_mcp_method("notifications/tools/list_changed"), McpEventKind::ToolsListChanged);
        assert_eq!(McpEventKind::from_mcp_method("notifications/resources/updated"), McpEventKind::ResourcesUpdated);
        assert_eq!(McpEventKind::from_mcp_method("notifications/resources/list_changed"), McpEventKind::ResourcesListChanged);
        assert_eq!(McpEventKind::from_mcp_method("notifications/prompts/list_changed"), McpEventKind::PromptsListChanged);
        assert_eq!(McpEventKind::from_mcp_method("notifications/message"), McpEventKind::LoggingMessage);
        assert_eq!(McpEventKind::from_mcp_method("notifications/progress"), McpEventKind::Progress);
        assert_eq!(McpEventKind::from_mcp_method("notifications/cancelled"), McpEventKind::Cancelled);
        assert_eq!(McpEventKind::from_mcp_method("notifications/events/event"), McpEventKind::EventsEvent);
        assert_eq!(McpEventKind::from_mcp_method("events/poll"), McpEventKind::EventsEvent);
        assert_eq!(McpEventKind::from_mcp_method("notifications/events/list_changed"), McpEventKind::EventsListChanged);
        assert_eq!(McpEventKind::from_mcp_method("notifications/events/terminated"), McpEventKind::EventsTerminated);
        assert_eq!(McpEventKind::from_mcp_method("notifications/events/active"), McpEventKind::EventsTruncated);
        assert_eq!(McpEventKind::from_mcp_method("notifications/custom/ping"), McpEventKind::Custom);
    }

    #[test]
    fn record_event_deduplicates_idempotently_and_matches_signals() -> Result<()> {
        let (_dir, mut db) = test_db()?;
        let req = RecordRequest {
            server: "linear".into(),
            event_id: "evt-1".into(),
            kind: None,
            method: "notifications/resources/updated".into(),
            event_name: None,
            subscription_id: None,
            cursor: None,
            truncated: None,
            resource_uri: Some("linear://issue/ENG-1".into()),
            level: None,
            summary: Some("Resource updated: linear://issue/ENG-1".into()),
            payload: Some(json!({"uri": "linear://issue/ENG-1"})),
            observed_at: Some(1_700_000_000_000),
        };
        let tx = db.transaction()?;
        let first = record_event(&tx, "r1", &req)?;
        let second = record_event(&tx, "r1", &req)?;
        let mut conflicting = req.clone();
        conflicting.payload = Some(json!({"uri": "changed"}));
        assert!(record_event(&tx, "r1", &conflicting).is_err());
        tx.commit()?;

        assert!(first.recorded && !first.duplicate);
        assert!(!second.recorded && second.duplicate);
        assert_eq!(first.seq, second.seq);

        let count: i64 = db.query_row("SELECT COUNT(*) FROM events WHERE run='r1' AND kind=?", [EVENT_KIND], |r| r.get(0))?;
        assert_eq!(count, 1);

        let payload: String = db.query_row("SELECT payload FROM events WHERE run='r1' AND seq=?", [first.seq], |r| r.get(0))?;
        assert!(signal_matches(&payload, "linear", None, None)?);
        assert!(signal_matches(&payload, "linear", Some(McpEventKind::ResourcesUpdated), None)?);
        assert!(!signal_matches(&payload, "linear", Some(McpEventKind::ToolsListChanged), None)?);
        assert!(!signal_matches(&payload, "other", None, None)?);

        // SEP-3415: deduplication is scoped per subscription; same event_id on two subscriptions records both.
        let sub_a = RecordRequest {
            server: "playground".into(),
            event_id: "evt-shared-1".into(),
            kind: Some(McpEventKind::EventsEvent),
            method: "notifications/events/event".into(),
            event_name: Some("job.status_changed".into()),
            subscription_id: Some("sub_a".into()),
            cursor: Some("cur-1".into()),
            truncated: Some(false),
            resource_uri: None,
            level: None,
            summary: Some("job.status_changed: running".into()),
            payload: Some(json!({"job_id": "job-1", "stage": "running"})),
            observed_at: Some(1_700_000_000_100),
        };
        let sub_b = RecordRequest {
            subscription_id: Some("sub_b".into()),
            ..sub_a.clone()
        };
        let tx = db.transaction()?;
        let r_a1 = record_event(&tx, "r1", &sub_a)?;
        let r_a2 = record_event(&tx, "r1", &sub_a)?;
        let r_b1 = record_event(&tx, "r1", &sub_b)?;
        tx.commit()?;
        assert!(r_a1.recorded && !r_a1.duplicate);
        assert!(!r_a2.recorded && r_a2.duplicate && r_a2.seq == r_a1.seq);
        assert!(r_b1.recorded && !r_b1.duplicate && r_b1.seq != r_a1.seq);

        let sep_payload: String = db.query_row("SELECT payload FROM events WHERE run='r1' AND seq=?", [r_a1.seq], |r| r.get(0))?;
        assert!(signal_matches(&sep_payload, "playground", Some(McpEventKind::EventsEvent), Some("job.status_changed"))?);
        assert!(signal_matches(&sep_payload, "playground", None, Some("job.status_changed"))?);
        assert!(!signal_matches(&sep_payload, "playground", Some(McpEventKind::EventsEvent), Some("system.pulse"))?);
        assert!(!signal_matches(&sep_payload, "playground", Some(McpEventKind::ResourcesUpdated), None)?);

        // A generic notification must NEVER match a named event subscription, even if event_name is set or kind matches name.
        let generic_progress = json!({
            "server": "playground",
            "event_id": "prog-1",
            "kind": "progress",
            "method": "notifications/progress",
            "event_name": "progress",
            "observed_at": 1_700_000_000_200i64
        })
        .to_string();
        assert!(signal_matches(&generic_progress, "playground", Some(McpEventKind::Progress), None)?);
        assert!(!signal_matches(&generic_progress, "playground", Some(McpEventKind::EventsEvent), Some("progress"))?);
        assert!(!signal_matches(&generic_progress, "playground", None, Some("progress"))?);
        assert!(!signal_matches(&payload, "linear", Some(McpEventKind::EventsEvent), Some("resources.updated"))?);
        assert!(!signal_matches(&payload, "linear", None, Some("resources.updated"))?);

        // Conversely, a named SEP-3415 event whose name collides with a generic kind never matches the generic kind.
        let named_progress = json!({
            "server": "playground",
            "event_id": "ev-prog-1",
            "kind": "events.event",
            "method": "notifications/events/event",
            "event_name": "progress",
            "observed_at": 1_700_000_000_300i64
        })
        .to_string();
        assert!(signal_matches(&named_progress, "playground", Some(McpEventKind::EventsEvent), Some("progress"))?);
        assert!(!signal_matches(&named_progress, "playground", Some(McpEventKind::Progress), None)?);
        Ok(())
    }

    #[test]
    fn daemon_command_wire_round_trip_and_strict_validation() -> Result<()> {
        let (_dir, mut db) = test_db()?;
        let wire = json!({
            "version": WIRE_VERSION,
            "run": "r1",
            "command": {
                "op": "mcp.event.record",
                "server": "linear",
                "event_id": "evt-wire-1",
                "method": "notifications/tools/list_changed",
                "summary": "Tool catalog changed",
                "observed_at": 123456
            }
        });
        let request: Request = serde_json::from_value(wire)?;
        let Command::McpEventRecord(ref record_req) = request.command else {
            anyhow::bail!("expected McpEventRecord");
        };
        let reply = handle(&mut db, "r1", record_req)?;
        let receipt: RecordReceipt = serde_json::from_value(reply.into_wire()?)?;
        assert!(receipt.recorded && !receipt.duplicate);

        // Unknown field is rejected by deny_unknown_fields.
        let unknown_field = json!({
            "server": "linear",
            "event_id": "evt-2",
            "method": "notifications/tools/list_changed",
            "extra": true
        });
        assert!(serde_json::from_value::<RecordRequest>(unknown_field).is_err());

        // Oversized payload is refused cleanly.
        let oversize = RecordRequest {
            server: "linear".into(),
            event_id: "evt-big".into(),
            kind: None,
            method: "notifications/message".into(),
            event_name: None,
            subscription_id: None,
            cursor: None,
            truncated: None,
            resource_uri: None,
            level: Some("info".into()),
            summary: None,
            payload: Some(json!({"blob": "x".repeat(PAYLOAD_BYTES_MAX + 16)})),
            observed_at: Some(1),
        };
        assert!(handle(&mut db, "r1", &oversize).is_err());

        // Slash in server name is refused because wake syntax uses `mcp:<server>/<kind>`.
        let bad_server = RecordRequest {
            server: "lin/ear".into(),
            event_id: "evt-3".into(),
            kind: None,
            method: "notifications/tools/list_changed".into(),
            event_name: None,
            subscription_id: None,
            cursor: None,
            truncated: None,
            resource_uri: None,
            level: None,
            summary: None,
            payload: None,
            observed_at: Some(1),
        };
        assert!(handle(&mut db, "r1", &bad_server).is_err());
        Ok(())
    }

    #[test]
    fn extract_host_events_skips_malformed_and_caps_batch() {
        let mut items = vec![json!({"bad": "shape"})];
        for i in 0..(STEP_EVENTS_MAX + 10) {
            items.push(json!({
                "server": "linear",
                "event_id": format!("evt-{i}"),
                "method": "notifications/tools/list_changed",
                "observed_at": i as i64
            }));
        }
        let reply = json!({"ok": true, "events": items}).to_string();
        let extracted = extract_host_events(&reply);
        assert_eq!(extracted.len(), STEP_EVENTS_MAX);
        assert_eq!(extracted[0].event_id, "evt-0");
    }
}
