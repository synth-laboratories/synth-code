//! The owner's memory changes as journal facts (case 12): `memory.record` commits one
//! `memory.<kind>` fact per `request_id` before the client writes its stores, so every
//! client and audit reads what the owner changed. Viewer clients are refused; a reused
//! `request_id` with different content is refused; the same request replays its fact.

use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::domain_refusal::DomainRefusalCode as Code;
use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use crate::journal_reply::CommandReply;
use crate::protocol::Request;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const KINDS: [&str; 4] = [
    "memory.preference_revised",
    "memory.preference_undone",
    "memory.recall_changed",
    "memory.recall_entry_added",
];

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct PreferenceRevised {
    key: String,
    value: serde_json::Value,
    layer: String,
    revision: u64,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum UndoAction {
    Undo,
    Reset,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct PreferenceUndone {
    key: String,
    value: serde_json::Value,
    revision: u64,
    action: UndoAction,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct RecallChanged {
    enabled: bool,
    generation: u64,
    revoked_entries: Vec<String>,
    forgotten_optional: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct RecallEntryAdded {
    entry_id: String,
    revision: u64,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Kind {
    PreferenceRevised,
    PreferenceUndone,
    RecallChanged,
    RecallEntryAdded,
}

impl Kind {
    fn event(self) -> &'static str {
        match self {
            Self::PreferenceRevised => KINDS[0],
            Self::PreferenceUndone => KINDS[1],
            Self::RecallChanged => KINDS[2],
            Self::RecallEntryAdded => KINDS[3],
        }
    }

    /// The body read as this kind's closed type: unknown or missing fields are refused.
    fn typed(self, body: &serde_json::Value) -> serde_json::Result<serde_json::Value> {
        fn closed<T: serde::de::DeserializeOwned + Serialize>(body: &serde_json::Value) -> serde_json::Result<serde_json::Value> {
            serde_json::to_value(serde_json::from_value::<T>(body.clone())?)
        }
        match self {
            Self::PreferenceRevised => closed::<PreferenceRevised>(body),
            Self::PreferenceUndone => closed::<PreferenceUndone>(body),
            Self::RecallChanged => closed::<RecallChanged>(body),
            Self::RecallEntryAdded => closed::<RecallEntryAdded>(body),
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MemoryRecord {
    request_id: String,
    kind: Kind,
    project_id: String,
    body: serde_json::Value,
}

#[derive(Serialize)]
struct Receipt {
    seq: i64,
    replayed: bool,
}

pub(crate) fn record(db: &mut Connection, request: &Request, input: &MemoryRecord) -> Result<CommandReply> {
    ensure!(
        request.viewer.is_none(),
        Refusal {
            code: RefusalCode::ViewerAccessDenied, stage: Stage::Request,
            retryable: false, retry_after_ms: None, failed_check: "memory_record_owner",
            expected: CheckValue::Flag(true), actual: CheckValue::Flag(false),
            ids: FaultIds::default(),
        }
    );
    let run = request.run.as_str();
    ensure!(
        crate::journal::identifier(&input.request_id)
            && !input.project_id.is_empty() && input.project_id.len() <= 256,
        Code::InvalidTarget.required(Some(run), "memory_record_payload_valid")
    );
    let kind = input.kind.event();
    let typed = input.kind.typed(&input.body);
    ensure!(typed.is_ok(), Code::InvalidTarget.required(Some(run), "memory_record_body_valid"));
    let mut payload = typed?;
    let fields = payload.as_object_mut().ok_or_else(|| anyhow::anyhow!("memory_record_body_object_required"))?;
    fields.insert("project_id".into(), json!(input.project_id));
    fields.insert("request_id".into(), json!(input.request_id));
    fields.insert("actor".into(), json!("owner"));
    let tx = db.transaction()?;
    let previous: Option<(i64, String, String)> = tx.query_row(
        "SELECT seq,kind,payload FROM events WHERE run=?1 AND kind LIKE 'memory.%'
           AND json_extract(payload,'$.request_id')=?2 ORDER BY seq LIMIT 1",
        params![run, input.request_id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    ).optional()?;
    if let Some((seq, previous_kind, previous_payload)) = previous {
        let previous_payload: serde_json::Value = serde_json::from_str(&previous_payload)?;
        ensure!(
            previous_kind == kind && previous_payload == payload,
            Code::IdentityConflict.required(Some(run), "memory_record_request_immutable")
        );
        return CommandReply::encoded(&Receipt { seq, replayed: true });
    }
    let cause: i64 = tx.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0))?;
    let seq = crate::journal::append_explicit(
        &tx, run, kind, cause, payload,
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("owner_memory"),
            subject: SubjectId::Config(&input.project_id), turn: None, kind_version: 1,
        },
    )?;
    tx.commit()?;
    CommandReply::encoded(&Receipt { seq, replayed: false })
}

#[cfg(test)]
#[path = "memory_record_tests.rs"]
mod tests;
