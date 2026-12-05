//! Both ports obey one contract; the SQLite cases exercise real file-backed WAL.

use engine_core::decision::{Change, Open};
use engine_core::lifecycle::InputChange;
use engine_core::memory_store::MemoryStore;
use engine_core::ports::{
    AppendReceipt, BATCH_LIMIT, PAGE_LIMIT, Record, SEQUENCE_LIMIT, Store, StoreError,
};
use engine_core::{EntityId, Fact, State};
use engine_store_sqlite::SqliteStore;
use std::error::Error;
use std::path::{Path, PathBuf};

type TestResult = Result<(), Box<dyn Error>>;

#[test]
fn memory_store_contract() -> TestResult {
    store_contract(&mut MemoryStore::default())
}

#[test]
fn sqlite_store_contract() -> TestResult {
    with_database("contract", |path| {
        let mut writer = SqliteStore::open(path)?;
        store_contract(&mut writer)?;
        drop(writer);
        let mut reopened = SqliteStore::open(path)?;
        let run = id("run");
        assert_eq!(reopened.read_after(&run, 0, PAGE_LIMIT)?.len(), 3);
        assert_eq!(
            reopened.append(&run, 3, &[open()])?,
            AppendReceipt { first: 4, last: 4 }
        );
        Ok(())
    })
}

#[test]
fn sqlite_stale_writer_and_failed_batch_leave_no_gap() -> TestResult {
    with_database("transaction", |path| {
        let mut writer = SqliteStore::open(path)?;
        let mut second = SqliteStore::open(path)?;
        let admin = rusqlite::Connection::open(path)?;
        let run = id("run");

        assert_eq!(
            writer.append(&run, 0, &[open()])?,
            AppendReceipt { first: 1, last: 1 }
        );
        assert!(matches!(
            second.append(&run, 0, &[open()]),
            Err(StoreError::Conflict {
                expected: 0,
                actual: 1
            })
        ));

        admin.execute_batch(
            "
            CREATE TRIGGER refuse_third BEFORE INSERT ON engine_v2_facts
            WHEN NEW.seq = 3 BEGIN SELECT RAISE(ABORT, 'injected append failure'); END;
        ",
        )?;
        assert!(matches!(
            writer.append(&run, 1, &[queue(), withdraw()]),
            Err(StoreError::Backend {
                operation: "insert journal fact",
                ..
            })
        ));
        assert!(second.read_after(&run, 1, PAGE_LIMIT)?.is_empty());

        admin.execute_batch("DROP TRIGGER refuse_third;")?;
        assert_eq!(
            second.append(&run, 1, &[queue(), withdraw()])?,
            AppendReceipt { first: 2, last: 3 }
        );
        assert_eq!(
            writer.read_after(&run, 1, PAGE_LIMIT)?,
            vec![
                Record {
                    seq: 2,
                    fact: queue()
                },
                Record {
                    seq: 3,
                    fact: withdraw()
                },
            ]
        );
        Ok(())
    })
}

#[test]
fn sqlite_commit_error_carries_uncertain_range_for_readback() -> TestResult {
    with_database("commit", |path| {
        let mut writer = SqliteStore::open(path)?;
        let reader = SqliteStore::open(path)?;
        let admin = rusqlite::Connection::open(path)?;
        admin.execute_batch(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY);
             CREATE TABLE child (
                 id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED
             );
             CREATE TRIGGER defer_refusal AFTER INSERT ON engine_v2_facts
             BEGIN INSERT INTO child VALUES (NEW.seq); END;",
        )?;
        let run = id("run");
        match writer.append(&run, 0, &[open(), queue()]) {
            Err(StoreError::CommitInDoubt {
                run: actual_run,
                receipt,
                source,
            }) => {
                assert_eq!(actual_run, run);
                assert_eq!(receipt, AppendReceipt { first: 1, last: 2 });
                assert!(source.downcast_ref::<rusqlite::Error>().is_some());
            }
            other => panic!("expected an uncertain commit, got {other:?}"),
        }
        assert!(reader.read_after(&run, 0, PAGE_LIMIT)?.is_empty());
        admin.execute_batch("DROP TRIGGER defer_refusal;")?;
        assert_eq!(
            writer.append(&run, 0, &[open(), queue()])?,
            AppendReceipt { first: 1, last: 2 },
        );
        Ok(())
    })
}

