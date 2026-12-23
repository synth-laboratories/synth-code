//! lane:advfail (SYN-6427): a Hillclimb source's lifecycle reaches the Advisor's launch monitors.
use super::*;
use anyhow::Context;
use crate::monitors::model::Monitor;
use crate::profile_agents::LaunchKind;
use crate::side_judge::{Launch, setup_plan};
use engine_core::lifecycle::Input;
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

    // Shipped Hillclimb templates require exact dispositions (`completed` and `failed`).
    register(&tx, "craftax-cancelled")?;
    launch_monitors(&tx, "craftax-cancelled")?;
    state(&tx, "craftax-cancelled", json!({"status": "idle", "hillclimb": {"lifecycle": "cancelled"}}))?;
    assert!(fired(&tx, 5)?.is_empty(), "cancelled fired exact completed template");

    register(&tx, "craftax-indoubt")?;
    launch_monitors(&tx, "craftax-indoubt")?;
    state(&tx, "craftax-indoubt", json!({"status": "idle", "hillclimb": {"lifecycle": "in_doubt"}}))?;
    assert!(fired(&tx, 6)?.is_empty(), "in_doubt fired exact confirmed-failure template");

    register(&tx, "craftax-failed")?;
    launch_monitors(&tx, "craftax-failed")?;
    state(&tx, "craftax-failed", json!({"status": "idle", "hillclimb": {"lifecycle": "failed"}}))?;
    assert_eq!(fired(&tx, 7)?, ["craftax-failed-failed"]);
    Ok(())
}

/// Glyph-backed Hillclimb metrics (`observed_dev` / `selected_dev` -> `train`,
/// `held_out.score` -> `heldout` / `held_out_score`, `held_out.mean_delta` -> `held_out_mean_delta`,
/// `rollouts_completed` -> `rollouts`) fire `new_best`, `regressed`, and `threshold` monitors while
/// a terminal lifecycle fact with unchanged scores never re-fires `regressed` or `new_best`.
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
    assert!(!obs.fields.contains_key("held_out_score"));
    assert_eq!(obs.counts.get("rollouts").copied(), Some(4));
    assert!(fired(&tx, 1)?.is_empty(), "baseline observation fired");

    // Improving observed_dev fires `{target}-new-best`; first held_out.score establishes heldout best.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.72, "held_out": {"score": 0.45, "mean_delta": 0.08}, "rollouts_completed": 8}}),
    )?;
    assert_eq!(fired(&tx, 2)?, ["craftax-gepa1-new-best"]);

    // Held-out score drops by 0.25 (>= 0.05) -> fires `{target}-heldout-regressed`.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.72, "held_out": {"score": 0.20, "mean_delta": 0.04}, "rollouts_completed": 10}}),
    )?;
    assert_eq!(fired(&tx, 3)?, ["craftax-gepa1-heldout-regressed"]);

    // Terminal fact with unchanged scores (selected_dev == previous observed_dev, same held_out)
    // fires ONLY `{target}-finished` and NEVER re-fires `regressed` or `new_best`.
    state(
        &tx,
        source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "completed", "selected_dev": 0.72, "held_out": {"score": 0.20, "mean_delta": 0.04, "pairs": 24, "ci_low": 0.0, "ci_high": 0.08}, "rollouts_completed": 10}}),
    )?;
    let terminal = JournalSources { tx: &tx, run: RUN, observed_at: 4 }.hillclimb(source)?;
    assert_eq!(terminal.counts.get("held_out_pairs"), Some(&24));
    assert_eq!(terminal.fields.get("held_out_score"), Some(&0.20));
    assert_eq!(terminal.fields.get("held_out_mean_delta"), Some(&0.04));
    assert_eq!(terminal.fields.get("held_out_ci_low"), Some(&0.0));
    assert_eq!(terminal.fields.get("held_out_ci_high"), Some(&0.08));
    assert_eq!(fired(&tx, 4)?, ["craftax-gepa1-finished"]);

    // Separate run where held_out.score drops below the 0.1 floor triggers `{target}-heldout-floor`.
    let floor_source = "craftax-floor";
    register(&tx, floor_source)?;
    launch_monitors(&tx, floor_source)?;
    state(
        &tx,
        floor_source,
        json!({"status": "idle", "hillclimb": {"lifecycle": "running", "observed_dev": 0.30, "held_out": {"score": 0.05, "mean_delta": 0.02}, "rollouts_completed": 3}}),
    )?;
    assert_eq!(fired(&tx, 5)?, ["craftax-floor-heldout-floor"]);
    Ok(())
}

