//! A panel over a launched job's Glyph stream reads the job's settlement.
//!
//! The launcher names a job's stream `job-<first 32 hex of the job id>`. The stream itself
//! may never send `source.ended`, so without this a panel kept reading `running` after the
//! job settled and its stale check flagged a finished job "Data stalled" (06B D2). A settled
//! job reads Finished (or Failed), and a panel's stale check holds on a finished source.

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};

use crate::monitors::model::SourceStatus;

const JOB_STREAM_PREFIX: &str = "job-";
const JOB_STREAM_HEX: usize = 32;

fn job_prefix(source: &str) -> Option<&str> {
    source
        .strip_prefix(JOB_STREAM_PREFIX)
        .filter(|hex| hex.len() == JOB_STREAM_HEX && hex.bytes().all(|byte| byte.is_ascii_hexdigit()))
}

/// Whether `source` is the stream of a launched job.
pub(crate) fn is_job(source: &str) -> bool {
    job_prefix(source).is_some()
}

/// The settled status of the job behind `source`, or `None` when `source` is not a job
/// stream or its job has not settled.
pub(crate) fn settled_status(db: &Connection, run: &str, source: &str) -> Result<Option<SourceStatus>> {
    let Some(prefix) = job_prefix(source) else {
        return Ok(None);
    };
    let kind: Option<String> = db
        .query_row(
            "SELECT kind FROM events WHERE run=?1 AND kind IN ('job.launch.settled','job.failed')
               AND substr(json_extract(payload,'$.job'),1,?3)=?2
             ORDER BY seq DESC LIMIT 1",
            params![run, prefix.to_ascii_lowercase(), i64::try_from(JOB_STREAM_HEX)?],
            |row| row.get(0),
        )
        .optional()?;
    Ok(kind.map(|kind| if kind == "job.failed" { SourceStatus::Failed } else { SourceStatus::Finished }))
}
