//! Inspect the journal header without invoking any write-capable initialization.

use anyhow::Result;
use rusqlite::{Connection, OpenFlags};
use std::fmt;
use std::path::Path;
use std::time::Duration;

const BUSY_TIMEOUT: Duration = Duration::from_millis(engine_core::limits::JOURNAL_BUSY_TIMEOUT_MS);

pub(crate) const JOURNAL_VERSION: u64 = 2;
pub(crate) const APPLICATION_ID: u32 = 0x53594332;

/// Which older history store a refused journal is, read from its schema alone.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum LegacyStore {
    /// Beta v1 journal: `events(run, seq, ...)`; `synth-code convert-v1-history DEST`.
    BetaV1,
    /// Public v0.01 runtime store: `streams` + `events(stream, sequence, body, digest)`;
    /// `synth-code convert-v0.01-history STORE DEST`.
    PublicV001,
    /// Journal created by a newer Synth Code release (`user_version > JOURNAL_VERSION`).
    FutureVersion,
    /// Neither shape; the refusal names both conversions.
    Unrecognized,
}

impl LegacyStore {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::BetaV1 => "beta_v1_journal",
            Self::PublicV001 => "public_v0.01_store",
            Self::FutureVersion => "future_journal_version",
            Self::Unrecognized => "unrecognized_store",
        }
    }

    fn guidance(self) -> &'static str {
        match self {
            Self::BetaV1 => "export its history with `synth-code convert-v1-history DEST`",
            Self::PublicV001 => {
                "export its history with `synth-code convert-v0.01-history STORE DEST` (STORE is the directory holding journal.sqlite)"
            }
            Self::FutureVersion => {
                "upgrade Synth Code to open this journal; do not downgrade or run legacy history converters"
            }
            Self::Unrecognized => {
                "export a beta v1 journal with `synth-code convert-v1-history DEST`, or a public v0.01 store with `synth-code convert-v0.01-history STORE DEST`"
            }
        }
    }
}

/// Typed startup refusal for a journal this writer must not open; code `journal_schema_unsupported`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct JournalSchemaUnsupported {
    pub(crate) store: LegacyStore,
    pub(crate) user_version: u64,
    pub(crate) application_id: u32,
}

impl JournalSchemaUnsupported {
    pub(crate) const CODE: &'static str = "journal_schema_unsupported";
}

impl fmt::Display for JournalSchemaUnsupported {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{}: expected synth-code.v2, found {} (SQLite user_version={}, application_id={:#x}); {}",
            Self::CODE,
            self.store.as_str(),
            self.user_version,
            self.application_id,
            self.store.guidance()
        )
    }
}

impl std::error::Error for JournalSchemaUnsupported {}

pub(crate) fn open_existing(path: &Path) -> Result<()> {
    if path.try_exists()? {
        let existing = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        existing.busy_timeout(BUSY_TIMEOUT)?;
        check_version(&existing)?;
    }
    Ok(())
}

pub(crate) fn check_version(db: &Connection) -> Result<u64> {
    let version = db.pragma_query_value(None, "user_version", |row| row.get::<_, u64>(0))?;
    if version == 0 {
        let empty = db.query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM sqlite_schema)",
            [],
            |row| row.get::<_, bool>(0),
        )?;
        if empty {
            return Ok(version);
        }
    }
    let application_id =
        db.pragma_query_value(None, "application_id", |row| row.get::<_, u32>(0))?;
    if version == JOURNAL_VERSION && application_id == APPLICATION_ID {
        return Ok(version);
    }
    let store = if application_id == APPLICATION_ID && version > JOURNAL_VERSION {
        LegacyStore::FutureVersion
    } else {
        classify(db)?
    };
    Err(JournalSchemaUnsupported {
        store,
        user_version: version,
        application_id,
    }
    .into())
}

