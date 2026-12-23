//! Durable custody daemon ops for read-only hosted Glyph `ViewIntent` events (SYN-6551).
//!
//! Mirrors Python `synth_code.view_intent` (`synth.glyph-view-intent.v1`) 1:1 verbatim:
//! - `glyph.view_intent.record` validates custody fields, hashes the canonical envelope,
//!   deduplicates identical replayed `idempotency_key` submissions, refuses conflicting payloads
//!   for an already-committed `idempotency_key`, and appends `glyph.view_intent.received`.
//! - `glyph.view_intent.resolve` validates resolution authority (requiring a 64-hex
//!   `approval_digest` whenever a `mutate` or `paid_spend` action resolves `admitted` or
//!   `dispatched`), deduplicates identical replays, refuses conflicting resolutions, and appends
//!   `glyph.view_intent.resolved`.

use std::collections::BTreeMap;

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::domain_refusal::{DomainRefusalCode as Code, ValidationRefusal};
use crate::journal::append_explicit;
use crate::journal_reply::CommandReply;
use crate::provider_receipt::canonical;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_actor::JobPhase;

/// Schema identifier shared verbatim with `synth_code.view_intent.VIEW_INTENT_SCHEMA`.
pub(crate) const VIEW_INTENT_SCHEMA: &str = "synth.glyph-view-intent.v1";
/// Journal fact kind emitted when a `ViewIntent` enters coordinator custody.
pub(crate) const RECEIVED_KIND: &str = "glyph.view_intent.received";
/// Journal fact kind emitted when a custodied `ViewIntent` reaches a terminal disposition.
pub(crate) const RESOLVED_KIND: &str = "glyph.view_intent.resolved";

const SLUG_BYTES_MAX: usize = 128;
const PANEL_ID_BYTES_MAX: usize = 64;
const PAYLOAD_BYTES_MAX: usize = 16_384;
const SHA256_HEX_LEN: usize = 64;
const HANDOFF_BYTES_MAX: usize = 4 * 1024;

/// Idempotent SQLite projection enforcing per-run `idempotency_key` custody uniqueness.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS glyph_view_intents_v1(
    run TEXT NOT NULL REFERENCES runs,
    idempotency_key TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    action TEXT NOT NULL,
    panel_id TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    received_seq INTEGER NOT NULL,
    resolved_seq INTEGER,
    resolution_sha256 TEXT,
    outcome TEXT,
    PRIMARY KEY(run, idempotency_key)
);";

/// Closed `ViewIntent` action set matching `synth_code.view_intent.IntentAction` 1:1.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ViewIntentAction {
    AskAgent,
    PinAnnotation,
    ExportBrief,
    ExportSvg,
    InspectMilestone,
    LogNote,
    RecordPressure,
    RetryRequest,
    PauseWave,
    ResumeWave,
    ForkFromState,
    ForkTrial,
}

impl ViewIntentAction {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::AskAgent => "ask_agent",
            Self::PinAnnotation => "pin_annotation",
            Self::ExportBrief => "export_brief",
            Self::ExportSvg => "export_svg",
            Self::InspectMilestone => "inspect_milestone",
            Self::LogNote => "log_note",
            Self::RecordPressure => "record_pressure",
            Self::RetryRequest => "retry_request",
            Self::PauseWave => "pause_wave",
            Self::ResumeWave => "resume_wave",
            Self::ForkFromState => "fork_from_state",
            Self::ForkTrial => "fork_trial",
        }
    }

    pub(crate) const fn approval_tier(self) -> &'static str {
        match self {
            Self::AskAgent
            | Self::PinAnnotation
            | Self::ExportBrief
            | Self::ExportSvg
            | Self::InspectMilestone
            | Self::LogNote => "read",
            Self::RecordPressure | Self::RetryRequest | Self::PauseWave | Self::ResumeWave => {
                "mutate"
            }
            Self::ForkFromState | Self::ForkTrial => "paid_spend",
        }
    }

    const fn requires_approval(self) -> bool {
        !matches!(
            self,
            Self::AskAgent
                | Self::PinAnnotation
                | Self::ExportBrief
                | Self::ExportSvg
                | Self::InspectMilestone
                | Self::LogNote
        )
    }
}

/// Resolution disposition for `glyph.view_intent.resolved`.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ViewIntentOutcome {
    Admitted,
    Dispatched,
    Refused,
}