fn latest_event(tx: &rusqlite::Transaction<'_>, kind: &str) -> Result<serde_json::Value> {
    let raw: String = tx.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq DESC LIMIT 1",
        params![RUN, kind],
        |row| row.get(0),
    )?;
    Ok(serde_json::from_str(&raw)?)
}

#[test]
fn paired_craftax_monitor_preserves_pairs_ci_and_separates_gain_from_score_floor() -> Result<()> {
    let mut db = db("paired-floor")?;
    let tx = db.db.transaction()?;

    // Healthy score (0.65) with small positive paired gain (+0.05 < 0.1) must NOT trip the floor.
    register(&tx, "craftax-healthy")?;
    launch_monitors(&tx, "craftax-healthy")?;
    state(
        &tx,
        "craftax-healthy",
        json!({"status": "idle", "hillclimb": {
            "lifecycle": "running",
            "observed_dev": 0.62,
            "held_out": {"score": 0.65, "mean_delta": 0.05, "pairs": 24, "ci_low": 0.01, "ci_high": 0.09},
            "rollouts_completed": 24
        }}),
    )?;
    assert!(journal_pass(&tx, 10)?.fired.is_empty(), "healthy score with +0.05 paired gain tripped floor");

    // Terminal completion emits both monitor.fired and wake.fired carrying 24 pairs and the CI.
    state(
        &tx,
        "craftax-healthy",
        json!({"status": "idle", "hillclimb": {
            "lifecycle": "completed",
            "selected_dev": 0.62,
            "held_out": {"score": 0.65, "mean_delta": 0.05, "pairs": 24, "ci_low": 0.01, "ci_high": 0.09},
            "rollouts_completed": 24
        }}),
    )?;
    let pass = journal_pass(&tx, 20)?;
    let keys: Vec<&str> = pass.fired.iter().map(|wake| wake.key.as_str()).collect();
    assert_eq!(keys, ["monitor:craftax-healthy-finished"]);
    let monitor_fact = latest_event(&tx, crate::monitors::facts::MONITOR_FIRED)?;
    let wake_fact = latest_event(&tx, crate::wakes::WAKE_FIRED)?;
    for snapshot in [&monitor_fact["evidence"], &wake_fact["trigger"]["monitor"]["snapshot"]] {
        assert_eq!(snapshot["counts"]["held_out_pairs"], json!(24));
        assert_eq!(snapshot["fields"]["held_out_ci_low"], json!(0.01));
        assert_eq!(snapshot["fields"]["held_out_ci_high"], json!(0.09));
        assert_eq!(snapshot["fields"]["held_out_mean_delta"], json!(0.05));
        assert_eq!(snapshot["fields"]["held_out_score"], json!(0.65));
    }

    // Weak absolute held-out score (0.05) trips the floor even when paired gain is +0.12 (>= 0.1).
    register(&tx, "craftax-weak")?;
    launch_monitors(&tx, "craftax-weak")?;
    state(
        &tx,
        "craftax-weak",
        json!({"status": "idle", "hillclimb": {
            "lifecycle": "running",
            "observed_dev": 0.20,
            "held_out": {"score": 0.05, "mean_delta": 0.12, "pairs": 24, "ci_low": 0.04, "ci_high": 0.20},
            "rollouts_completed": 24
        }}),
    )?;
    assert_eq!(fired(&tx, 30)?, ["craftax-weak-heldout-floor"]);

    // Unmeasured absolute held-out score (paired gain only, or score null) fails closed without coercing to 0.0.
    register(&tx, "craftax-delta-only")?;
    launch_monitors(&tx, "craftax-delta-only")?;
    state(
        &tx,
        "craftax-delta-only",
        json!({"status": "idle", "hillclimb": {
            "lifecycle": "running",
            "observed_dev": 0.62,
            "held_out": {"mean_delta": 0.05, "pairs": 24, "ci_low": 0.01, "ci_high": 0.09},
            "rollouts_completed": 24
        }}),
    )?;
    let delta_only = JournalSources { tx: &tx, run: RUN, observed_at: 40 }.hillclimb("craftax-delta-only")?;
    assert!(!delta_only.fields.contains_key("heldout"));
    assert!(!delta_only.fields.contains_key("held_out_score"));
    assert_eq!(delta_only.fields.get("held_out_mean_delta"), Some(&0.05));
    assert_eq!(delta_only.counts.get("held_out_pairs"), Some(&24));
    assert!(fired(&tx, 40)?.is_empty(), "absent held_out.score coerced to 0.0 or read mean_delta");
    Ok(())
}

