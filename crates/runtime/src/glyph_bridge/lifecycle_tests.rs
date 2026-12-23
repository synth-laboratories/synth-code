//! lane:advfail (SYN-6427): a Glyph producer that reports its run failed reads Failed.
use super::*;
use crate::monitors::model::SourceStatus;
use std::io::Write;

const RUN: &str = "advfail-glyph";
const STREAM: &str = "gepa";
const RUN_ID: &str = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";

fn row(seq: u64, kind: &str, subject: &str, body: Value) -> String {
    format!(
        "{}\n",
        json!({"schema": row::SCHEMA_V2, "run_id": RUN_ID, "producer_id": "p", "epoch": "e", "seq": seq,
               "kind": kind, "subject": subject, "body": body})
    )
}

fn append(path: &Path, text: &str) -> Result<()> {
    std::fs::OpenOptions::new().create(true).append(true).open(path)?.write_all(text.as_bytes())?;
    Ok(())
}

fn status(db: &mut rusqlite::Connection, at: i64) -> Result<SourceStatus> {
    let tx = db.transaction()?;
    pass(&tx, at)?;
    let observed = observe(&tx, RUN, STREAM, u64::try_from(at)?)?.map_err(|refused| anyhow::anyhow!("{refused:?}"))?;
    tx.commit()?;
    Ok(observed.status)
}

#[test]
fn a_failed_run_lifecycle_reads_failed_even_after_the_source_ends() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("advfail-glyph-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let file = dir.join("producer.ndjson");
    {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        register(&tx, RUN, &Registration { stream: STREAM.into(), endpoint: file.clone(), window_ms: None, stall_ms: None })?;
        tx.commit()?;
    }
    append(&file, &row(1, "hillclimb:progress", RUN_ID, json!({"lifecycle": "running"})))?;
    assert_eq!(status(&mut db, 1_000)?, SourceStatus::Running);
    // A non-run subject's progress is not the run's lifecycle.
    append(&file, &row(2, "hillclimb:progress", "candidate-1", json!({"lifecycle": "failed"})))?;
    assert_eq!(status(&mut db, 2_000)?, SourceStatus::Running, "a candidate's lifecycle read as the run's");
    append(&file, &row(3, "hillclimb:progress", RUN_ID, json!({"lifecycle": "failed"})))?;
    append(&file, &row(4, "finalize", RUN_ID, json!({})))?;
    assert_eq!(status(&mut db, 3_000)?, SourceStatus::Failed, "a failed run lifecycle did not read Failed over Ended");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn the_lifecycle_migration_adds_its_column_once() -> Result<()> {
    let mut db = rusqlite::Connection::open_in_memory()?;
    let tx = db.transaction()?;
    tx.execute_batch(SCHEMA)?;
    migrate_lifecycle(&tx)?;
    migrate_lifecycle(&tx)?;
    let columns: i64 =
        tx.query_row("SELECT count(*) FROM pragma_table_info('glyph_sources') WHERE name='lifecycle'", [], |r| r.get(0))?;
    assert_eq!(columns, 1);
    Ok(())
}

#[test]
fn command_wake_includes_exit_and_duration_even_without_finalize() -> Result<()> {
    for (name, lifecycle, exit, expected) in [
        ("command-timeout", "failed", -15, SourceStatus::Failed),
        ("command-error", "failed", 3, SourceStatus::Failed),
        ("command-clean", "completed", 0, SourceStatus::Finished),
    ] {
        let dir = std::env::temp_dir().join(format!("{name}-{}", std::process::id()));
        std::fs::create_dir(&dir)?;
        let file = dir.join("producer.ndjson");
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        register(&tx, RUN, &Registration {
            stream: name.into(), endpoint: file.clone(), window_ms: None, stall_ms: None,
        })?;
        let body = json!({
            "closed_by": "worker", "exit_status": exit, "duration_ms": 90176, "lifecycle": lifecycle,
        });
        append(&file, &row(1, "command:progress", "child", body.clone()))?;
        pass(&tx, 100)?;
        let read = |at| observe(&tx, RUN, name, at)?.map_err(|refused| anyhow::anyhow!("{refused:?}"));
        assert!(read(100)?.fields.is_empty());
        append(&file, &row(2, "command:progress", RUN_ID, body))?;
        if exit == 0 {
            append(&file, &row(3, "finalize", RUN_ID, json!({})))?;
        }
        pass(&tx, 101)?;
        let first = read(101)?;
        assert_eq!(first.status, expected);
        assert_eq!(first.fields.get("exit_status"), Some(&f64::from(exit)));
        assert_eq!(first.fields.get("duration_ms"), Some(&90176.0));
        pass(&tx, 102)?;
        assert_eq!(read(102)?.digest, first.digest);
        tx.commit()?;
        drop(db);
        std::fs::remove_dir_all(dir)?;
    }
    Ok(())
}