/// Read-only schema probe: column names of `events` and whether `streams` exists.
fn classify(db: &Connection) -> Result<LegacyStore> {
    let has_column = |table: &str, column: &str| -> Result<bool> {
        Ok(db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2)",
            [table, column],
            |row| row.get::<_, bool>(0),
        )?)
    };
    Ok(if has_column("streams", "head")? && has_column("events", "stream")? {
        LegacyStore::PublicV001
    } else if has_column("events", "run")? {
        LegacyStore::BetaV1
    } else {
        LegacyStore::Unrecognized
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn refusal(schema: &str) -> Result<JournalSchemaUnsupported> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(schema)?;
        match check_version(&db) {
            Ok(version) => anyhow::bail!("schema accepted at version {version}"),
            Err(error) => Ok(error.downcast::<JournalSchemaUnsupported>()?),
        }
    }

    #[test]
    fn history_startup_refuses_a_public_v001_store_with_its_converter() -> Result<()> {
        let refused = refusal(
            "CREATE TABLE streams(id TEXT PRIMARY KEY, head INTEGER);
             CREATE TABLE events(stream TEXT, sequence INTEGER, body TEXT, digest TEXT);
             PRAGMA user_version=1;",
        )?;
        assert_eq!(refused.store, LegacyStore::PublicV001);
        assert_eq!(refused.user_version, 1);
        let message = refused.to_string();
        assert!(message.starts_with("journal_schema_unsupported: "), "{message}");
        assert!(message.contains("public_v0.01_store"), "{message}");
        assert!(message.contains("synth-code convert-v0.01-history STORE DEST"), "{message}");
        assert!(!message.contains("convert-v1-history"), "{message}");
        Ok(())
    }

    #[test]
    fn history_startup_refuses_a_beta_v1_journal_with_its_converter() -> Result<()> {
        let refused = refusal(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, cause INTEGER, payload TEXT NOT NULL);
             PRAGMA user_version=1;",
        )?;
        assert_eq!(refused.store, LegacyStore::BetaV1);
        let message = refused.to_string();
        assert!(message.starts_with("journal_schema_unsupported: "), "{message}");
        assert!(message.contains("synth-code convert-v1-history DEST"), "{message}");
        assert!(!message.contains("convert-v0.01-history"), "{message}");
        Ok(())
    }

    #[test]
    fn history_startup_names_both_converters_for_an_unrecognized_store() -> Result<()> {
        let refused = refusal("CREATE TABLE other(x); PRAGMA user_version=7;")?;
        assert_eq!(refused.store, LegacyStore::Unrecognized);
        let message = refused.to_string();
        assert!(message.contains("convert-v1-history"), "{message}");
        assert!(message.contains("convert-v0.01-history STORE DEST"), "{message}");
        Ok(())
    }

    #[test]
    fn history_startup_refuses_future_journal_version_without_suggesting_legacy_converters() -> Result<()> {
        let refused = refusal(&format!(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, cause INTEGER, payload TEXT NOT NULL);
             PRAGMA application_id={APPLICATION_ID};
             PRAGMA user_version=3;"
        ))?;
        assert_eq!(refused.store, LegacyStore::FutureVersion);
        assert_eq!(refused.user_version, 3);
        assert_eq!(refused.application_id, APPLICATION_ID);
        let message = refused.to_string();
        assert!(message.starts_with("journal_schema_unsupported: "), "{message}");
        assert!(message.contains("future_journal_version"), "{message}");
        assert!(!message.contains("beta_v1_journal"), "{message}");
        assert!(!message.contains("convert-v1-history"), "{message}");
        assert!(!message.contains("convert-v0.01-history"), "{message}");
        Ok(())
    }

    #[test]
    fn history_startup_accepts_empty_and_current_journals() -> Result<()> {
        let db = Connection::open_in_memory()?;
        assert_eq!(check_version(&db)?, 0);
        db.pragma_update(None, "application_id", APPLICATION_ID)?;
        db.pragma_update(None, "user_version", JOURNAL_VERSION)?;
        assert_eq!(check_version(&db)?, JOURNAL_VERSION);
        Ok(())
    }
}