#[test]
fn failed_hillclimb_monitor_carries_sanitized_reason_or_unavailable() -> Result<()> {
    let mut db = db("failed-reason")?;
    let tx = db.db.transaction()?;

    register(&tx, "craftax-disk")?;
    let broad_failed: Monitor = serde_json::from_value(json!({
        "id": "craftax-disk-broad-failed",
        "owner_role": "advisor",
        "source": {"type": "hillclimb", "run": "craftax-disk"},
        "condition": {"type": "failed"},
        "every": {"type": "on_commit"},
        "debounce_ms": 0,
        "cooldown_ms": 0,
        "on_fire": {"badge": {"type": "none"}},
        "expires": {"type": "after_fire"},
        "retention": "run_scoped"
    }))?;
    crate::monitors::store::create(&tx, RUN, &broad_failed)?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
    state(
        &tx,
        "craftax-disk",
        json!({"status": "idle", "hillclimb": {
            "lifecycle": "in_doubt",
            "rollouts_completed": 14,
            "reason": "disk admission refused\n\t5 times\x07 over 94s"
        }}),
    )?;
    let pass = journal_pass(&tx, 10)?;
    let keys: Vec<&str> = pass.fired.iter().map(|wake| wake.key.as_str()).collect();
    assert_eq!(keys, ["monitor:craftax-disk-broad-failed"]);
    let monitor_fact = latest_event(&tx, crate::monitors::facts::MONITOR_FIRED)?;
    let wake_fact = latest_event(&tx, crate::wakes::WAKE_FIRED)?;
    assert_eq!(monitor_fact["producer_disposition"], json!("in_doubt"));
    assert_eq!(monitor_fact["disposition_label"], json!("in_doubt"));
    for snapshot in [&monitor_fact["evidence"], &wake_fact["trigger"]["monitor"]["snapshot"]] {
        assert_eq!(snapshot["status"], json!("failed"));
        assert_eq!(snapshot["producer_disposition"], json!("in_doubt"));
        assert_eq!(snapshot["disposition_label"], json!("in_doubt"));
        assert_eq!(snapshot["counts"]["rollouts"], json!(14));
        assert_eq!(snapshot["reason"], json!("disk admission refused 5 times over 94s"));
    }

    // Absent failure reason marks itself explicitly rather than vanishing silently.
    register(&tx, "craftax-noreason")?;
    launch_monitors(&tx, "craftax-noreason")?;
    state(
        &tx,
        "craftax-noreason",
        json!({"status": "idle", "hillclimb": {"lifecycle": "failed", "rollouts_completed": 2}}),
    )?;
    let obs = JournalSources { tx: &tx, run: RUN, observed_at: 20 }.hillclimb("craftax-noreason")?;
    assert_eq!(obs.reason.as_deref(), Some(MONITOR_REASON_UNAVAILABLE));

    // Overlong multi-byte reason stays UTF-8-aligned within MONITOR_REASON_BYTES_MAX.
    let overlong = format!("x{}", "é".repeat(MONITOR_REASON_BYTES_MAX));
    let bounded = format_failure_reason(Some(&overlong));
    assert!(bounded.len() <= MONITOR_REASON_BYTES_MAX);
    assert!(bounded.ends_with("..."));

    // Non-failed snapshots omit `reason` so existing serialized wire shapes remain unchanged.
    register(&tx, "craftax-ok")?;
    state(&tx, "craftax-ok", json!({"status": "idle", "hillclimb": {"lifecycle": "completed"}}))?;
    let ok_json = serde_json::to_value(JournalSources { tx: &tx, run: RUN, observed_at: 30 }.hillclimb("craftax-ok")?)?;
    assert!(ok_json.get("reason").is_none(), "completed snapshot carried reason: {ok_json}");
    Ok(())
}

fn state_seq(tx: &rusqlite::Transaction<'_>, source: &str, payload: serde_json::Value) -> Result<i64> {
    state(tx, source, payload)?;
    head(tx)
}

fn create_hillclimb_monitor(
    tx: &rusqlite::Transaction<'_>,
    id: &str,
    owner: &str,
    source: &str,
    condition: serde_json::Value,
    expires: &str,
) -> Result<()> {
    let monitor: Monitor = serde_json::from_value(json!({
        "id": id,
        "owner_role": owner,
        "source": {"type": "hillclimb", "run": source},
        "condition": condition,
        "every": {"type": "on_commit"},
        "debounce_ms": 0,
        "cooldown_ms": 0,
        "on_fire": {"badge": {"type": "none"}},
        "expires": {"type": expires},
        "retention": "run_scoped"
    }))?;
    crate::monitors::store::create(tx, RUN, &monitor)?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
    Ok(())
}