fn store_contract(store: &mut impl Store) -> TestResult {
    let run = id("run");
    let other = id("other");
    assert!(store.read_after(&run, 0, 1)?.is_empty());
    assert!(matches!(
        store.append(&run, 0, &[]),
        Err(StoreError::BatchLimit {
            actual: 0,
            maximum: BATCH_LIMIT
        })
    ));
    assert!(matches!(
        store.append(&run, 0, &vec![open(); BATCH_LIMIT + 1]),
        Err(StoreError::BatchLimit { .. })
    ));
    assert!(matches!(
        store.append(&run, SEQUENCE_LIMIT, &[open()]),
        Err(StoreError::SequenceLimit { .. })
    ));
    assert!(matches!(
        store.read_after(&run, SEQUENCE_LIMIT + 1, 1),
        Err(StoreError::SequenceLimit { .. })
    ));
    for limit in [0, PAGE_LIMIT + 1] {
        assert!(
            matches!(store.read_after(&run, 0, limit), Err(StoreError::PageLimit { actual, maximum: PAGE_LIMIT }) if actual == limit)
        );
    }

    assert_eq!(
        store.append(&run, 0, &[open(), queue()])?,
        AppendReceipt { first: 1, last: 2 }
    );
    assert_eq!(
        store.append(&other, 0, &[open()])?,
        AppendReceipt { first: 1, last: 1 }
    );
    assert!(matches!(
        store.append(&run, 1, &[withdraw()]),
        Err(StoreError::Conflict {
            expected: 1,
            actual: 2
        })
    ));
    assert_eq!(
        store.append(&run, 2, &[withdraw()])?,
        AppendReceipt { first: 3, last: 3 }
    );

    let first = store.read_after(&run, 0, 1)?;
    assert_eq!(
        first,
        vec![Record {
            seq: 1,
            fact: open()
        }]
    );
    let rest = store.read_after(&run, 1, PAGE_LIMIT)?;
    assert_eq!(
        rest,
        vec![
            Record {
                seq: 2,
                fact: queue()
            },
            Record {
                seq: 3,
                fact: withdraw()
            }
        ]
    );
    assert!(store.read_after(&run, 3, 1)?.is_empty());
    assert!(store.read_after(&run, 999, 1)?.is_empty());
    assert_eq!(store.read_after(&other, 0, PAGE_LIMIT)?, first);
    let mut replay = State::default();
    for record in first.into_iter().chain(rest) {
        replay.apply(&record.fact)?;
    }
    assert_eq!(
        replay
            .get(engine_core::lifecycle::EntityKind::Input, &id("input"))
            .map(engine_core::decision::Entity::phase),
        Some("withdrawn")
    );
    Ok(())
}

fn with_database(name: &str, run: impl FnOnce(&Path) -> TestResult) -> TestResult {
    let dir = PathBuf::from("target").join(format!("sqlite-{name}-{}", std::process::id()));
    std::fs::create_dir_all("target")?;
    std::fs::create_dir(&dir)?;
    let result = run(&dir.join("journal.sqlite3"));
    let cleanup = std::fs::remove_dir_all(&dir);
    result?;
    cleanup?;
    Ok(())
}

fn id(value: &str) -> EntityId {
    EntityId(value.into())
}

fn open() -> Fact {
    Fact::Opened {
        id: id("input"),
        initial: Open::Input,
    }
}

fn queue() -> Fact {
    Fact::Changed {
        id: id("input"),
        change: Change::Input(InputChange::Queue),
    }
}

fn withdraw() -> Fact {
    Fact::Changed {
        id: id("input"),
        change: Change::Input(InputChange::Withdraw),
    }
}
