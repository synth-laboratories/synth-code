//! The owner's Stop that arrived after its job settled: one `job.stop.refused` fact so every
//! client can show "Stop ignored · <operation> already finished" (06B D1). The refusal the
//! owner's launcher returned is unchanged; this only records it. Idempotent per `request_id`.
//! A job the journal never bound, or one still running, is refused with nothing written:
//! a refusal record for a live job would be false. Other jobs (a successor) are untouched.

use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::domain_refusal::DomainRefusalCode as Code;
use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use crate::journal_reply::CommandReply;
use crate::protocol::Request;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const KIND: &str = "job.stop.refused";

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Reason {
    AlreadyFinished,
    Replaced,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct StopRefused {
    job: String,
    operation: String,
    reason: Reason,
    request_id: String,
}

#[derive(Serialize)]
struct Receipt<'a> {
    job: &'a str,
    seq: i64,
    replayed: bool,
}

#[derive(Deserialize)]
struct Recorded {
    job: String,
    operation: String,
    reason: Reason,
}

pub(crate) fn record(db: &mut Connection, request: &Request, input: &StopRefused) -> Result<CommandReply> {
    ensure!(
        request.version == 2 && request.viewer.is_none(),
        Refusal {
            code: RefusalCode::ViewerAccessDenied, stage: Stage::Request,
            retryable: false, retry_after_ms: None, failed_check: "job_stop_refused_owner_v2",
            expected: CheckValue::Flag(true), actual: CheckValue::Flag(false),
            ids: FaultIds::default(),
        }
    );
    let run = request.run.as_str();
    ensure!(
        input.job.len() == 64 && input.job.bytes().all(|byte| byte.is_ascii_hexdigit())
            && crate::journal::identifier(&input.request_id)
            && !input.operation.is_empty() && input.operation.len() <= 256,
        Code::InvalidTarget.required(Some(run), "job_stop_refused_payload_valid")
    );
    let tx = db.transaction()?;
    let previous: Option<(i64, String)> = tx.query_row(
        "SELECT seq,payload FROM events WHERE run=?1 AND kind=?2
           AND json_extract(payload,'$.request_id')=?3 ORDER BY seq LIMIT 1",
        params![run, KIND, input.request_id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    if let Some((seq, payload)) = previous {
        let recorded: Recorded = serde_json::from_str(&payload)?;
        ensure!(
            recorded.job == input.job && recorded.operation == input.operation && recorded.reason == input.reason,
            Code::IdentityConflict.required(Some(run), "job_stop_refused_request_immutable")
        );
        return CommandReply::encoded(&Receipt { job: &input.job, seq, replayed: true });
    }
    let custody: Option<(String, Option<i64>)> = tx.query_row(
        "SELECT operation,terminal_seq FROM launcher_job_custody_v1 WHERE run=?1 AND job=?2",
        params![run, input.job],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    let Some((operation, terminal_seq)) = custody else {
        return Err(Code::InvalidTarget.required(Some(run), "job_stop_refused_job_known").into());
    };
    ensure!(
        operation == input.operation,
        Code::InvalidTarget.required(Some(run), "job_stop_refused_operation_matches")
    );
    let Some(terminal_seq) = terminal_seq else {
        return Err(Code::InvalidTarget.required(Some(run), "job_stop_refused_job_settled").into());
    };
    let seq = crate::journal::append_explicit(
        &tx, run, KIND, terminal_seq,
        json!({"job": input.job, "operation": input.operation, "reason": input.reason,
               "request_id": input.request_id, "actor": "owner"}),
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("owner_job_stop"),
            subject: SubjectId::Job(&input.job), turn: None, kind_version: 1,
        },
    )?;
    tx.commit()?;
    CommandReply::encoded(&Receipt { job: &input.job, seq, replayed: false })
}

#[cfg(test)]
#[path = "job_stop_refusal_tests.rs"]
mod tests;
