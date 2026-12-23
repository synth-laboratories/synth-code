//! SYN-6630: an upstream gepa-ai run reaches Temper monitors through the Glyph bridge. The
//! fixtures are producer files the real `synth_code.gepa_ai_trace.OptimizationTrace` wrote
//! replaying the pinned gepa-ai/gepa@3f160c29 Banking77 receipts
//! (`tests/gepa_ai_glyph_fixture.py` regenerates them): `complete` (validation 0.14 -> 0.86,
//! held-out +0.71, finalized), `failed` (a planted optimizer error after the seed's
//! validation: lifecycle `failed`, then finalize) and `regression` (a planted held-out pass
//! where the selected candidate scores below the seed).
use super::{OWNER, RUN, WINDOW_MS, append, configured, pass, scratch};
use crate::glyph_bridge::{self, Registration};
use crate::monitors::model::{
    Badge, Better, Comparison, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source,
};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::Value;
use std::path::Path;

/// The stream `synth-code source-feed gepa-ai gepa-ai --endpoint <glyph dir>` registers.
const STREAM: &str = "gepa-ai";
const COMPLETE: &str = include_str!("../glyph_bridge/fixtures/gepa-ai-complete.ndjson");
const FAILED: &str = include_str!("../glyph_bridge/fixtures/gepa-ai-failed.ndjson");
const REGRESSION: &str = include_str!("../glyph_bridge/fixtures/gepa-ai-regression.ndjson");
const BEST: &str = "valset_best";
const HELDOUT: &str = "heldout_mean_delta";
const SEED_SCORE: f64 = 1.0 / 7.0;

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

/// The fixture through its first `name` measurement within 1e-9 of `value`, and the rest.
fn split_after(fixture: &str, name: &str, value: f64) -> Result<(String, String)> {
    let mut head = String::new();
    let mut lines = fixture.lines();
    for line in lines.by_ref() {
        head.push_str(line);
        head.push('\n');
        if measured(&serde_json::from_str(line)?, name).is_some_and(|got| (got - value).abs() < 1e-9) {
            let tail: String = lines.map(|line| format!("{line}\n")).collect();
            return Ok((head, tail));
        }
    }
    anyhow::bail!("fixture has no {name} measurement of {value}")
}

fn fires(keys: &[String], id: &str) -> bool {
    keys.iter().any(|key| *key == format!("monitor:{id}"))
}

fn rows(fixture: &str) -> Result<Vec<Value>> {
    Ok(fixture.lines().map(serde_json::from_str::<Value>).collect::<Result<Vec<_>, _>>()?)
}

