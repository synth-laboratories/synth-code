//! lane:advfail (SYN-6427): a Hillclimb source's lifecycle reaches the Advisor's launch monitors.
use super::*;
use anyhow::Context;
use crate::monitors::model::Monitor;
use crate::profile_agents::LaunchKind;
use crate::side_judge::{Launch, setup_plan};
use rusqlite::params;
use serde_json::json;

const RUN: &str = "advfail-run";

struct Db {
    dir: std::path::PathBuf,
    db: rusqlite::Connection,
}

impl Drop for Db {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

fn db(label: &str) -> Result<Db> {
    let dir = std::env::temp_dir().join(format!(
        "advfail-ticker-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    tx.commit()?;
    Ok(Db { dir, db })
}

fn head(tx: &rusqlite::Transaction<'_>) -> Result<i64> {
    Ok(tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [RUN], |row| row.get(0))?)
}

/// A registered Hillclimb pack source, as `source.register` leaves it.
fn register(tx: &rusqlite::Transaction<'_>, source: &str) -> Result<()> {
    let seq = crate::journal::append_test_fact(tx, RUN, "test.registered", head(tx)?, json!({"source": source}))?;
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
        params![RUN, source, json!({"source": source, "plugin": "hillclimb"}).to_string(), seq],
    )?;
    Ok(())
}

/// The SDK's `fact(..., kind="state")`: an envelope whose head is the source's `state` row.
fn state(tx: &rusqlite::Transaction<'_>, source: &str, payload: serde_json::Value) -> Result<()> {
    let seq = crate::journal::append_test_fact(
        tx,
        RUN,
        "source.fact",
        head(tx)?,
        json!({"source": source, "plugin": "hillclimb", "kind": "state", "payload": payload}),
    )?;
    tx.execute(
        "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,'state',?)
         ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
        params![RUN, source, seq],
    )?;
    Ok(())
}

/// The default Advisor entry's Hillclimb launch plan, created as the setup turn would.
fn launch_monitors(tx: &rusqlite::Transaction<'_>, target: &str) -> Result<()> {
    let advisor = crate::profile_agents::defaults()
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?
        .into_iter()
        .find(|entry| entry.name == "advisor")
        .context("no default advisor")?;
    let launch = Launch { kind: LaunchKind::Hillclimb, target: target.into() };
    for planned in setup_plan(&advisor, &launch) {
        // `Monitor` flattens its spec beside the id and owner.
        let mut flat = planned.spec;
        flat["id"] = json!(planned.id);
        flat["owner_role"] = json!("advisor");
        let monitor: Monitor = serde_json::from_value(flat)?;
        crate::monitors::store::create(tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    }
    Ok(())
}

fn fired(tx: &rusqlite::Transaction<'_>, at: u64) -> Result<Vec<String>> {
    let mut observer = JournalSources { tx, run: RUN, observed_at: at };
    let outcome = crate::monitors::tick::tick(tx, RUN, at, &mut observer)?;
    Ok(outcome.fired.into_iter().map(|fired| fired.monitor.id).collect())
}

#[test]
fn an_ungraded_hillclimb_run_that_fails_fires_the_advisors_failed_monitor() -> Result<()> {
    let mut db = db("failed")?;
    let tx = db.db.transaction()?;
    register(&tx, "hc-1")?;
    launch_monitors(&tx, "hc-1")?;
    assert!(fired(&tx, 1)?.is_empty(), "a source with no state fact fired");
    // `bind_job` writes the identity receipt first: a state fact with no status is Running.
    state(&tx, "hc-1", json!({"run": "r-1"}))?;
    assert!(fired(&tx, 2)?.is_empty(), "the identity receipt read as settled");
    state(&tx, "hc-1", json!({"run": "r-1", "status": "failed"}))?;
    assert_eq!(fired(&tx, 3)?, ["hc-1-failed"], "a failed, ungraded run did not fire `{{target}}-failed`");
    Ok(())
}

#[test]
fn an_ungraded_hillclimb_run_that_completes_fires_the_advisors_finished_monitor() -> Result<()> {
    let mut db = db("finished")?;
    let tx = db.db.transaction()?;
    register(&tx, "hc-2")?;
    launch_monitors(&tx, "hc-2")?;
    state(&tx, "hc-2", json!({"run": "r-2", "status": "completed"}))?;
    assert_eq!(fired(&tx, 1)?, ["hc-2-finished"], "a completed, ungraded run did not fire `{{target}}-finished`");
    Ok(())
}

#[test]
fn every_hillclimb_lifecycle_status_maps_to_its_monitor_status() -> Result<()> {
    let mut db = db("statuses")?;
    let tx = db.db.transaction()?;
    let observer = JournalSources { tx: &tx, run: RUN, observed_at: 0 };
    for (n, (status, expected)) in [
        ("completed", SourceStatus::Finished),
        ("cancelled", SourceStatus::Finished),
        ("failed", SourceStatus::Failed),
        ("in_doubt", SourceStatus::Failed),
        ("running", SourceStatus::Running),
    ]
    .into_iter()
    .enumerate()
    {
        let source = format!("hc-s{n}");
        register(&tx, &source)?;
        assert_eq!(observer.hillclimb(&source)?.status, SourceStatus::Unknown, "{status}: no fact is not Unknown");
        state(&tx, &source, json!({"status": status}))?;
        assert_eq!(observer.hillclimb(&source)?.status, expected, "{status}");
    }
    Ok(())
}

/// A Glyph-mounted Craftax source carries outer `payload.status: "idle"` while the actual
/// Hillclimb lifecycle sits at `payload.hillclimb.lifecycle`.
#[test]
fn glyph_state_completed_and_failed_lifecycles_fire_monitors_despite_outer_idle_status() -> Result<()> {
    let mut db = db("glyph-lifecycle")?;
    let tx = db.db.transaction()?;

    register(&tx, "craftax-done")?;
    launch_monitors(&tx, "craftax-done")?;
    state(&tx, "craftax-done", json!({"status": "idle", "hillclimb": {"lifecycle": "running"}}))?;
    assert!(fired(&tx, 1)?.is_empty(), "running glyph-state fired");
    state(&tx, "craftax-done", json!({"status": "idle", "hillclimb": {"lifecycle": "completed"}}))?;
    assert_eq!(fired(&tx, 2)?, ["craftax-done-finished"]);

    for (n, terminal) in ["in_doubt", "failed"].into_iter().enumerate() {
        let source = format!("craftax-fail-{n}");
        register(&tx, &source)?;
        launch_monitors(&tx, &source)?;
        state(&tx, &source, json!({"status": "idle", "hillclimb": {"lifecycle": terminal}}))?;
        assert_eq!(fired(&tx, 10 + n as u64)?, [format!("{source}-failed")], "{terminal}");
    }
    Ok(())
}

/// Glyph-backed Hillclimb metrics (`observed_dev` / `selected_dev` -> `train`,
/// `held_out.mean_delta` -> `heldout`, `rollouts_completed` -> `rollouts`) fire `new_best`,
/// `regressed`, and `threshold` monitors while a terminal lifecycle fact with unchanged scores
/// never re-fires `regressed` or `new_best`.
#[test]
fn glyph_state_metrics_fire_new_best_regressed_and_floor_without_terminal_refire() -> Result<()> {
    let mut db = db("glyph-metrics")?;
    let tx = db.db.transaction()?;
    let source = "craftax-gepa1";
    register(&tx, source)?;
    launch_monitors(&tx, source)?;

    // First score establishes baseline (no new_best/regressed; held_out null must NOT trigger floor < 0.1).
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.50, "held_out": null, "rollouts_completed": 4}}),
    )?;
    let obs = JournalSources { tx: &tx, run: RUN, observed_at: 1 }.hillclimb(source)?;
    assert_eq!(obs.fields.get("train").copied(), Some(0.50));
    assert!(!obs.fields.contains_key("heldout"));
    assert_eq!(obs.counts.get("rollouts").copied(), Some(4));
    assert!(fired(&tx, 1)?.is_empty(), "baseline observation fired");

    // Improving observed_dev fires `{target}-new-best`; first held_out establishes heldout best.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.72, "held_out": {"mean_delta": 0.45}, "rollouts_completed": 8}}),
    )?;
    assert_eq!(fired(&tx, 2)?, ["craftax-gepa1-new-best"]);

    // Held-out drops by 0.25 (>= 0.05) -> fires `{target}-heldout-regressed`.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.72, "held_out": {"mean_delta": 0.20}, "rollouts_completed": 10}}),
    )?;
    assert_eq!(fired(&tx, 3)?, ["craftax-gepa1-heldout-regressed"]);

    // Terminal fact with unchanged scores (selected_dev == previous observed_dev, same held_out)
    // fires ONLY `{target}-finished` and NEVER re-fires `regressed` or `new_best`.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "completed", "selected_dev": 0.72, "held_out": {"mean_delta": 0.20}, "rollouts_completed": 10}}),
    )?;
    assert_eq!(fired(&tx, 4)?, ["craftax-gepa1-finished"]);

    // Separate run where held_out.mean_delta drops below the 0.1 floor triggers `{target}-heldout-floor`.
    let floor_source = "craftax-floor";
    register(&tx, floor_source)?;
    launch_monitors(&tx, floor_source)?;
    state(
        &tx,
        floor_source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.30, "held_out": {"mean_delta": 0.05}, "rollouts_completed": 3}}),
    )?;
    assert_eq!(fired(&tx, 5)?, ["craftax-floor-heldout-floor"]);
    Ok(())
}