impl ViewIntentOutcome {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Admitted => "admitted",
            Self::Dispatched => "dispatched",
            Self::Refused => "refused",
        }
    }
}

/// Strictly finite JSON scalar/container value supporting internally tagged `Command` serde.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(untagged)]
pub(crate) enum JsonValue {
    Null,
    Bool(bool),
    Int(i64),
    Uint(u64),
    Float(f64),
    String(String),
    Array(Vec<Self>),
    Object(BTreeMap<String, Self>),
}

/// Canonical sorted-key JSON object map for `ViewIntent` custody payloads and receipts.
pub(crate) type JsonObject = BTreeMap<String, JsonValue>;

/// Wire body of daemon command `glyph.view_intent.record`.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct RecordRequest {
    pub(crate) schema: String,
    pub(crate) intent_id: String,
    pub(crate) idempotency_key: String,
    pub(crate) action: ViewIntentAction,
    pub(crate) panel_id: String,
    pub(crate) run_id: String,
    pub(crate) payload: JsonObject,
    #[serde(default)]
    pub(crate) source_revision: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) approval_digest: Option<String>,
}

/// Wire body of daemon command `glyph.view_intent.resolve`.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ResolveRequest {
    pub(crate) intent_id: String,
    pub(crate) idempotency_key: String,
    pub(crate) action: ViewIntentAction,
    pub(crate) panel_id: String,
    pub(crate) run_id: String,
    pub(crate) outcome: ViewIntentOutcome,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) refusal_code: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) approval_digest: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) approval_seq: Option<i64>,
    #[serde(default)]
    pub(crate) receipt: JsonObject,
}

#[derive(Serialize)]
struct ReceivedFact<'a> {
    schema: &'a str,
    intent_id: &'a str,
    idempotency_key: &'a str,
    action: ViewIntentAction,
    tier: &'a str,
    panel_id: &'a str,
    run_id: &'a str,
    source_revision: u64,
    payload: &'a JsonObject,
    #[serde(skip_serializing_if = "Option::is_none")]
    approval_digest: Option<&'a str>,
    payload_sha256: &'a str,
}

#[derive(Serialize)]
struct ReceivedDigestBasis<'a> {
    schema: &'a str,
    intent_id: &'a str,
    action: ViewIntentAction,
    panel_id: &'a str,
    run_id: &'a str,
    source_revision: u64,
    payload: &'a JsonObject,
    approval_digest: Option<&'a str>,
}

#[derive(Serialize)]
struct ResolvedFact<'a> {
    intent_id: &'a str,
    idempotency_key: &'a str,
    action: ViewIntentAction,
    tier: &'a str,
    panel_id: &'a str,
    run_id: &'a str,
    outcome: ViewIntentOutcome,
    #[serde(skip_serializing_if = "Option::is_none")]
    refusal_code: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    approval_digest: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    approval_seq: Option<i64>,
    receipt: &'a JsonObject,
    resolution_sha256: &'a str,
}

#[derive(Serialize)]
struct ResolvedDigestBasis<'a> {
    intent_id: &'a str,
    action: ViewIntentAction,
    panel_id: &'a str,
    run_id: &'a str,
    outcome: ViewIntentOutcome,
    refusal_code: Option<&'a str>,
    approval_digest: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    approval_seq: Option<i64>,
    receipt: &'a JsonObject,
}

#[derive(Serialize)]
struct RecordReceipt<'a> {
    event_kind: &'a str,
    intent_id: &'a str,
    idempotency_key: &'a str,
    action: ViewIntentAction,
    tier: &'a str,
    panel_id: &'a str,
    run_id: &'a str,
    payload_sha256: &'a str,
    seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    resolved_seq: Option<i64>,
    replayed: bool,
}

#[derive(Serialize)]
struct ResolveReceipt<'a> {
    event_kind: &'a str,
    intent_id: &'a str,
    idempotency_key: &'a str,
    outcome: ViewIntentOutcome,
    resolution_sha256: &'a str,
    seq: i64,
    replayed: bool,
}

