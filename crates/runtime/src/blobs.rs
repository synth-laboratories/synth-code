//! Content-addressed bytes. A run may read only blobs linked by its own writes.
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::domain_refusal::DomainRefusalCode;

pub(crate) const MAX_PAGE_BYTES: u32 = 32768;
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS blobs (
    sha256 TEXT PRIMARY KEY,
    body BLOB NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS run_blobs (
    run TEXT NOT NULL REFERENCES runs(run),
    sha256 TEXT NOT NULL REFERENCES blobs(sha256),
    PRIMARY KEY(run,sha256)
) WITHOUT ROWID;";

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct BlobRef {
    pub(crate) sha256: String,
    pub(crate) bytes: usize,
}

#[derive(Debug, Serialize)]
pub(crate) struct BlobPage {
    pub(crate) bytes: u64,
    pub(crate) offset: u64,
    pub(crate) hex: String,
}

/// Attach the bytes in the same transaction that publishes the referring fact.
pub(crate) fn put(tx: &Transaction<'_>, run: &str, body: &[u8]) -> Result<BlobRef> {
    let sha256 = format!("{:x}", Sha256::digest(body));
    tx.execute(
        "INSERT INTO blobs(sha256,body) VALUES(?,?) ON CONFLICT(sha256) DO NOTHING",
        params![sha256, body],
    )?;
    tx.execute(
        "INSERT INTO run_blobs(run,sha256) VALUES(?,?) ON CONFLICT(run,sha256) DO NOTHING",
        params![run, sha256],
    )?;
    Ok(BlobRef {
        sha256,
        bytes: body.len(),
    })
}

pub(crate) fn page(
    db: &Connection,
    run: &str,
    digest: &str,
    offset: u64,
    limit: u32,
) -> Result<BlobPage> {
    ensure!(
        digest.len() == 64
            && digest
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        DomainRefusalCode::InvalidBlobId.required(Some(run), "lowercase_sha256")
    );
    ensure!(
        (1..=MAX_PAGE_BYTES).contains(&limit),
        DomainRefusalCode::InvalidBlobPage.range(
            Some(run),
            "blob_page_bytes",
            1,
            MAX_PAGE_BYTES.into(),
            limit.into()
        )
    );
    // SQL substr is one-based. An unrepresentable requested offset always
    // exceeds the length of a SQLite value, and is refused below.
    let start = i64::try_from(offset.saturating_add(1)).unwrap_or(i64::MAX);
    let (bytes, hex): (u64, String) = db
        .query_row(
            "SELECT length(b.body),hex(substr(b.body,?3,?4)) FROM run_blobs r
         JOIN blobs b USING(sha256) WHERE r.run=?1 AND r.sha256=?2",
            params![run, digest, start, limit],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| DomainRefusalCode::UnknownBlob.required(Some(run), "blob_linked_to_run"))?;
    ensure!(
        offset <= bytes,
        DomainRefusalCode::InvalidBlobOffset.limit(
            Some(run),
            "blob_offset_lte_bytes",
            bytes,
            offset
        )
    );
    Ok(BlobPage { bytes, offset, hex })
}

/// Materialize one bounded text input for delivery.
pub(crate) fn text(
    db: &Connection,
    run: &str,
    digest: &str,
    declared_bytes: u64,
    max_bytes: u64,
) -> Result<String> {
    String::from_utf8(body(db, run, digest, declared_bytes, max_bytes)?).map_err(|_| {
        DomainRefusalCode::InvalidBlobEncoding
            .required(Some(run), "blob_utf8")
            .into()
    })
}

/// One whole body. Length checks precede loading it, so a small declared size
/// cannot cause an oversized allocation.
pub(crate) fn body(
    db: &Connection,
    run: &str,
    digest: &str,
    declared_bytes: u64,
    max_bytes: u64,
) -> Result<Vec<u8>> {
    ensure!(
        declared_bytes <= max_bytes,
        DomainRefusalCode::BlobTooLarge.limit(
            Some(run),
            "blob_bytes_lte",
            max_bytes,
            declared_bytes
        )
    );
    let (actual, body): (u64, Option<Vec<u8>>) = db
        .query_row(
            "SELECT length(b.body),CASE WHEN length(b.body)=?3 THEN b.body END
             FROM run_blobs r JOIN blobs b USING(sha256) WHERE r.run=?1 AND r.sha256=?2",
            params![run, digest, declared_bytes],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| DomainRefusalCode::UnknownBlob.required(Some(run), "blob_linked_to_run"))?;
    ensure!(
        actual == declared_bytes,
        DomainRefusalCode::BlobSizeMismatch.limit(
            Some(run),
            "blob_bytes_eq",
            actual,
            declared_bytes
        )
    );
    body.context("linked_blob_body_missing")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blob_text_requires_run_link_and_declared_size() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "PRAGMA foreign_keys=ON;
             CREATE TABLE runs (run TEXT PRIMARY KEY);
             INSERT INTO runs VALUES ('owned'), ('other');",
        )?;
        db.execute_batch(SCHEMA)?;
        let owned = db.transaction()?;
        let text_body = "é🧪".as_bytes();
        let reference = put(&owned, "owned", text_body)?;
        owned.commit()?;
        let bytes = reference.bytes as u64;
        assert_eq!(text(&db, "owned", &reference.sha256, bytes, bytes)?, "é🧪");
        let cross_run = text(&db, "other", &reference.sha256, bytes, bytes)
            .err()
            .context("foreign run read an unlinked blob")?;
        assert!(
            cross_run.to_string().contains("unknown_blob"),
            "{cross_run}"
        );
        let wrong_size = text(&db, "owned", &reference.sha256, 1, bytes)
            .err()
            .context("blob read accepted a mismatched length")?;
        assert!(
            wrong_size.to_string().contains("blob_size_mismatch"),
            "{wrong_size}"
        );
        Ok(())
    }
}
