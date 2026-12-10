//! SYN-6629: a DSPy compile reaches Temper monitors through the Glyph bridge. The fixtures
//! are producer files the real `synth_code.dspy_callback.CompilationTrace` wrote during two
//! provider-free DSPy compiles (`tests/dspy_glyph_fixture.py` regenerates them):
//! `complete` (validation 50% -> 100%, finalized) and `failed` (the second evaluation's metric
//! raises and the compile crashes, so the run reports lifecycle `failed`, then finalizes: the
//! failed lifecycle outranks the finalize, which only closes the open measurement windows).
use super::{OWNER, RUN, WINDOW_MS, append, configured, pass, scratch};
use crate::glyph_bridge::{self, Registration};
use crate::monitors::model::{
    Badge, Better, Comparison, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source,
};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::Value;
use std::path::Path;

/// The stream `synth-code source-feed dspy dspy --endpoint <glyph dir>` registers.
const STREAM: &str = "dspy";
const COMPLETE: &str = include_str!("../glyph_bridge/fixtures/dspy-compile-complete.ndjson");
const FAILED: &str = include_str!("../glyph_bridge/fixtures/dspy-compile-failed.ndjson");
const BEST: &str = "best_validation_pct";
const EVALUATIONS_FAILED: &str = "evaluations_failed";

fn follow(db: &mut Connection, endpoint: &Path) -> Result<()> {
    let tx = db.transaction()?;
    let registration =
        Registration { stream: STREAM.into(), endpoint: endpoint.to_path_buf(), window_ms: Some(WINDOW_MS), stall_ms: None };
    glyph_bridge::register(&tx, RUN, &registration)?;
    tx.commit()?;
    Ok(())
}

fn monitor(db: &mut Connection, id: &str, condition: Condition) -> Result<()> {
    let spec = MonitorSpec {
        source: Source::Glyph { stream: STREAM.into() },
        condition,
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms: 0,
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

fn fired(db: &mut Connection, at: i64) -> Result<Vec<String>> {
    Ok(pass(db, at)?.fired.into_iter().map(|fire| fire.key).collect())
}

fn rejected(db: &mut Connection, at: i64) -> Result<u64> {
    let tx = db.transaction()?;
    let observed = glyph_bridge::observe(&tx, RUN, STREAM, u64::try_from(at)?)?
        .map_err(|refused| anyhow::anyhow!("{refused:?}"))?;
    Ok(observed.counts.get("rejected").copied().unwrap_or(u64::MAX))
}

fn measured(row: &Value, name: &str) -> Option<f64> {
    (row["kind"] == "measurement" && row["body"]["name"] == name)
        .then(|| row["body"]["value"]["value"].as_f64())
        .flatten()
}

/// The fixture through its first `name` measurement equal to `value`, and the rest.
fn split_after(fixture: &str, name: &str, value: f64) -> Result<(String, String)> {
    let mut head = String::new();
    let mut lines = fixture.lines();
    for line in lines.by_ref() {
        head.push_str(line);
        head.push('\n');
        if measured(&serde_json::from_str(line)?, name) == Some(value) {
            let tail: String = lines.map(|line| format!("{line}\n")).collect();
            return Ok((head, tail));
        }
    }
    anyhow::bail!("fixture has no {name} measurement of {value}")
}

fn fires(keys: &[String], id: &str) -> bool {
    keys.iter().any(|key| *key == format!("monitor:{id}"))
}

#[test]
fn a_completed_dspy_compile_fires_new_best_then_finished() -> Result<()> {
    let dir = scratch("dspy-complete")?;
    let producer = dir.join("producer.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    follow(&mut db, &producer)?;
    monitor(&mut db, "dspy-best", Condition::NewBest { field: BEST.into(), better: Better::Higher })?;
    monitor(&mut db, "dspy-finished", Condition::Finished {})?;
    monitor(&mut db, "dspy-failed", Condition::Failed {})?;
    let (zero_shot, rest) = split_after(COMPLETE, BEST, 50.0)?;
    let (_, after) = split_after(COMPLETE, BEST, 100.0)?;
    assert!(!after.is_empty() && rest.contains("\"finalize\""), "the fixture does not rise then finalize");

    append(&producer, &zero_shot)?;
    let opened = fired(&mut db, 1_000)?;
    assert!(opened.is_empty(), "fired before any window closed: {opened:?}");
    // The first closed window gives `new_best` its baseline (50%); a baseline is not a new best.
    let baseline = fired(&mut db, 1_000 + i64::try_from(WINDOW_MS)?)?;
    assert!(!fires(&baseline, "dspy-best"), "new_best fired on its baseline: {baseline:?}");
    assert!(!fires(&baseline, "dspy-finished"), "finished fired mid-compile: {baseline:?}");

    // Labeled demos lift validation to 100% and the compile finalizes: the run's end closes
    // every window at once, so both monitors fire on this pass.
    append(&producer, &rest)?;
    let ended = fired(&mut db, 2_000 + i64::try_from(WINDOW_MS)?)?;
    assert!(fires(&ended, "dspy-best"), "new_best did not fire on 50% -> 100%: {ended:?}");
    assert!(fires(&ended, "dspy-finished"), "finished did not fire on finalize: {ended:?}");
    assert!(!fires(&ended, "dspy-failed"), "a completed compile read failed: {ended:?}");
    assert_eq!(rejected(&mut db, 3_000)?, 0, "the bridge rejected CompilationTrace rows");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn a_crashed_dspy_compile_fires_failed_and_the_failed_evaluation_threshold_at_once() -> Result<()> {
    let dir = scratch("dspy-failed")?;
    let producer = dir.join("producer.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    follow(&mut db, &producer)?;
    monitor(&mut db, "dspy-failed", Condition::Failed {})?;
    monitor(&mut db, "dspy-finished", Condition::Finished {})?;
    let threshold = Condition::Threshold { field: EVALUATIONS_FAILED.into(), op: Comparison::Gt, value: 0.0 };
    monitor(&mut db, "dspy-evaluation-failed", threshold)?;
    let planted = FAILED.lines().map(serde_json::from_str::<Value>).collect::<Result<Vec<_>, _>>()?;
    assert!(planted.iter().any(|row| measured(row, EVALUATIONS_FAILED) == Some(1.0)), "no planted failed evaluation");
    let progress: Vec<&Value> = planted.iter().filter(|row| row["kind"] == "dspy:progress").collect();
    assert_eq!(progress.last().context("no progress rows")?["body"]["lifecycle"], "failed", "the crash fixture does not end failed");
    assert_eq!(planted.last().context("empty fixture")?["kind"], "finalize", "failed is not followed by finalize");

    append(&producer, FAILED)?;
    let crashed = fired(&mut db, 1_000)?;
    assert!(fires(&crashed, "dspy-failed"), "failed did not fire on the failed lifecycle: {crashed:?}");
    // The finalize after `failed` closes the open windows at once: the crash's last measurements
    // publish on the crash pass instead of when their interval lapses.
    assert!(fires(&crashed, "dspy-evaluation-failed"), "evaluations_failed > 0 waited for its window: {crashed:?}");
    let closed = fired(&mut db, 1_000 + i64::try_from(WINDOW_MS)?)?;
    for keys in [&crashed, &closed] {
        assert!(!fires(keys, "dspy-finished"), "a crashed compile read finished: {keys:?}");
    }
    assert_eq!(rejected(&mut db, 2_000 + i64::try_from(WINDOW_MS)?)?, 0, "the bridge rejected CompilationTrace rows");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