#[test]
fn a_completed_gepa_ai_run_fires_new_best_then_finished() -> Result<()> {
    let dir = scratch("gepa-ai-complete")?;
    let producer = dir.join("producer.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    follow(&mut db, &producer)?;
    monitor(&mut db, "gepa-best", Condition::NewBest { field: BEST.into(), better: Better::Higher })?;
    monitor(&mut db, "gepa-finished", Condition::Finished {})?;
    monitor(&mut db, "gepa-failed", Condition::Failed {})?;
    let regressed = Condition::Threshold { field: HELDOUT.into(), op: Comparison::Lt, value: 0.0 };
    monitor(&mut db, "gepa-heldout-regressed", regressed)?;
    let (seed, rest) = split_after(COMPLETE, BEST, SEED_SCORE)?;
    assert!(rest.contains("\"finalize\""), "the fixture does not finalize");

    append(&producer, &seed)?;
    let opened = fired(&mut db, 1_000)?;
    assert!(opened.is_empty(), "fired before any window closed: {opened:?}");
    // The first closed window gives `new_best` its baseline (the seed's 1/7); not a new best.
    let baseline = fired(&mut db, 1_000 + i64::try_from(WINDOW_MS)?)?;
    assert!(!fires(&baseline, "gepa-best"), "new_best fired on its baseline: {baseline:?}");
    assert!(!fires(&baseline, "gepa-finished"), "finished fired mid-run: {baseline:?}");

    // Reflection lifts validation to 6/7, the held-out pass lands and the run finalizes: every
    // window closes at once, so new_best and finished fire on this pass.
    append(&producer, &rest)?;
    let ended = fired(&mut db, 2_000 + i64::try_from(WINDOW_MS)?)?;
    assert!(fires(&ended, "gepa-best"), "new_best did not fire on 1/7 -> 6/7: {ended:?}");
    assert!(fires(&ended, "gepa-finished"), "finished did not fire on finalize: {ended:?}");
    assert!(!fires(&ended, "gepa-failed"), "a completed run read failed: {ended:?}");
    assert!(!fires(&ended, "gepa-heldout-regressed"), "a held-out gain read as a regression: {ended:?}");
    assert_eq!(rejected(&mut db, 3_000)?, 0, "the bridge rejected OptimizationTrace rows");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn a_crashed_gepa_ai_run_fires_failed_and_never_finished() -> Result<()> {
    let dir = scratch("gepa-ai-failed")?;
    let producer = dir.join("producer.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    follow(&mut db, &producer)?;
    monitor(&mut db, "gepa-failed", Condition::Failed {})?;
    monitor(&mut db, "gepa-finished", Condition::Finished {})?;
    let seeded = Condition::Threshold { field: BEST.into(), op: Comparison::Gt, value: 0.0 };
    monitor(&mut db, "gepa-seeded", seeded)?;
    let planted = rows(FAILED)?;
    let progress: Vec<&Value> = planted.iter().filter(|row| row["kind"] == "gepa-ai:progress").collect();
    let last = progress.last().context("no progress rows")?;
    assert_eq!(last["body"]["lifecycle"], "failed", "the crash fixture does not end failed");
    assert_eq!(last["body"]["reason"], "PlantedFailure");
    assert_eq!(planted.last().context("empty fixture")?["kind"], "finalize", "failed is not followed by finalize");

    append(&producer, FAILED)?;
    let crashed = fired(&mut db, 1_000)?;
    assert!(fires(&crashed, "gepa-failed"), "failed did not fire on the failed lifecycle: {crashed:?}");
    // The finalize after `failed` closes the windows at once: the last measurements publish on
    // the crash pass, and the run still reads failed, never finished.
    assert!(fires(&crashed, "gepa-seeded"), "the crash's measurements waited for their window: {crashed:?}");
    let later = fired(&mut db, 1_000 + i64::try_from(WINDOW_MS)?)?;
    for keys in [&crashed, &later] {
        assert!(!fires(keys, "gepa-finished"), "a crashed run read finished: {keys:?}");
    }
    assert_eq!(rejected(&mut db, 2_000 + i64::try_from(WINDOW_MS)?)?, 0, "the bridge rejected OptimizationTrace rows");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn a_held_out_regression_fires_the_negative_delta_threshold() -> Result<()> {
    let dir = scratch("gepa-ai-regression")?;
    let producer = dir.join("producer.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    follow(&mut db, &producer)?;
    let regressed = Condition::Threshold { field: HELDOUT.into(), op: Comparison::Lt, value: 0.0 };
    monitor(&mut db, "gepa-heldout-regressed", regressed)?;
    monitor(&mut db, "gepa-finished", Condition::Finished {})?;
    let planted = rows(REGRESSION)?;
    assert!(
        planted.iter().any(|row| measured(row, HELDOUT).is_some_and(|delta| delta < 0.0)),
        "no planted held-out regression"
    );
    let (_, after) = split_after(REGRESSION, HELDOUT, -1.0)?;
    assert!(after.contains("\"finalize\""), "the regression fixture does not finalize after held-out");

    append(&producer, REGRESSION)?;
    let ended = fired(&mut db, 1_000)?;
    assert!(fires(&ended, "gepa-heldout-regressed"), "heldout_mean_delta < 0 did not fire: {ended:?}");
    assert!(fires(&ended, "gepa-finished"), "finished did not fire on finalize: {ended:?}");
    assert_eq!(rejected(&mut db, 2_000)?, 0, "the bridge rejected OptimizationTrace rows");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
