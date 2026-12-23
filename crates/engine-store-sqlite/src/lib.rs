//! SQLite implementation of the v2 journal port. See `docs/engine-v2/02-spec.md`.

#![forbid(unsafe_code)]

use engine_core::ports::{
    AppendReceipt, Record, Seq, Store, StoreError, validate_append, validate_read,
};
use engine_core::{EntityId, Fact};
use rusqlite::{Connection, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use std::error::Error;
use std::path::Path;
use std::time::Duration;

const BUSY_TIMEOUT: Duration = Duration::from_secs(2);

const INITIALIZE: &str = "
    PRAGMA foreign_keys = ON;
    PRAGMA synchronous = FULL;
    CREATE TABLE IF NOT EXISTS engine_v2_facts (
        run TEXT NOT NULL,
        seq INTEGER NOT NULL CHECK (seq > 0),
        body TEXT NOT NULL,
        PRIMARY KEY (run, seq)
    ) WITHOUT ROWID;
";

#[derive(Debug)]
pub struct SqliteStore {
    connection: Connection,
}

#[derive(Serialize)]
struct BodyRef<'fact> {
    schema: Schema,
    fact: &'fact Fact,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Body {
    #[serde(rename = "schema")]
    _schema: Schema,
    fact: Fact,
}

#[derive(Deserialize, Serialize)]
enum Schema {
    #[serde(rename = "synth-code.v2")]
    V2,
}

impl SqliteStore {
    pub fn open(path: &Path) -> Result<Self, StoreError> {
        let connection = Connection::open(path).map_err(backend("open journal"))?;
        connection
            .busy_timeout(BUSY_TIMEOUT)
            .map_err(backend("set journal busy timeout"))?;
        let mode: String = connection
            .query_row("PRAGMA journal_mode = WAL", [], |row| row.get(0))
            .map_err(backend("enable journal WAL"))?;
        if mode != "wal" {
            return Err(backend("enable journal WAL")(UnsupportedJournalMode {
                actual: mode,
            }));
        }
        connection
            .execute_batch(INITIALIZE)
            .map_err(backend("initialize journal"))?;
        Ok(Self { connection })
    }
}

impl Store for SqliteStore {
    fn append(
        &mut self,
        run: &EntityId,
        expected_head: Seq,
        facts: &[Fact],
    ) -> Result<AppendReceipt, StoreError> {
        let receipt = validate_append(expected_head, facts.len())?;
        let encoded = facts
            .iter()
            .map(|fact| {
                serde_json::to_string(&BodyRef {
                    schema: Schema::V2,
                    fact,
                })
                .map_err(backend("encode journal fact"))
            })
            .collect::<Result<Vec<_>, _>>()?;

        let transaction = self
            .connection
            .transaction_with_behavior(TransactionBehavior::Immediate)
            .map_err(backend("begin journal append"))?;
        let actual: Seq = transaction
            .query_row(
                "SELECT COALESCE(MAX(seq), 0) FROM engine_v2_facts WHERE run = ?",
                [&run.0],
                |row| row.get(0),
            )
            .map_err(backend("read journal head"))?;
        if actual != expected_head {
            return Err(StoreError::Conflict {
                expected: expected_head,
                actual,
            });
        }
        {
            let mut insert = transaction
                .prepare_cached("INSERT INTO engine_v2_facts (run, seq, body) VALUES (?, ?, ?)")
                .map_err(backend("prepare journal insert"))?;
            for (seq, body) in (receipt.first..=receipt.last).zip(encoded) {
                insert
                    .execute(params![&run.0, seq, body])
                    .map_err(backend("insert journal fact"))?;
            }
        }
        transaction
            .commit()
            .map_err(|source| StoreError::CommitInDoubt {
                run: run.clone(),
                receipt,
                source: Box::new(source),
            })?;
        Ok(receipt)
    }

    fn read_after(
        &self,
        run: &EntityId,
        after: Seq,
        limit: usize,
    ) -> Result<Vec<Record>, StoreError> {
        validate_read(after, limit)?;
        let mut statement = self.connection.prepare_cached(
            "SELECT seq, body FROM engine_v2_facts WHERE run = ? AND seq > ? ORDER BY seq LIMIT ?",
        ).map_err(backend("prepare journal page"))?;
        let mut rows = statement
            .query(params![&run.0, after, limit])
            .map_err(backend("query journal page"))?;
        let mut records = Vec::new();
        while let Some(row) = rows.next().map_err(backend("read journal row"))? {
            let seq = row.get(0).map_err(backend("decode journal sequence"))?;
            let encoded: String = row.get(1).map_err(backend("read journal body"))?;
            let body: Body =
                serde_json::from_str(&encoded).map_err(backend("decode journal fact"))?;
            records.push(Record {
                seq,
                fact: body.fact,
            });
        }
        Ok(records)
    }
}

#[derive(Debug, thiserror::Error)]
#[error("expected wal, SQLite reported {actual}")]
struct UnsupportedJournalMode {
    actual: String,
}

fn backend<Source: Error + Send + Sync + 'static>(
    operation: &'static str,
) -> impl FnOnce(Source) -> StoreError {
    move |source| StoreError::Backend {
        operation,
        source: Box::new(source),
    }
}
