//! Per-role context compaction (SYN-5244), now a legacy reader.
//!
//! Compaction released a provider-side thread when the role's context crossed
//! its trigger. No dispatchable provider keeps such a thread, so no new
//! compaction fires; runs recorded before the retired provider was removed
//! keep their `context.compacted` facts and recaps readable.
use crate::blobs::BlobRef;
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS role_compactions(
    run TEXT,role TEXT,seq INTEGER,turn_rowid INTEGER,sha256 TEXT,bytes INTEGER,
    PRIMARY KEY(run,role,seq)
);";

pub(crate) const CONTEXT_COMPACTED: &str = "context.compacted";

/// Compaction due at a reservation. Always `None`: no dispatchable provider
/// holds a thread whose context could be compacted.
pub(crate) fn prepare(
    _tx: &Transaction<'_>,
    _run: &str,
    _role: &str,
    _provider: &str,
    _model: Option<&str>,
    _through: i64,
) -> Result<Option<i64>> {
    Ok(None)
}

/// The last turn (its rowid) that `role`'s recap covers, or 0. The role's own context starts after it.
pub(crate) fn covered_through(db: &Connection, run: &str, role: &str) -> Result<i64> {
    Ok(db.query_row(
        "SELECT COALESCE(MAX(turn_rowid),0) FROM role_compactions WHERE run=? AND role=?",
        params![run, role],
        |row| row.get(0),
    )?)
}

/// The latest compaction recap for `role`, carried into a fresh thread's context.
pub(crate) fn recap(db: &Connection, run: &str, role: &str) -> Result<Option<String>> {
    let latest = db
        .query_row(
            "SELECT sha256,bytes FROM role_compactions WHERE run=? AND role=?
              ORDER BY seq DESC LIMIT 1",
            params![run, role],
            |row| {
                Ok(BlobRef {
                    sha256: row.get(0)?,
                    bytes: row.get(1)?,
                })
            },
        )
        .optional()?;
    let Some(blob) = latest else {
        return Ok(None);
    };
    let body: Vec<u8> = db
        .query_row(
            "SELECT b.body FROM run_blobs r JOIN blobs b USING(sha256)
              WHERE r.run=? AND r.sha256=?",
            params![run, blob.sha256],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            anyhow::Error::from(
                DomainRefusalCode::CompactionSummaryMissing
                    .required(Some(run), "compaction_summary_blob_present"),
            )
        })?;
    ensure!(
        body.len() == blob.bytes,
        DomainRefusalCode::CompactionSummaryMissing.limit(
            Some(run),
            "compaction_summary_bytes_eq",
            blob.bytes as u64,
            body.len() as u64
        )
    );
    Ok(Some(String::from_utf8(body).map_err(|_| {
        anyhow::Error::from(
            DomainRefusalCode::CompactionSummaryMissing
                .required(Some(run), "compaction_summary_utf8"),
        )
    })?))
}