fn queued_inputs(tx: &rusqlite::Transaction<'_>, target: &str) -> Result<Vec<(String, serde_json::Value)>> {
    let mut stmt = tx.prepare(
        "SELECT id, json_extract(entry,'$.submission.parts[0].text')
         FROM input_queue WHERE run=?1 AND target=?2 AND status=?3 ORDER BY rowid",
    )?;
    let rows = stmt
        .query_map(params![RUN, target, Input::Queued.phase()], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.into_iter()
        .map(|(id, text)| Ok((id, serde_json::from_str(&text)?)))
        .collect()
}

fn mark_input_admitted(tx: &rusqlite::Transaction<'_>, id: &str) -> Result<()> {
    let raw: String = tx.query_row(
        "SELECT entry FROM input_queue WHERE run=?1 AND id=?2",
        params![RUN, id],
        |row| row.get(0),
    )?;
    let entry: engine_core::input_queue::Entry = serde_json::from_str(&raw)?;
    let turn = engine_core::lifecycle::EntityId(id.to_owned());
    let next = entry.evidence(engine_core::input_queue::Delivery::Admit { turn: &turn })?;
    tx.execute(
        "UPDATE input_queue SET entry=?3 WHERE run=?1 AND id=?2",
        params![RUN, id, serde_json::to_string(&next)?],
    )?;
    crate::monitors::store::mark_occurrence_admitted(tx, RUN, id)?;
    Ok(())
}

#[test]
fn dispositions_provenance_cross_producer_isolation_unknown_and_legacy_decode() -> Result<()> {
    let mut db = db("dispositions-712")?;
    let tx = db.db.transaction()?;
    register(&tx, "prod-a")?;
    register(&tx, "prod-b")?;

    create_hillclimb_monitor(&tx, "a-broad-fin", "core", "prod-a", json!({"type": "finished"}), "run_end")?;
    create_hillclimb_monitor(&tx, "a-exact-comp", "core", "prod-a", json!({"type": "outcome", "disposition": "completed"}), "run_end")?;
    create_hillclimb_monitor(&tx, "b-broad-fail", "core", "prod-b", json!({"type": "failed"}), "run_end")?;
    create_hillclimb_monitor(&tx, "b-exact-fail", "core", "prod-b", json!({"type": "outcome", "disposition": "failed"}), "run_end")?;

    let cancel_seq = state_seq(
        &tx,
        "prod-a",
        json!({"status": "idle", "hillclimb": {"lifecycle": "cancelled", "reason": "operator stop"}}),
    )?;
    // Interleaved unrelated event must NOT become producer A's monitor.fired cause.
    let _tool_noise = crate::journal::append_test_fact(&tx, RUN, "test.tool.noise", cancel_seq, json!({"tool": "noop"}))?;
    let doubt_seq = state_seq(
        &tx,
        "prod-b",
        json!({"status": "idle", "hillclimb": {"lifecycle": "in_doubt", "failure_receipt": {"detail": "Admission outcome unknown."}}}),
    )?;
    let _later_noise = crate::journal::append_test_fact(&tx, RUN, "test.tool.noise", doubt_seq, json!({"tool": "other"}))?;

    let pass = journal_pass(&tx, 100)?;
    let mut keys: Vec<&str> = pass.fired.iter().map(|w| w.key.as_str()).collect();
    keys.sort();
    assert_eq!(keys, ["monitor:a-broad-fin", "monitor:b-broad-fail"]);

    let rows: Vec<(i64, i64, String)> = tx
        .prepare("SELECT seq, cause, payload FROM events WHERE run=?1 AND kind='monitor.fired' ORDER BY seq")?
        .query_map([RUN], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(rows.len(), 2);
    let p0: serde_json::Value = serde_json::from_str(&rows[0].2)?;
    let p1: serde_json::Value = serde_json::from_str(&rows[1].2)?;
    assert_eq!((rows[0].1, p0["monitor_id"].as_str(), p0["producer_disposition"].as_str(), p0["disposition_label"].as_str()), (cancel_seq, Some("a-broad-fin"), Some("cancelled"), Some("cancelled")));
    assert_eq!(p0["source_evidence"], json!({"source_id": "prod-a", "fact_seq": cancel_seq, "lifecycle_seq": cancel_seq}));
    assert_eq!(p0["evidence"]["reason"], json!("operator stop"));
    assert_eq!((rows[1].1, p1["monitor_id"].as_str(), p1["producer_disposition"].as_str(), p1["disposition_label"].as_str()), (doubt_seq, Some("b-broad-fail"), Some("in_doubt"), Some("in_doubt")));
    assert_eq!(p1["source_evidence"], json!({"source_id": "prod-b", "fact_seq": doubt_seq, "lifecycle_seq": doubt_seq}));

    // Each wake explicitly points back to its own `monitor.fired` sequence.
    let wakes: Vec<(i64, String)> = tx
        .prepare("SELECT cause, payload FROM events WHERE run=?1 AND kind='wake.fired' ORDER BY seq")?
        .query_map([RUN], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    for ((fire_seq, _, _), (wake_cause, wake_raw)) in rows.iter().zip(&wakes) {
        let wake_json: serde_json::Value = serde_json::from_str(wake_raw)?;
        assert_eq!(wake_cause, fire_seq);
        assert_eq!(wake_json["trigger"]["monitor"]["monitor_fact_seq"], json!(fire_seq));
    }

    // Unknown lifecycle value produces SourceStatus::Unknown and explicit ProducerDisposition::Unknown.
    register(&tx, "prod-unknown")?;
    state_seq(&tx, "prod-unknown", json!({"status": "idle", "hillclimb": {"lifecycle": "quantum_drift"}}))?;
    let unk = JournalSources { tx: &tx, run: RUN, observed_at: 110 }.hillclimb("prod-unknown")?;
    assert_eq!(unk.status, SourceStatus::Unknown);
    assert_eq!(unk.producer_disposition, Some(ProducerDisposition::Unknown("quantum_drift".into())));
    assert_eq!(unk.disposition_label.as_deref(), Some("unknown:quantum_drift"));

    // Zero is measured only when reported as a JSON number; inverted CI and CI without pairs are rejected.
    register(&tx, "prod-zero-ci")?;
    state_seq(&tx, "prod-zero-ci", json!({"status": "idle", "hillclimb": {
        "lifecycle": "completed",
        "selected_dev": 0.0,
        "held_out": {"score": "0.0", "mean_delta": 0.0, "pairs": 0, "ci_low": 0.01, "ci_high": 0.05}
    }}))?;
    let zc = JournalSources { tx: &tx, run: RUN, observed_at: 120 }.hillclimb("prod-zero-ci")?;
    assert_eq!(zc.fields.get("train"), Some(&0.0));
    assert_eq!(zc.measurement_state.get("train"), Some(&MeasurementState::Measured));
    assert!(!zc.fields.contains_key("held_out_score"));
    assert_eq!(zc.measurement_state.get("held_out_score"), Some(&MeasurementState::Invalid));
    assert_eq!(zc.counts.get("held_out_pairs"), Some(&0));
    assert_eq!(zc.measurement_state.get("held_out_pairs"), Some(&MeasurementState::Measured));
    assert!(!zc.fields.contains_key("held_out_ci_low"));
    assert_eq!(zc.measurement_state.get("held_out_ci"), Some(&MeasurementState::Invalid));

    // Legacy separate grade + state facts retain both sequences and use lifecycle_seq for failure cause.
    let legacy_src = "native-legacy-hc";
    register(&tx, legacy_src)?;
    let grade_seq = crate::journal::append_test_fact(
        &tx,
        RUN,
        "source.fact",
        head(&tx)?,
        json!({"source": legacy_src, "plugin": "hillclimb", "kind": "hillclimb.grade.recorded", "payload": {"cohort": "heldout", "candidate_value": 0.42}}),
    )?;
    let _mid_noise = crate::journal::append_test_fact(&tx, RUN, "test.tool.noise", grade_seq, json!({}))?;
    let state_fail_seq = state_seq(&tx, legacy_src, json!({"status": "failed", "reason": "oom"}))?;
    create_hillclimb_monitor(&tx, "legacy-fail", "core", legacy_src, json!({"type": "failed"}), "after_fire")?;
    journal_pass(&tx, 130)?;
    let (legacy_cause, legacy_raw): (i64, String) = tx.query_row(
        "SELECT cause, payload FROM events WHERE run=?1 AND kind='monitor.fired' ORDER BY seq DESC LIMIT 1",
        [RUN],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let legacy_json: serde_json::Value = serde_json::from_str(&legacy_raw)?;
    assert_eq!(legacy_cause, state_fail_seq);
    assert_eq!(
        legacy_json["source_evidence"],
        json!({"source_id": legacy_src, "fact_seq": state_fail_seq, "lifecycle_seq": state_fail_seq, "metrics_seq": grade_seq})
    );

    // Pre-v0.0.4 serialized MonitorState and Observation JSON rows decode cleanly without new keys.
    let old_state: crate::monitors::evaluate::MonitorState = serde_json::from_str(
        r#"{"last":{"at_ms":1,"digest":"t=1","shape":"","value":null},"best":null,"pending_since_ms":null,"last_fired_ms":1,"last_fired_digest":"t=1","fire_count":1}"#,
    )?;
    assert_eq!(old_state.last_fired_comparison_key, None);
    assert_eq!(old_state.spec_revision, 0);
    let old_obs: Observation = serde_json::from_str(
        r#"{"digest":"d1","changed_at_ms":1,"fields":{},"counts":{},"shape":"","status":"finished"}"#,
    )?;
    assert_eq!(old_obs.producer_disposition, None);
    assert_eq!(old_obs.source_evidence, None);

    // Persisted legacy row in monitors_v1 retains dedup behavior without re-firing on unchanged digest.
    tx.execute(
        "INSERT INTO monitors_v1(run,id,owner_role,spec,state,approval,retention) VALUES(?1,?2,?3,?4,?5,'approved','run_scoped')",
        params![
            RUN,
            "old-wheel-watch",
            "core",
            json!({"source":{"type":"hillclimb","run":"prod-a"},"condition":{"type":"finished"},"every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},"expires":{"type":"run_end"},"retention":"run_scoped"}).to_string(),
            json!({"last":{"at_ms":1,"digest":"","shape":"","value":null},"best":null,"pending_since_ms":null,"last_fired_ms":1,"last_fired_digest":"","fire_count":1}).to_string(),
        ],
    )?;
    assert!(journal_pass(&tx, 140)?.fired.is_empty(), "legacy settled monitor re-fired on reopen");
    Ok(())
}

#[test]
fn late_ci_updates_queued_delivery_including_after_fire_and_amends_after_admission() -> Result<()> {
    for expires in ["run_end", "after_fire"] {
        let mut db = db(&format!("late-ci-{expires}"))?;
        let source = "craftax-ci";
        {
            let tx = db.db.transaction()?;
            register(&tx, source)?;
            register(&tx, "craftax-other")?;
            create_hillclimb_monitor(
                &tx,
                "watch-done",
                "core",
                source,
                json!({"type": "outcome", "disposition": "completed"}),
                expires,
            )?;
            create_hillclimb_monitor(
                &tx,
                "other-done",
                "core",
                "craftax-other",
                json!({"type": "outcome", "disposition": "completed"}),
                "run_end",
            )?;
            state_seq(&tx, source, json!({"status": "idle", "hillclimb": {
                "lifecycle": "completed",
                "selected_dev": 0.72,
                "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24}
            }}))?;
            assert_eq!(journal_pass(&tx, 100)?.fired.len(), 1);
            // Force `after_fire` row removal before the late CI arrives.
            assert!(journal_pass(&tx, 110)?.fired.is_empty());
            if expires == "after_fire" {
                assert!(crate::monitors::store::load(&tx, RUN, "watch-done")?.is_none());
            }
            // Exact semantic repeat at a newer sequence emits zero revisions and leaves the queued wake untouched.
            state_seq(&tx, source, json!({"status": "idle", "hillclimb": {
                "lifecycle": "completed",
                "selected_dev": 0.72,
                "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24}
            }}))?;
            assert!(journal_pass(&tx, 120)?.fired.is_empty());
            // Source B settling must not alter Source A's queued evidence.
            state_seq(&tx, "craftax-other", json!({"status": "idle", "hillclimb": {
                "lifecycle": "completed",
                "selected_dev": 0.11
            }}))?;
            assert_eq!(journal_pass(&tx, 125)?.fired.len(), 1);
            // Late CI arrives with identical scores; commit before reopening (restart simulation).
            state_seq(&tx, source, json!({"status": "idle", "hillclimb": {
                "lifecycle": "completed",
                "selected_dev": 0.72,
                "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24, "ci_low": 0.02, "ci_high": 0.06}
            }}))?;
            tx.commit()?;
        }
        let mut reopened = crate::journal::open(&db.dir)?;
        let tx = reopened.transaction()?;
        let ci_seq = head(&tx)?;
        assert_eq!(journal_pass(&tx, 200)?.fired.len(), 1);
        let fire_count: i64 = tx.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind='monitor.fired' AND json_extract(payload,'$.monitor_id')='watch-done'",
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(fire_count, 1, "{expires}: late CI created a duplicate monitor.fired");
        let queued = queued_inputs(&tx, "core")?;
        let watch_queued: Vec<_> = queued
            .iter()
            .filter(|(_, body)| body["wake"]["key"] == "monitor:watch-done")
            .collect();
        assert_eq!(watch_queued.len(), 1, "{expires}: expected 1 actionable queued wake");
        let (active_id, wake_body) = watch_queued[0];
        let mon = &wake_body["wake"]["trigger"]["monitor"];
        assert_eq!(mon["evidence_revision"], json!(2));
        assert_eq!(mon["snapshot"]["fields"]["held_out_ci_low"], json!(0.02));
        assert_eq!(mon["snapshot"]["fields"]["held_out_ci_high"], json!(0.06));
        assert_eq!(mon["snapshot"]["source_evidence"]["fact_seq"], json!(ci_seq));

        // Invalid inverted CI must NOT overwrite the valid queued CI.
        state_seq(&tx, source, json!({"status": "idle", "hillclimb": {
            "lifecycle": "completed",
            "selected_dev": 0.72,
            "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24, "ci_low": 0.09, "ci_high": 0.01}
        }}))?;
        assert!(journal_pass(&tx, 210)?.fired.is_empty());

        // Admit revision 2, then apply revision 3: amended evidence is recorded without waking again.
        mark_input_admitted(&tx, active_id)?;
        let rev3_seq = state_seq(&tx, source, json!({"status": "idle", "hillclimb": {
            "lifecycle": "completed",
            "selected_dev": 0.72,
            "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 32, "ci_low": 0.03, "ci_high": 0.07}
        }}))?;
        assert!(journal_pass(&tx, 300)?.fired.is_empty(), "{expires}: telemetry update admitted a fresh turn");
        let occs = crate::monitors::store::list_occurrences(&tx, RUN)?;
        let occ = occs.iter().find(|o| o.monitor_id == "watch-done").context("occurrence")?;
        assert_eq!(occ.admitted_evidence_revision, Some(2));
        assert_eq!(occ.admitted_snapshot.as_ref().and_then(|s| s.counts.get("held_out_pairs")), Some(&24));
        assert_eq!(occ.evidence_revision, 3);
        assert_eq!(occ.current_snapshot.counts.get("held_out_pairs"), Some(&32));
        assert_eq!(occ.current_snapshot.fields.get("held_out_ci_low"), Some(&0.03));
        assert_eq!(occ.current_snapshot.source_evidence.as_ref().and_then(|s| s.fact_seq), Some(rev3_seq));
    }
    Ok(())
}

#[test]
fn in_doubt_resolving_to_confirmed_failed_supersedes_queued_and_notifies_once_after_admission() -> Result<()> {
    // Case 1: still queued on broad `failed` monitor -> superseded so only confirmed `failed` is delivered.
    {
        let mut db = db("resolve-queued")?;
        let tx = db.db.transaction()?;
        register(&tx, "hc-fail")?;
        create_hillclimb_monitor(&tx, "other-failed", "core", "hc-fail", json!({"type": "failed"}), "run_end")?;
        state_seq(&tx, "hc-fail", json!({"status": "idle", "hillclimb": {
            "lifecycle": "in_doubt", "selected_dev": 0.5,
            "failure_receipt": {"detail": "Admission outcome unknown."}
        }}))?;
        assert_eq!(journal_pass(&tx, 10)?.fired.len(), 1);
        let confirm_seq = state_seq(&tx, "hc-fail", json!({"status": "idle", "hillclimb": {
            "lifecycle": "failed", "selected_dev": 0.5,
            "failure_receipt": {"detail": "Compile admission denied."}
        }}))?;
        assert_eq!(journal_pass(&tx, 20)?.fired.len(), 1);
        assert!(journal_pass(&tx, 30)?.fired.is_empty(), "replay duplicated confirmed failure");
        let queued = queued_inputs(&tx, "core")?;
        assert_eq!(queued.len(), 1);
        let snap = &queued[0].1["wake"]["trigger"]["monitor"]["snapshot"];
        assert_eq!(snap["producer_disposition"], json!("failed"));
        assert_eq!(snap["reason"], json!("Compile admission denied."));
        assert_eq!(snap["source_evidence"]["fact_seq"], json!(confirm_seq));
        assert_eq!(queued[0].1["wake"]["trigger"]["monitor"]["disposition_resolved"], json!(true));
    }

    // Case 2: already admitted on broad `failed` monitor alongside exact `outcome: failed` template.
    {
        let mut db = db("resolve-admitted")?;
        let tx = db.db.transaction()?;
        register(&tx, "hc-fail")?;
        create_hillclimb_monitor(&tx, "broad-failed", "core", "hc-fail", json!({"type": "failed"}), "run_end")?;
        create_hillclimb_monitor(&tx, "exact-failed", "core", "hc-fail", json!({"type": "outcome", "disposition": "failed"}), "after_fire")?;
        create_hillclimb_monitor(&tx, "floor", "core", "hc-fail", json!({"type": "threshold", "field": "held_out_score", "op": "lt", "value": 0.1}), "run_end")?;
        state_seq(&tx, "hc-fail", json!({"status": "idle", "hillclimb": {
            "lifecycle": "in_doubt", "selected_dev": 0.5,
            "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24},
            "failure_receipt": {"detail": "Admission outcome unknown."}
        }}))?;
        let p1 = journal_pass(&tx, 10)?;
        assert_eq!(p1.fired.len(), 1);
        assert_eq!(p1.fired[0].key, "monitor:broad-failed");
        let q1 = queued_inputs(&tx, "core")?;
        mark_input_admitted(&tx, &q1[0].0)?;

        state_seq(&tx, "hc-fail", json!({"status": "idle", "hillclimb": {
            "lifecycle": "failed", "selected_dev": 0.5,
            "held_out": {"score": 0.64, "mean_delta": 0.04, "pairs": 24},
            "failure_receipt": {"detail": "Compile admission denied."}
        }}))?;
        let p2 = journal_pass(&tx, 20)?;
        let mut keys: Vec<&str> = p2.fired.iter().map(|w| w.key.as_str()).collect();
        keys.sort();
        assert_eq!(keys, ["monitor:broad-failed", "monitor:exact-failed"]);
        // Replays produce zero duplicates (and floor stays quiet at 0.64).
        assert!(journal_pass(&tx, 30)?.fired.is_empty());

        // Floor control still fires at absolute held-out score 0.07 even with paired gain +0.04.
        state_seq(&tx, "hc-fail", json!({"status": "idle", "hillclimb": {
            "lifecycle": "failed", "selected_dev": 0.5,
            "held_out": {"score": 0.07, "mean_delta": 0.04, "pairs": 24},
            "failure_receipt": {"detail": "Compile admission denied."}
        }}))?;
        let p3 = journal_pass(&tx, 40)?;
        let mut p3_keys: Vec<&str> = p3.fired.iter().map(|w| w.key.as_str()).collect();
        p3_keys.sort();
        assert_eq!(p3_keys, ["monitor:broad-failed", "monitor:floor"]);
    }

    // Case 3: changing a monitor's source mid-flight preserves the original occurrence's source.
    {
        let mut db = db("source-swap")?;
        let tx = db.db.transaction()?;
        register(&tx, "src-a")?;
        register(&tx, "src-b")?;
        create_hillclimb_monitor(&tx, "watch", "core", "src-a", json!({"type": "outcome", "disposition": "completed"}), "run_end")?;
        state_seq(&tx, "src-a", json!({"status": "idle", "hillclimb": {"lifecycle": "completed", "selected_dev": 0.7}}))?;
        assert_eq!(journal_pass(&tx, 10)?.fired.len(), 1);
        let new_spec: crate::monitors::model::MonitorSpec = serde_json::from_value(json!({
            "source": {"type": "hillclimb", "run": "src-b"},
            "condition": {"type": "outcome", "disposition": "completed"},
            "every": {"type": "on_commit"},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }))?;
        crate::monitors::store::update(&tx, RUN, "core", false, "watch", &new_spec)?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
        state_seq(&tx, "src-b", json!({"status": "idle", "hillclimb": {"lifecycle": "completed", "selected_dev": 0.8}}))?;
        assert_eq!(journal_pass(&tx, 20)?.fired.len(), 1);
        let occs = crate::monitors::store::list_occurrences(&tx, RUN)?;
        assert_eq!(occs.len(), 2);
        assert_eq!(occs[0].source_id, "src-a");
        assert_eq!(occs[0].monitor.spec.source, Source::Hillclimb { run: "src-a".into() });
        assert_eq!(occs[1].source_id, "src-b");
    }

    // Case 4: exact `in_doubt` watch queued is superseded when exact `failed` watch fires on the same producer.
    {
        let mut db = db("exact-indoubt-superseded")?;
        let tx = db.db.transaction()?;
        register(&tx, "src-x")?;
        create_hillclimb_monitor(&tx, "x-doubt", "core", "src-x", json!({"type": "outcome", "disposition": "in_doubt"}), "run_end")?;
        create_hillclimb_monitor(&tx, "x-failed", "core", "src-x", json!({"type": "outcome", "disposition": "failed"}), "after_fire")?;
        state_seq(&tx, "src-x", json!({"status": "idle", "hillclimb": {"lifecycle": "in_doubt", "reason": "timeout"}}))?;
        assert_eq!(journal_pass(&tx, 10)?.fired.len(), 1);
        state_seq(&tx, "src-x", json!({"status": "idle", "hillclimb": {"lifecycle": "failed", "reason": "denied"}}))?;
        assert_eq!(journal_pass(&tx, 20)?.fired.len(), 1);
        let queued = queued_inputs(&tx, "core")?;
        assert_eq!(queued.len(), 1);
        assert_eq!(queued[0].1["wake"]["key"], "monitor:x-failed");
        assert_eq!(queued[0].1["wake"]["trigger"]["monitor"]["snapshot"]["producer_disposition"], json!("failed"));
    }
    Ok(())
}