pub(crate) fn valid_slug(value: &str) -> bool {
    let mut bytes = value.bytes();
    bytes.next().is_some_and(|b| b.is_ascii_alphanumeric())
        && value.len() <= SLUG_BYTES_MAX
        && bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

pub(crate) fn valid_panel_id(value: &str) -> bool {
    let mut bytes = value.bytes();
    bytes.next().is_some_and(|b| b.is_ascii_alphanumeric())
        && value.len() <= PANEL_ID_BYTES_MAX
        && bytes.all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

pub(crate) fn valid_sha256_hex(value: &str) -> bool {
    value.len() == SHA256_HEX_LEN
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn check_object_bounds(run: &str, obj: &JsonObject, req: &'static str) -> Result<()> {
    let canon = canonical(obj).map_err(|_| invalid(run, req))?;
    if canon.get().len() > PAYLOAD_BYTES_MAX {
        return Err(invalid(run, req));
    }
    Ok(())
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(SHA256_HEX_LEN);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn invalid(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::InvalidViewIntent, Some(run), requirement).into()
}

fn conflict(run: &str, requirement: &'static str) -> anyhow::Error {
    ValidationRefusal::required(Code::ViewIntentConflict, Some(run), requirement).into()
}

/// Record a custodied `ViewIntent` idempotently; refuse conflicting payloads for the same key.
pub(crate) fn record(db: &mut Connection, run: &str, request: &RecordRequest) -> Result<CommandReply> {
    let check = |ok: bool, req| if ok { Ok(()) } else { Err(invalid(run, req)) };
    check(request.schema == VIEW_INTENT_SCHEMA, "view_intent_schema")?;
    check(valid_slug(&request.intent_id), "view_intent_id")?;
    check(valid_sha256_hex(&request.idempotency_key), "view_intent_idempotency_key")?;
    check(valid_panel_id(&request.panel_id), "view_intent_panel_id")?;
    check(request.run_id == run, "view_intent_run_matches")?;
    if let Some(digest) = request.approval_digest.as_deref() {
        check(valid_sha256_hex(digest), "view_intent_approval_digest")?;
    }
    check_object_bounds(run, &request.payload, "view_intent_payload_object")?;
    let basis = canonical(&ReceivedDigestBasis {
        schema: &request.schema,
        intent_id: &request.intent_id,
        action: request.action,
        panel_id: &request.panel_id,
        run_id: &request.run_id,
        source_revision: request.source_revision,
        payload: &request.payload,
        approval_digest: request.approval_digest.as_deref(),
    })?;
    let payload_sha256 = sha256_hex(basis.get().as_bytes());
    let tier = request.action.approval_tier();

    let tx = db.transaction()?;
    let existing: Option<(String, i64, Option<i64>)> = tx
        .query_row(
            "SELECT payload_sha256, received_seq, resolved_seq FROM glyph_view_intents_v1
             WHERE run=?1 AND idempotency_key=?2",
            params![run, &request.idempotency_key],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let (seq, replayed, resolved_seq) = if let Some((prior_sha, prior_seq, resolved_seq)) = existing {
        if prior_sha != payload_sha256 {
            return Err(conflict(run, "view_intent_idempotency_payload_matches"));
        }
        (prior_seq, true, resolved_seq)
    } else {
        let cause: i64 =
            tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
        let fact = ReceivedFact {
            schema: &request.schema,
            intent_id: &request.intent_id,
            idempotency_key: &request.idempotency_key,
            action: request.action,
            tier,
            panel_id: &request.panel_id,
            run_id: &request.run_id,
            source_revision: request.source_revision,
            payload: &request.payload,
            approval_digest: request.approval_digest.as_deref(),
            payload_sha256: &payload_sha256,
        };
        let seq = append_explicit(
            &tx,
            run,
            RECEIVED_KIND,
            cause,
            &fact,
            FactMetadata {
                actor: ActorRef::Plugin("glyph"),
                cause: CauseRef::System("glyph_view_intent"),
                subject: SubjectId::Run(run),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO glyph_view_intents_v1
                (run, idempotency_key, intent_id, action, panel_id, payload_sha256, received_seq)
             VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                run,
                &request.idempotency_key,
                &request.intent_id,
                request.action.as_str(),
                &request.panel_id,
                &payload_sha256,
                seq,
            ],
        )?;
        (seq, false, None)
    };
    tx.commit()?;
    CommandReply::encoded(&RecordReceipt {
        event_kind: RECEIVED_KIND,
        intent_id: &request.intent_id,
        idempotency_key: &request.idempotency_key,
        action: request.action,
        tier,
        panel_id: &request.panel_id,
        run_id: &request.run_id,
        payload_sha256: &payload_sha256,
        seq,
        resolved_seq,
        replayed,
    })
}

/// Resolve an already-recorded `ViewIntent` idempotently; refuse conflicting resolutions.
pub(crate) fn resolve(
    db: &mut Connection,
    run: &str,
    request: &ResolveRequest,
) -> Result<CommandReply> {
    let check = |ok: bool, req| if ok { Ok(()) } else { Err(invalid(run, req)) };
    check(valid_slug(&request.intent_id), "view_intent_id")?;
    check(valid_sha256_hex(&request.idempotency_key), "view_intent_idempotency_key")?;
    check(valid_panel_id(&request.panel_id), "view_intent_panel_id")?;
    check(request.run_id == run, "view_intent_run_matches")?;
    match (request.outcome, request.refusal_code.as_deref()) {
        (ViewIntentOutcome::Refused, Some(code)) => check(valid_slug(code), "view_intent_refusal_code")?,
        (ViewIntentOutcome::Refused, None) => return Err(invalid(run, "view_intent_refusal_code_required")),
        (_, Some(_)) => return Err(invalid(run, "view_intent_refusal_code_unexpected")),
        (_, None) => {}
    }
    match request.approval_digest.as_deref() {
        Some(digest) => check(valid_sha256_hex(digest), "view_intent_approval_digest")?,
        None if request.outcome != ViewIntentOutcome::Refused && request.action.requires_approval() => {
            return Err(invalid(run, "view_intent_approval_required"));
        }
        None => {}
    }
    check_object_bounds(run, &request.receipt, "view_intent_receipt_object")?;
    let basis = canonical(&ResolvedDigestBasis {
        intent_id: &request.intent_id,
        action: request.action,
        panel_id: &request.panel_id,
        run_id: &request.run_id,
        outcome: request.outcome,
        refusal_code: request.refusal_code.as_deref(),
        approval_digest: request.approval_digest.as_deref(),
        approval_seq: request.approval_seq,
        receipt: &request.receipt,
    })?;
    let resolution_sha256 = sha256_hex(basis.get().as_bytes());

    let tx = db.transaction()?;
    let prior: Option<(String, String, String, Option<i64>, Option<String>, i64, String)> = tx
        .query_row(
            "SELECT intent_id, action, panel_id, resolved_seq, resolution_sha256, received_seq, payload_sha256
             FROM glyph_view_intents_v1 WHERE run=?1 AND idempotency_key=?2",
            params![run, &request.idempotency_key],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?)),
        )
        .optional()?;
    let Some((intent_id, action, panel_id, resolved_seq, prior_res_sha, received_seq, payload_sha)) = prior else {
        return Err(invalid(run, "view_intent_recorded_first"));
    };
    if intent_id != request.intent_id
        || action != request.action.as_str()
        || panel_id != request.panel_id
    {
        return Err(conflict(run, "view_intent_identity_matches_recorded"));
    }
    if resolved_seq.is_none()
        && (request.approval_seq.is_some()
            || request.approval_digest.is_some()
            || (request.outcome != ViewIntentOutcome::Refused && request.action.requires_approval()))
    {
        let expected = sha256_hex(format!("glyph-view-intent-approval-v1:{payload_sha}:{received_seq}").as_bytes());
        let approved = tx.query_row(
            "SELECT EXISTS(
                SELECT 1 FROM events e JOIN fact_metadata m USING (run, seq)
                WHERE e.run=?1 AND e.seq=?2 AND e.cause=?3 AND e.kind='source.fact'
                  AND json_extract(m.actor,'$.kind')='owner'
                  AND json_extract(e.payload,'$.source')='native-research'
                  AND json_extract(e.payload,'$.kind')='research.decision.recorded'
                  AND json_extract(e.payload,'$.payload.id')=?4
                  AND json_extract(e.payload,'$.payload.summary')=?5)",
            params![run, request.approval_seq, received_seq, format!("glyph-approval-{expected}"), expected],
            |row| row.get::<_, bool>(0),
        )?;
        check(
            approved && request.approval_digest.as_deref() == Some(expected.as_str()),
            "view_intent_owner_approval_required",
        )?;
    }
    let (seq, replayed) = if let (Some(existing_seq), Some(existing_sha)) = (resolved_seq, prior_res_sha) {
        if existing_sha != resolution_sha256 {
            return Err(conflict(run, "view_intent_resolution_matches_previous"));
        }
        (existing_seq, true)
    } else {
        let cause: i64 =
            tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
        let fact = ResolvedFact {
            intent_id: &request.intent_id,
            idempotency_key: &request.idempotency_key,
            action: request.action,
            tier: request.action.approval_tier(),
            panel_id: &request.panel_id,
            run_id: &request.run_id,
            outcome: request.outcome,
            refusal_code: request.refusal_code.as_deref(),
            approval_digest: request.approval_digest.as_deref(),
            approval_seq: request.approval_seq,
            receipt: &request.receipt,
            resolution_sha256: &resolution_sha256,
        };
        let seq = append_explicit(
            &tx,
            run,
            RESOLVED_KIND,
            cause,
            &fact,
            FactMetadata {
                actor: ActorRef::Plugin("glyph"),
                cause: CauseRef::System("glyph_view_intent"),
                subject: SubjectId::Run(run),
                turn: None,
                kind_version: 1,
            },
        )?;
        if let Some(packet) = request.receipt.get("turn_attachment") {
            check(
                request.action == ViewIntentAction::AskAgent
                    && request.outcome == ViewIntentOutcome::Admitted,
                "view_intent_attachment_requires_ask_agent",
            )?;
            let packet_bytes = serde_json::to_string(packet)?;
            check(packet_bytes.len() <= HANDOFF_BYTES_MAX, "view_intent_attachment_size")?;
            let packet: serde_json::Value = serde_json::from_str(&packet_bytes)?;
            let original: serde_json::Value = serde_json::from_str(&tx.query_row(
                "SELECT payload FROM events WHERE run=? AND seq=? AND kind=?",
                params![run, received_seq, RECEIVED_KIND],
                |row| row.get::<_, String>(0),
            )?)?;
            let turn = original["payload"]["handoff_turn"].as_str().unwrap_or_default();
            check(
                valid_slug(turn)
                    && packet["payload"] == original["payload"]
                    && packet["source_revision"] == original["source_revision"]
                    && packet["intent_id"].as_str() == Some(request.intent_id.as_str())
                    && packet["target"]["run_id"].as_str() == Some(run)
                    && packet["action"].as_str() == Some(request.action.as_str())
                    && packet["schema"].as_str() == Some("synth.glyph-handoff-packet.v1"),
                "view_intent_attachment_custody",
            )?;
            let active = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM turns t JOIN jobs j USING(run,id)
                 WHERE t.run=? AND t.id=? AND t.role='core' AND t.result IS NULL
                     AND j.phase IN (?,?))",
                params![run, turn, JobPhase::Running.as_str(), JobPhase::AwaitingApproval.as_str()],
                |row| row.get::<_, bool>(0),
            )?;
            check(active, "view_intent_attachment_turn_closed")?;
            let pending = tx.query_row(
                "SELECT COUNT(*) FROM glyph_turn_input_v1 WHERE run=? AND turn=? AND consumed IS NULL",
                params![run, turn],
                |row| row.get::<_, usize>(0),
            )?;
            check(
                pending < engine_core::limits::STEP_INBOX_MESSAGES,
                "view_intent_attachment_queue_full",
            )?;
            tx.execute(
                "INSERT INTO glyph_turn_input_v1(run,turn,seq,message) VALUES(?,?,?,?)",
                params![run, turn, seq, packet_bytes],
            )?;
        }
        tx.execute(
            "UPDATE glyph_view_intents_v1
             SET resolved_seq=?3, resolution_sha256=?4, outcome=?5
             WHERE run=?1 AND idempotency_key=?2",
            params![
                run,
                &request.idempotency_key,
                seq,
                &resolution_sha256,
                request.outcome.as_str(),
            ],
        )?;
        (seq, false)
    };
    tx.commit()?;
    CommandReply::encoded(&ResolveReceipt {
        event_kind: RESOLVED_KIND,
        intent_id: &request.intent_id,
        idempotency_key: &request.idempotency_key,
        outcome: request.outcome,
        resolution_sha256: &resolution_sha256,
        seq,
        replayed,
    })
}

#[cfg(test)]
#[path = "view_intent_op_tests.rs"]
mod tests;
