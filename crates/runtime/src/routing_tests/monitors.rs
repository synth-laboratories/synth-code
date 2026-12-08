//! SYN-6424: monitors on a real journal through `wakes::ticker::journal_pass` at injected,
//! driver-observed time: a `journal:` monitor fires once and wakes its owner once, cooldown
//! holds across passes, a reopened journal neither loses nor repeats a fire, and `stale`
//! measures from the pass that first saw the change.
use super::{initialize, request};
use crate::journal::append_explicit;
use crate::monitors::model::{Badge, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::wakes::{self, Pass};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

const RUN: &str = "routing";
const OWNER: &str = "side";
const WATCHED: &str = "test.watched";

fn configured(db: Connection) -> Result<Connection> {
    let mut db = initialize(db)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    Ok(db)
}

fn watch(db: &mut Connection, id: &str, condition: Condition, cooldown_ms: u64) -> Result<()> {
    let spec = MonitorSpec {
        source: Source::Journal { kind: WATCHED.into() },
        condition,
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    };
    let tx = db.transaction()?;
    let monitor = Monitor { id: id.into(), owner_role: OWNER.into(), spec };
    crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    tx.commit()?;
    Ok(())
}

fn pass(db: &mut Connection, observed_ms: i64) -> Result<Pass> {
    let tx = db.transaction()?;
    let pass = wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn emit(db: &mut Connection) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let seq = append_explicit(
        &tx,
        RUN,
        WATCHED,
        cause,
        json!({}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("monitor_test"),
            subject: SubjectId::Run(RUN),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(seq)
}

fn monitor_fires(db: &Connection) -> Result<i64> {
    Ok(db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'
         AND json_extract(payload,'$.key') LIKE 'monitor:%'",
        [RUN],
        |r| r.get(0),
    )?)
}

fn queued(db: &Connection) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM input_queue WHERE run=? AND target=?", [RUN, OWNER], |r| r.get(0))?)
}

fn temp_journal(tag: &str) -> Result<(std::path::PathBuf, std::path::PathBuf)> {
    let dir = std::env::temp_dir().join(format!("sc-monitors-{tag}-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let path = dir.join("journal.sqlite");
    drop(std::fs::remove_file(&path));
    Ok((dir, path))
}

#[test]
fn journal_monitor_fires_once_and_one_claim_takes_its_wake() -> Result<()> {
    const TEST: &str = "journal::routing_tests::monitors::journal_monitor_fires_once_and_one_claim_takes_its_wake";
    // A claim reserves a provider turn; run in a child whose provider interpreter is this binary.
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_none() {
        let output = std::process::Command::new(std::env::current_exe()?)
            .args(["--exact", TEST])
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .output()?;
        let stdout = String::from_utf8_lossy(&output.stdout);
        anyhow::ensure!(output.status.success(), "monitor wake claim test failed: {stdout}");
        anyhow::ensure!(stdout.contains("1 passed"), "the child ran no test: {stdout}");
        return Ok(());
    }
    let (dir, path) = temp_journal("claim")?;
    {
        let mut db = configured(Connection::open(&path)?)?;
        watch(&mut db, "watched-changed", Condition::Changed {}, 0)?;
        assert!(pass(&mut db, 1_000)?.fired.is_empty(), "a first observation fired");
        emit(&mut db)?;
        let fired = pass(&mut db, 2_000)?;
        assert_eq!(fired.fired.len(), 1);
        assert_eq!(fired.fired[0].key, "monitor:watched-changed");
        assert!(pass(&mut db, 3_000)?.fired.is_empty(), "an unchanged source fired again");
        assert_eq!(monitor_fires(&db)?, 1);
        assert_eq!(queued(&db)?, 1, "one fire queued other than one woken input");
    }
    let mut db = initialize(Connection::open(&path)?)?;
    let crate::advice::jobs::Claim::Dispatch { id, work, .. } =
        crate::input_queue::claim(&mut db)?.context("woken monitor input claim")?
    else {
        anyhow::bail!("woken monitor input did not dispatch");
    };
    assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
    let context = serde_json::to_value(&work)?["context"].as_str().context("turn context")?.to_owned();
    assert!(context.contains("watched-changed"), "{context}");
    assert!(crate::input_queue::claim(&mut db)?.is_none(), "one monitor wake claimed twice");
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn cooldown_holds_across_passes() -> Result<()> {
    let mut db = configured(Connection::open_in_memory()?)?;
    watch(&mut db, "cooled", Condition::Changed {}, 10_000)?;
    pass(&mut db, 0)?;
    emit(&mut db)?;
    assert_eq!(pass(&mut db, 1_000)?.fired.len(), 1);
    emit(&mut db)?;
    assert!(pass(&mut db, 2_000)?.fired.is_empty(), "fired inside cooldown");
    assert!(pass(&mut db, 10_999)?.fired.is_empty(), "fired inside cooldown");
    assert_eq!(pass(&mut db, 11_000)?.fired.len(), 1, "the change seen in cooldown was lost");
    assert_eq!(monitor_fires(&db)?, 2);
    Ok(())
}

#[test]
fn reopened_journal_neither_loses_nor_repeats_a_fire() -> Result<()> {
    let (dir, path) = temp_journal("reopen")?;
    {
        let mut db = configured(Connection::open(&path)?)?;
        watch(&mut db, "durable", Condition::Changed {}, 0)?;
        pass(&mut db, 0)?;
        emit(&mut db)?;
        assert_eq!(pass(&mut db, 1_000)?.fired.len(), 1);
        // Committed but not yet observed when the journal closes.
        emit(&mut db)?;
    }
    {
        let mut db = initialize(Connection::open(&path)?)?;
        assert_eq!(pass(&mut db, 2_000)?.fired.len(), 1, "a change committed before close was lost");
    }
    let mut db = initialize(Connection::open(&path)?)?;
    assert!(pass(&mut db, 3_000)?.fired.is_empty(), "a fire repeated after reopen");
    assert_eq!(monitor_fires(&db)?, 2);
    assert_eq!(queued(&db)?, 2);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn stale_measures_from_the_pass_that_first_saw_the_change() -> Result<()> {
    let mut db = configured(Connection::open_in_memory()?)?;
    watch(&mut db, "quiet", Condition::Stale { after_ms: 5_000 }, 0)?;
    assert!(pass(&mut db, 0)?.fired.is_empty());
    assert!(pass(&mut db, 4_999)?.fired.is_empty(), "stale before its window");
    assert_eq!(pass(&mut db, 5_000)?.fired.len(), 1, "a quiet journal never went stale");
    emit(&mut db)?;
    assert!(pass(&mut db, 6_000)?.fired.is_empty(), "a fresh change counted as stale");
    assert!(pass(&mut db, 10_999)?.fired.is_empty(), "stale measured from before the change");
    assert_eq!(pass(&mut db, 11_000)?.fired.len(), 1);
    Ok(())
}

/// lane:roles (SYN-6427): the Advisor's `{target}-finished`, `{target}-failed` and
/// `watch-{target}` templates watch a `job` source. Guard: `JournalSources::job` reads the
/// journal's closed `JobPhase` (`complete`, `refused`, ...), not phase names the jobs table
/// never holds, so a settled job fires its monitor once.
#[test]
fn job_monitors_fire_on_the_journals_settled_phases() -> Result<()> {
    let (_dir, path) = temp_journal("job-phases")?;
    let mut db = configured(Connection::open(&path)?)?;
    let tx = db.transaction()?;
    let seq: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    for (id, condition) in [("job-done", Condition::Finished {}), ("job-failed", Condition::Failed {})] {
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", rusqlite::params![RUN, id, seq])?;
        tx.execute("INSERT INTO jobs VALUES(?,?,?,NULL,'inkling-2-mini','running')", rusqlite::params![RUN, id, seq])?;
        let spec = MonitorSpec {
            source: Source::Job { id: id.into() },
            condition,
            every: Every::OnCommit,
            debounce_ms: 0,
            cooldown_ms: 0,
            on_fire: OnFire { badge: Badge::None },
            expires: Expires::AfterFire,
            retention: Retention::RunScoped,
        };
        let monitor = Monitor { id: format!("{id}-watch"), owner_role: OWNER.into(), spec };
        crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    }
    tx.commit()?;
    assert!(pass(&mut db, 1_000)?.fired.is_empty(), "a running job fired");
    db.execute("UPDATE jobs SET phase='complete' WHERE run=? AND id='job-done'", [RUN])?;
    db.execute("UPDATE jobs SET phase='refused' WHERE run=? AND id='job-failed'", [RUN])?;
    let mut keys: Vec<String> = pass(&mut db, 2_000)?.fired.into_iter().map(|fired| fired.key).collect();
    keys.sort();
    assert_eq!(keys, ["monitor:job-done-watch", "monitor:job-failed-watch"], "a settled job did not fire its monitor");
    assert!(pass(&mut db, 3_000)?.fired.is_empty(), "a settled job fired twice");
    Ok(())
}

/// Core creates a `hillclimb` monitor with `subagents` off (both beta and public-edition),
/// the Glyph-backed Craftax source settles, the ticker fires the monitor, and Core is woken.
#[test]
fn core_creates_hillclimb_monitor_and_wakes_when_glyph_source_settles_with_subagents_off() -> Result<()> {
    const TEST: &str = "journal::routing_tests::monitors::core_creates_hillclimb_monitor_and_wakes_when_glyph_source_settles_with_subagents_off";
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_none() {
        let output = std::process::Command::new(std::env::current_exe()?)
            .args(["--exact", TEST])
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .output()?;
        let stdout = String::from_utf8_lossy(&output.stdout);
        anyhow::ensure!(output.status.success(), "core monitor wake test failed: {stdout}");
        anyhow::ensure!(stdout.contains("1 passed"), "the child ran no test: {stdout}");
        return Ok(());
    }
    let (dir, path) = temp_journal("core-hillclimb")?;
    let source = "craftax-deadbeef1234";
    let monitor_id = "craftax-deadbeef1234-finished";
    {
        let mut db = configured(Connection::open(&path)?)?;
        let tx = db.transaction()?;
        let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
        let args = json!({
            "id": monitor_id,
            "spec": {
                "source": {"type": "hillclimb", "run": source},
                "condition": {"type": "finished"},
                "every": {"type": "on_commit"},
                "debounce_ms": 0,
                "cooldown_ms": 0,
                "on_fire": {"badge": {"type": "none"}},
                "expires": {"type": "after_fire"},
                "retention": "run_scoped",
            }
        })
        .to_string();
        let step = crate::tool_registry::StepContext {
            run: RUN,
            identity: "routing/core-1",
            step: 0,
            turn: "core-1",
            actor: "core",
            cause,
        };
        let dispatched = crate::tool_registry::ToolRegistry::for_edition().dispatch(
            &tx,
            &step,
            &crate::tool_registry::ToolCall { call_id: "m1", name: "monitor_create", arguments: &args },
        )?;
        let output: serde_json::Value = serde_json::from_str(&dispatched.settled_output().context("settled")?)?;
        assert_eq!(output["output"]["status"], "applied", "{output}");
        // Register the Glyph-backed Craftax source before recording its state facts.
        let reg_seq = append_explicit(
            &tx,
            RUN,
            "source.registered",
            cause,
            json!({"source": source, "plugin": "glyph", "dialect": "glyph-state"}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("monitor_test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
            rusqlite::params![RUN, source, json!({"source": source, "plugin": "glyph"}).to_string(), reg_seq],
        )?;
        // Record a running glyph-state fact (outer status "idle", inner hillclimb.lifecycle "running").
        let running_seq = append_explicit(
            &tx,
            RUN,
            "source.fact",
            reg_seq,
            json!({"source": source, "plugin": "glyph", "kind": "state",
                   "payload": {"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.45}}}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("monitor_test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,'state',?)
             ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
            rusqlite::params![RUN, source, running_seq],
        )?;
        tx.commit()?;
        assert!(pass(&mut db, 1_000)?.fired.is_empty(), "a running hillclimb source fired finished");

        // Now settle the Glyph-backed Craftax run (outer status still "idle", hillclimb.lifecycle "completed").
        let tx = db.transaction()?;
        let done_seq = append_explicit(
            &tx,
            RUN,
            "source.fact",
            running_seq,
            json!({"source": source, "plugin": "glyph", "kind": "state",
                   "payload": {"status": "idle", "hillclimb": {"lifecycle": "completed", "selected_dev": 0.72}}}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("monitor_test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,'state',?)
             ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
            rusqlite::params![RUN, source, done_seq],
        )?;
        tx.commit()?;
        let fired = pass(&mut db, 2_000)?;
        assert_eq!(fired.fired.len(), 1, "{fired:?}");
        assert_eq!((fired.fired[0].role.as_str(), fired.fired[0].key.as_str()), ("core", format!("monitor:{monitor_id}").as_str()));
        assert!(pass(&mut db, 3_000)?.fired.is_empty(), "after_fire monitor fired twice");
    }
    let mut db = initialize(Connection::open(&path)?)?;
    let crate::advice::jobs::Claim::Dispatch { id, work, .. } =
        crate::input_queue::claim(&mut db)?.context("woken core monitor input claim")?
    else {
        anyhow::bail!("woken core monitor input did not dispatch");
    };
    assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
    assert_eq!(work.role(), "core");
    let context = serde_json::to_value(&work)?["context"].as_str().context("turn context")?.to_owned();
    assert!(context.contains(monitor_id), "{context}");
    assert!(crate::input_queue::claim(&mut db)?.is_none(), "core monitor wake claimed twice");
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
