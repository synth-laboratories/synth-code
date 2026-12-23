use super::{
    Hillclimb, InDoubtReason, PAIRED_EVIDENCE_KIND, PairedMeasurement, ReviewDisposition,
    improvement_preserves_all, paired_signal_payload,
};
use anyhow::Result;
use engine_core::view_state::PairedReviewChecks;
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use std::path::PathBuf;

struct TempDir(PathBuf);

impl Drop for TempDir {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

fn temp_journal(label: &str) -> Result<(TempDir, Connection)> {
    let dir = TempDir(std::env::temp_dir().join(format!(
        "sc-paired-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    )));
    std::fs::create_dir_all(&dir.0)?;
    let mut db = crate::journal::open(&dir.0)?;
    db.execute("INSERT INTO runs VALUES('r')", [])?;
    db.execute("INSERT INTO run_state VALUES('r','active')", [])?;
    let tx = db.transaction()?;
    let reg_seq = crate::journal::append_test_fact(&tx, "r", "source.registered", 0, json!({"source":"batched-pairs"}))?;
    tx.execute("INSERT INTO surface_sources(run,source,registration,seq) VALUES('r','batched-pairs','{}',?1)", [reg_seq])?;
    tx.commit()?;
    Ok((dir, db))
}

fn set_criterion(db: &Connection, revision: i64, achievement: &str, focus: Value) -> Result<()> {
    let layout = json!({
        "mounts": [{
            "id": "batched-pairs",
            "source_id": "batched-pairs",
            "view_id": "glyph-job",
            "slot": "right.top",
            "density": "full",
            "review_criterion": format!("Require positive mean gain and preserve {achievement}."),
            "review_checks": {
                "positive_mean_gain": true,
                "preserve_achievement": achievement,
                "positive_ci_lower_bound": false
            },
            "emits": null,
            "consumes": null
        }],
        "cursors": {},
        "pins": [],
        "focus": focus,
        "tiling": "balanced",
        "renderer": null,
        "activity_groups": []
    });
    db.execute(
        "INSERT INTO run_view_state(run,revision,layout) VALUES('r',?1,?2)
         ON CONFLICT(run) DO UPDATE SET revision=excluded.revision, layout=excluded.layout",
        params![revision, layout.to_string()],
    )?;
    Ok(())
}

fn append_state_and_signal(db: &mut Connection, fact_id: &str, hillclimb: Value) -> Result<Option<Value>> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run='r'", [], |r| r.get(0))?;
    let seq = crate::journal::append_test_fact(
        &tx,
        "r",
        "source.fact",
        cause,
        json!({
            "source": "batched-pairs",
            "plugin": "glyph",
            "id": fact_id,
            "dialect": "returns",
            "dialect_version": 1,
            "kind": "state",
            "payload": {"hillclimb": hillclimb}
        }),
    )?;
    let signal = paired_signal_payload(&tx, "r", "batched-pairs", seq)?;
    if let Some(ref payload) = signal {
        crate::journal::append_test_fact(&tx, "r", PAIRED_EVIDENCE_KIND, seq, payload.clone())?;
    }
    tx.execute(
        "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES('r','batched-pairs','state',?1)
         ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
        [seq],
    )?;
    tx.commit()?;
    Ok(signal)
}

fn world(name: &str, champion: f64, achievements: &[&str]) -> Value {
    json!({
        "world": name,
        "seed": 10,
        "champion": champion,
        "seed_achievements": ["collect_iron", "collect_stone"],
        "champion_achievements": achievements,
        "seed_rollout": format!("{name}-baseline"),
        "champion_rollout": format!("{name}-candidate"),
    })
}

#[test]
fn healthy_results_still_need_the_owners_required_evidence() -> Result<()> {
    let mut board: Hillclimb = serde_json::from_value(json!({
        "paired_worlds":[{"world":"w","seed":2,"champion":3,"seed_rollout":"a","champion_rollout":"b",
                          "seed_achievements":["iron"],"champion_achievements":["iron"]}],
        "paired_policies":{"seed":"first","selected":"next"}, "held_out":{"pairs":1,"mean_delta":1}}))?;
    let mut checks: PairedReviewChecks = serde_json::from_value(json!({"positive_mean_gain":true,
        "preserve_achievement":"iron","positive_ci_lower_bound":false}))?;
    assert!(improvement_preserves_all(&board));
    assert!(!board.owner_check_unresolved(&checks));
    checks.positive_ci_lower_bound = true;
    assert!(board.owner_check_unresolved(&checks));
    board.held_out.ci_method = Some("paired_t_95_gepa_live_v1".to_owned());
    board.held_out.ci_low = Some(0.25);
    board.held_out.ci_high = Some(1.5);
    assert!(board.owner_check_unresolved(&checks));
    board.paired_worlds.push(serde_json::from_value(json!({"world":"x","seed":2,"champion":3,
        "seed_rollout":"c","champion_rollout":"d","seed_achievements":[],"champion_achievements":[]}))?);
    board.held_out.pairs = board.paired_worlds.len();
    assert!(!board.owner_check_unresolved(&checks));
    checks.preserve_achievement = "stone".to_owned().try_into().map_err(|e: &str| anyhow::anyhow!(e))?;
    assert!(board.owner_check_unresolved(&checks));
    Ok(())
}

#[test]
fn unrelated_achievement_loss_only_wakes_an_unscoped_or_affected_review() -> Result<()> {
    let mut board: Hillclimb = serde_json::from_value(json!({
        "paired_worlds":[{"world":"a","seed":2,"champion":4,"seed_rollout":"a0","champion_rollout":"a1",
                          "seed_achievements":["iron","stone"],"champion_achievements":["stone"]}],
        "paired_policies":{"seed":"x","selected":"y"},"held_out":{"pairs":1,"mean_delta":2}}))?;
    let mut checks: PairedReviewChecks = serde_json::from_value(json!({"positive_mean_gain":true,
        "preserve_achievement":"stone","positive_ci_lower_bound":false}))?;
    assert!(!improvement_preserves_all(&board));
    assert!(!board.owner_check_unresolved(&checks));
    checks.preserve_achievement = "iron".to_owned().try_into().map_err(|e: &str| anyhow::anyhow!(e))?;
    assert!(board.owner_check_unresolved(&checks));
    checks.preserve_achievement = "stone".to_owned().try_into().map_err(|e: &str| anyhow::anyhow!(e))?;
    board.paired_worlds[0].champion_rollout = None;
    assert!(board.owner_check_unresolved(&checks));
    Ok(())
}

#[test]
fn paired_exception_keeps_losses_and_unknowns_visible() -> Result<()> {
    let row = json!({"world":"w","seed":2,"champion":3,"seed_rollout":"a","champion_rollout":"b",
                     "seed_achievements":["rare"],"champion_achievements":["new","rare"]});
    let board = json!({"paired_worlds":[row],"paired_policies":{"seed":"first","selected":"next"},
                       "held_out":{"pairs":1,"mean_delta":1}});
    assert!(improvement_preserves_all(&serde_json::from_value(board.clone())?));
    for (path, replacement) in [
        ("/paired_worlds/0/champion_achievements", json!(["new"])),
        ("/paired_worlds/0/seed_achievements", json!(null)),
        ("/paired_worlds/0/champion", json!(1)),
        ("/paired_worlds/0/champion_rollout", json!("a")),
        ("/held_out/pairs", json!(2)),
        ("/held_out/mean_delta", json!(0)),
        ("/paired_worlds", json!([])),
    ] {
        let mut case = board.clone();
        if let Some(slot) = case.pointer_mut(path) {
            *slot = replacement;
        }
        assert!(!improvement_preserves_all(&serde_json::from_value(case)?), "{path}");
    }
    Ok(())
}

#[test]
fn contradictory_aggregate_and_single_positive_row_are_not_satisfied() -> Result<()> {
    let checks: PairedReviewChecks = serde_json::from_value(json!({
        "positive_mean_gain": true,
        "preserve_achievement": "collect_iron",
        "positive_ci_lower_bound": false
    }))?;
    // Item 2.1 fixture: row deltas +4 and -9 (derived mean -2.5) with contradictory declared +1.0.
    let contradictory: Hillclimb = serde_json::from_value(json!({
        "paired_worlds": [
            world("world-9", 14.0, &["collect_iron", "collect_stone"]),
            world("world-22", 1.0, &["collect_iron"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": 1.0},
    }))?;
    assert!(matches!(
        PairedMeasurement::from_board(&contradictory),
        PairedMeasurement::InDoubt {
            reason: InDoubtReason::AggregateMeanMismatch,
            derived_mean_delta: Some(derived),
            declared_mean_delta: Some(declared),
            ..
        } if (derived - (-2.5)).abs() < 1e-9 && (declared - 1.0).abs() < 1e-9
    ));
    assert_eq!(contradictory.owner_check_disposition(&checks), ReviewDisposition::InDoubt);
    assert!(contradictory.owner_check_unresolved(&checks));
    assert!(!improvement_preserves_all(&contradictory));

    // Even when declared mean honestly matches -2.5, a single positive row (+4) cannot satisfy gain.
    let negative_mean: Hillclimb = serde_json::from_value(json!({
        "paired_worlds": [
            world("world-9", 14.0, &["collect_iron", "collect_stone"]),
            world("world-22", 1.0, &["collect_iron"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": -2.5},
    }))?;
    assert_eq!(negative_mean.owner_check_disposition(&checks), ReviewDisposition::Violated);
    assert!(negative_mean.owner_check_unresolved(&checks));
    Ok(())
}

#[test]
fn inconsistent_interval_marks_scoped_check_in_doubt_while_preserving_unscoped_row_check() -> Result<()> {
    let board: Hillclimb = serde_json::from_value(json!({
        "paired_worlds": [
            world("world-9", 12.0, &["collect_iron", "collect_stone"]),
            world("world-22", 12.0, &["collect_iron", "collect_stone"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": 2.0, "ci_low": 0.25, "ci_high": 1.0, "ci_method": "paired_t_95_gepa_live_v1"},
    }))?;
    let checks: PairedReviewChecks = serde_json::from_value(json!({
        "positive_mean_gain": true,
        "preserve_achievement": "collect_iron",
        "positive_ci_lower_bound": true
    }))?;
    assert!(improvement_preserves_all(&board));
    assert_eq!(board.owner_check_disposition(&checks), ReviewDisposition::InDoubt);
    assert!(board.owner_check_unresolved(&checks));
    Ok(())
}

#[test]
fn criterion_change_from_iron_to_stone_reemits_superseding_signal() -> Result<()> {
    let (_dir, mut db) = temp_journal("criterion-change")?;
    set_criterion(&db, 1, "collect_iron", json!({"kind": "composer"}))?;
    let board = json!({
        "paired_worlds": [
            world("world-9", 14.0, &["collect_iron", "collect_stone"]),
            world("world-22", 8.0, &["collect_iron"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": 1.0},
    });
    let first = append_state_and_signal(&mut db, "f1", board.clone())?
        .ok_or_else(|| anyhow::anyhow!("expected initial signal"))?;
    assert_eq!(first["disposition"], json!("satisfied"));
    assert_eq!(first["owner_check_unresolved"], json!(false));
    assert_eq!(first["layout_revision"], json!(1));

    // Unrelated layout focus edit without changing the criterion stays quiet for unchanged rows.
    set_criterion(&db, 2, "collect_iron", json!({"kind": "mount", "mount": "batched-pairs"}))?;
    assert!(append_state_and_signal(&mut db, "f2", board.clone())?.is_none());

    // Changing collect_iron -> collect_stone with identical rows emits a superseding Violated signal.
    set_criterion(&db, 3, "collect_stone", json!({"kind": "mount", "mount": "batched-pairs"}))?;
    let second = append_state_and_signal(&mut db, "f3", board)?
        .ok_or_else(|| anyhow::anyhow!("expected superseding criterion signal"))?;
    assert_eq!(second["disposition"], json!("violated"));
    assert_eq!(second["owner_check_unresolved"], json!(true));
    assert_eq!(second["layout_revision"], json!(3));
    assert_ne!(second["criterion_digest"], first["criterion_digest"]);
    assert!(second["supersedes_signal"].as_i64().is_some());
    Ok(())
}

#[test]
fn withdrawal_emits_unavailable_distinct_from_initially_empty_and_survives_reload() -> Result<()> {
    let (dir, mut db) = temp_journal("withdrawal")?;
    set_criterion(&db, 1, "collect_iron", json!({"kind": "composer"}))?;
    let empty = json!({
        "paired_worlds": [],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 0, "mean_delta": null},
    });
    assert!(
        append_state_and_signal(&mut db, "initial-empty", empty.clone())?.is_none(),
        "an initially empty run must not emit a withdrawal signal"
    );
    let active = json!({
        "paired_worlds": [
            world("world-9", 14.0, &["collect_iron", "collect_stone"]),
            world("world-22", 8.0, &["collect_iron"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": 1.0},
    });
    let first = append_state_and_signal(&mut db, "active-1", active.clone())?
        .ok_or_else(|| anyhow::anyhow!("expected initial active signal"))?;
    assert_eq!(first["withdrawn"], json!(false));

    // Simulate reload/restart before withdrawing evidence.
    drop(db);
    let mut reopened = crate::journal::open(&dir.0)?;
    let withdrawn = append_state_and_signal(&mut reopened, "withdrawn-1", empty.clone())?
        .ok_or_else(|| anyhow::anyhow!("expected superseding withdrawal signal"))?;
    assert_eq!(withdrawn["withdrawn"], json!(true));
    assert_eq!(withdrawn["disposition"], json!("unavailable"));
    assert_eq!(withdrawn["owner_check_unresolved"], json!(true));
    assert!(withdrawn["supersedes_signal"].as_i64().is_some());

    // Repeated identical empty payload does not emit duplicate withdrawals.
    assert!(append_state_and_signal(&mut reopened, "withdrawn-2", empty)?.is_none());

    // Restoring paired evidence after withdrawal emits a fresh superseding signal.
    let restored = append_state_and_signal(&mut reopened, "restored-1", active)?
        .ok_or_else(|| anyhow::anyhow!("expected restored signal"))?;
    assert_eq!(restored["withdrawn"], json!(false));
    assert_eq!(restored["disposition"], json!("satisfied"));
    assert!(restored["supersedes_signal"].as_i64().is_some());
    Ok(())
}

#[test]
fn verified_measurement_includes_schema_version_and_equal_weighting() -> Result<()> {
    let board: Hillclimb = serde_json::from_value(json!({
        "paired_worlds": [
            world("world-9", 14.0, &["collect_iron", "collect_stone"]),
            world("world-22", 8.0, &["collect_iron", "collect_stone"]),
        ],
        "paired_policies": {"seed": "baseline", "selected": "candidate"},
        "held_out": {"pairs": 2, "mean_delta": 1.0},
    }))?;
    let measurement = PairedMeasurement::from_board(&board);
    assert!(matches!(
        measurement,
        PairedMeasurement::Verified {
            schema_version: 1,
            weighting: "equal",
            pair_count: 2,
            ..
        }
    ));
    let encoded = serde_json::to_value(&measurement)?;
    assert_eq!(encoded["status"], json!("verified"));
    assert_eq!(encoded["schema_version"], json!(1));
    assert_eq!(encoded["weighting"], json!("equal"));
    assert_eq!(encoded["pair_count"], json!(2));
    Ok(())
}

#[test]
fn quiet_criterion_edit_via_ui_manage_reevaluates_latest_state_fact() -> Result<()> {
    let dir = TempDir(std::env::temp_dir().join(format!(
        "sc-paired-quiet-edit-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    )));
    std::fs::create_dir_all(&dir.0)?;
    let mut db = crate::journal::open(&dir.0)?;
    db.execute("INSERT INTO runs VALUES('r')", [])?;
    db.execute("INSERT INTO run_state VALUES('r','active')", [])?;
    #[cfg(feature = "public-edition")]
    {
        let tx = db.transaction()?;
        crate::edition::test_pack_on(&tx, "r")?;
        tx.commit()?;
    }
    let start = {
        let tx = db.transaction()?;
        let seq = crate::journal::append_test_fact(&tx, "r", "run.started", 0, json!({}))?;
        tx.commit()?;
        seq
    };
    let feed = crate::surface::Feed::default();
    let reg_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "source.register",
        "source": "batched-pairs",
        "plugin": "glyph",
        "dialect": "returns",
        "dialect_version": 1,
        "schema_ref": "returns-v1",
        "transport": "push",
        "bounds": {"max_payload_bytes": 16384},
        "facts": {"state": {"type": "object"}},
        "streams": {},
        "views": ["glyph-job"]
    }))?;
    crate::surface::write(&mut db, "r", reg_cmd, &feed)?;
    let reg_seq: i64 = db.query_row(
        "SELECT seq FROM surface_sources WHERE run='r' AND source='batched-pairs'",
        [],
        |row| row.get(0),
    )?;
    assert!(reg_seq > start);

    let mount_op = |expected_revision: i64, achievement: &str| -> Result<crate::protocol::Command> {
        Ok(serde_json::from_value(json!({
            "op": "ui_manage",
            "action": "apply",
            "args": {
                "expected_revision": expected_revision,
                "changes": [{
                    "change": "mount",
                    "mount": {
                        "id": "batched-pairs",
                        "source_id": "batched-pairs",
                        "view_id": "glyph-job",
                        "slot": "right.top",
                        "density": "full",
                        "review_criterion": format!("Require positive mean gain and preserve {achievement}."),
                        "review_checks": {
                            "positive_mean_gain": true,
                            "preserve_achievement": achievement,
                            "positive_ci_lower_bound": false
                        }
                    }
                }]
            }
        }))?)
    };
    crate::surface::write(&mut db, "r", mount_op(0, "collect_iron")?, &feed)?;

    let fact_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "source.fact",
        "source": "batched-pairs",
        "dialect": "returns",
        "dialect_version": 1,
        "id": "state-1",
        "kind": "state",
        "cause": reg_seq,
        "payload": {
            "hillclimb": {
                "paired_worlds": [
                    world("world-9", 14.0, &["collect_iron", "collect_stone"]),
                    world("world-22", 8.0, &["collect_iron"]),
                ],
                "paired_policies": {"seed": "baseline", "selected": "candidate"},
                "held_out": {"pairs": 2, "mean_delta": 1.0}
            }
        }
    }))?;
    crate::surface::write(&mut db, "r", fact_cmd, &feed)?;
    let fact_seq: i64 = db.query_row(
        "SELECT seq FROM surface_fact_heads WHERE run='r' AND source='batched-pairs' AND kind='state'",
        [],
        |row| row.get(0),
    )?;
    let read_signals = |conn: &Connection| -> Result<Vec<(i64, Value)>> {
        let mut stmt = conn.prepare(
            "SELECT seq, payload FROM events WHERE run='r' AND kind=?1 ORDER BY seq",
        )?;
        stmt.query_map([PAIRED_EVIDENCE_KIND], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?))
        })?
        .map(|item| {
            let (seq, raw) = item?;
            Ok((seq, serde_json::from_str(&raw)?))
        })
        .collect()
    };
    let initial = read_signals(&db)?;
    assert_eq!(initial.len(), 1);
    assert_eq!(initial[0].1["disposition"], json!("satisfied"));

    // Focus-only layout mutation keeps criterion_digest unchanged and emits nothing.
    let focus_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "ui_manage",
        "action": "apply",
        "args": {
            "expected_revision": 1,
            "changes": [{"change": "focus", "target": {"kind": "mount", "mount": "batched-pairs"}}]
        }
    }))?;
    crate::surface::write(&mut db, "r", focus_cmd, &feed)?;
    assert_eq!(read_signals(&db)?.len(), 1);

    // Criterion edit with no subsequent source.fact immediately emits the superseding signal.
    let revise_cmd: crate::protocol::Command = serde_json::from_value(json!({
        "op": "ui_manage",
        "action": "apply",
        "args": {
            "expected_revision": 2,
            "changes": [
                {"change": "unmount", "id": "batched-pairs"},
                {
                    "change": "mount",
                    "mount": {
                        "id": "batched-pairs",
                        "source_id": "batched-pairs",
                        "view_id": "glyph-job",
                        "slot": "right.top",
                        "density": "full",
                        "review_criterion": "Require positive mean gain and preserve collect_stone.",
                        "review_checks": {
                            "positive_mean_gain": true,
                            "preserve_achievement": "collect_stone",
                            "positive_ci_lower_bound": false
                        }
                    }
                }
            ]
        }
    }))?;
    crate::surface::write(&mut db, "r", revise_cmd, &feed)?;
    let signals = read_signals(&db)?;
    assert_eq!(signals.len(), 2, "expected immediate re-evaluation on quiet criterion edit");
    assert_eq!(signals[1].1["source_fact"], json!(fact_seq));
    assert_eq!(signals[1].1["layout_revision"], json!(3));
    assert_eq!(signals[1].1["disposition"], json!("violated"));
    assert_eq!(signals[1].1["owner_check_unresolved"], json!(true));
    assert_eq!(signals[1].1["supersedes_signal"], json!(initial[0].0));
    assert_ne!(signals[1].1["criterion_digest"], initial[0].1["criterion_digest"]);
    Ok(())
}
