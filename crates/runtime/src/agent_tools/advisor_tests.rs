//! `hillclimb_read` and `glyph_summarize`: grant refusal, argument refusal, the row bound,
//! replay through `once`, and the named absence of an unregistered source.
use super::*;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use serde_json::{Value, json};

const RUN: &str = "advisor-tools-run";
const TURN: &str = "turn-1";
const ACTOR: &str = "side";

struct Journal {
    dir: std::path::PathBuf,
    db: rusqlite::Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

#[derive(Serialize)]
struct Empty {}

fn journal(label: &str, allow: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "advisor-tools-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    std::fs::write(dir.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant(allow)?)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

const GRANTED: &str = r#""hillclimb_read", "glyph_summarize""#;

fn step(cause: i64) -> StepContext<'static> {
    StepContext { run: RUN, identity: "advisor-tools-run/turn-1", step: 0, turn: TURN, actor: ACTOR, cause }
}

fn dispatch(tx: &Transaction, cause: i64, id: &str, name: &str, arguments: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(tx, &step(cause), &ToolCall { call_id: id, name, arguments })
}

fn output(dispatch: &ToolDispatch) -> Result<Value> {
    let ToolDispatch::Completed { output_json } = dispatch else { anyhow::bail!("not completed: {dispatch:?}") };
    let mut wrapped: Value = serde_json::from_str(output_json)?;
    anyhow::ensure!(wrapped["status"] == json!("complete"), "{wrapped}");
    Ok(wrapped["output"].take())
}

fn plant_grade(tx: &Transaction, cohort: &str, value: f64) -> Result<i64> {
    // The production shape: a native `source.fact` envelope (`hillclimb::record` via `native::append`).
    crate::journal::append_test_fact(tx, RUN, "source.fact", 1, json!({
        "source": "native-hillclimb", "kind": GRADE_KIND, "payload": {"cohort": cohort, "candidate_value": value}
    }))
}

#[test]
fn ungranted_evidence_reads_are_refused_with_a_typed_code() -> Result<()> {
    // Guard: the registry's grant check; removing it lets both reads through.
    let mut journal = journal("refuse", "")?;
    let tx = journal.db.transaction()?;
    for (name, args) in [("hillclimb_read", r#"{"query":"campaigns"}"#), ("glyph_summarize", r#"{"source":"s"}"#)] {
        assert_eq!(dispatch(&tx, journal.cause, "c1", name, args)?, refused(ToolRefusalCode::ToolNotGranted), "{name}");
    }
    Ok(())
}

#[test]
fn hillclimb_grades_are_bounded_replayed_and_argument_checked() -> Result<()> {
    let mut journal = journal("grades", GRANTED)?;
    let tx = journal.db.transaction()?;
    let mut last = 0;
    for n in 0..=ROWS {
        last = plant_grade(&tx, "train", n as f64)?;
    }
    let args = r#"{"query":"grades","since":0}"#;
    let body = output(&dispatch(&tx, journal.cause, "g1", "hillclimb_read", args)?)?;
    // Guard: `bounded` cuts to the row bound and reports more.
    assert_eq!(body["rows"].as_array().map(Vec::len), Some(ROWS));
    assert_eq!(body["truncated"], json!(true));
    // Guard: `once`; a replayed call returns its recorded output though the store moved on.
    let tail = format!(r#"{{"query":"grades","since":{}}}"#, last - 1);
    let first = dispatch(&tx, journal.cause, "g2", "hillclimb_read", &tail)?;
    assert_eq!(output(&first)?["rows"].as_array().map(Vec::len), Some(1));
    plant_grade(&tx, "heldout", 0.5)?;
    assert_eq!(dispatch(&tx, journal.cause, "g2", "hillclimb_read", &tail)?, first, "a replay re-read the store");
    let fresh = output(&dispatch(&tx, journal.cause, "g5", "hillclimb_read", &tail)?)?;
    assert_eq!(fresh["rows"].as_array().and_then(|rows| rows.last()).map(|row| row["payload"]["cohort"].clone()), Some(json!("heldout")));
    for bad in [r#"{"query":"grades"}"#, r#"{"query":"everything"}"#, r#"{"query":"campaigns","since":1}"#] {
        assert_eq!(
            dispatch(&tx, journal.cause, "g3", "hillclimb_read", bad)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid),
            "{bad}"
        );
    }
    let campaigns = output(&dispatch(&tx, journal.cause, "g4", "hillclimb_read", r#"{"query":"campaigns"}"#)?)?;
    assert_eq!(campaigns, json!({"query":"campaigns","rows":[],"truncated":false}));
    Ok(())
}

#[test]
fn glyph_summarize_reads_the_persisted_fold_or_names_its_absence() -> Result<()> {
    let mut journal = journal("glyph", GRANTED)?;
    let tx = journal.db.transaction()?;
    let absent = output(&dispatch(&tx, journal.cause, "s1", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(absent, json!({"status":"unregistered","source":"loss"}));
    let registered = crate::journal::append_test_fact(&tx, RUN, "test.registered", 1, json!({"source":"loss"}))?;
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
        params![RUN, "loss", r#"{"source":"loss","plugin":"glyph"}"#, registered],
    )?;
    let inventory = output(&dispatch(&tx, journal.cause, "list", "glyph_summarize", "{}")?)?;
    assert_eq!(inventory, json!({"status":"sources","sources":[{"source":"loss","dialect":null}],"truncated":false}));
    assert_eq!(dispatch(&tx, journal.cause, "invalid", "glyph_summarize", r#"{"achievement":"loss"}"#)?,
               refused(ToolRefusalCode::ToolArgumentsInvalid));
    let fact = crate::journal::append_test_fact(&tx, RUN, "test.fact", registered, json!({"mean": 0.25}))?;
    tx.execute("INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)", params![RUN, "loss", "summary", fact])?;
    let inventory = output(&dispatch(&tx, journal.cause, "list", "glyph_summarize", "{}")?)?;
    assert_eq!(inventory["sources"], json!([{"source":"loss","dialect":null}]));
    let folded = output(&dispatch(&tx, journal.cause, "s2", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(folded["status"], json!("folded"));
    assert_eq!(folded["registration"]["plugin"], json!("glyph"));
    assert_eq!(folded["heads"], json!([{"kind":"summary","seq":fact,"payload":{"mean":0.25}}]));
    let envelope = json!({"kind":"samples","source":"loss","payload":{"mean":0}});
    let old = crate::journal::append_test_fact(&tx, RUN, "source.fact", fact, envelope.clone())?;
    let exact = output(&dispatch(&tx,journal.cause,"exact","glyph_summarize",&json!({"fact_seq":old}).to_string())?)?;
    assert_eq!(exact["source"], "loss");
    assert_eq!(exact["heads"], json!([{"kind":"samples","seq":old,"payload":envelope}]));
    let non_fact = output(&dispatch(&tx,journal.cause,"missing","glyph_summarize",&json!({"fact_seq":registered}).to_string())?)?;
    assert_eq!(non_fact["status"], "source_fact_unavailable");
    // Guard: `once`; the same call id returns its first answer after the fact heads move.
    let moved = crate::journal::append_test_fact(&tx, RUN, "test.fact", registered, json!({"mean": 0.5}))?;
    tx.execute("UPDATE surface_fact_heads SET seq=? WHERE run=? AND source=? AND kind=?", params![moved, RUN, "loss", "summary"])?;
    let replayed = output(&dispatch(&tx, journal.cause, "s2", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(replayed, folded, "a replay re-read the moved heads");
    let checks = json!({"positive_mean_gain":true,"preserve_achievement":"stone","positive_ci_lower_bound":false});
    let mut layout = serde_json::to_value(engine_core::view_state::ViewState::default().layout)?;
    layout["mounts"] = json!([
        {"id":"compare","source_id":"loss","view_id":"glyph-job","slot":"right.top","review_checks":checks},
        {"id":"other","source_id":"other","view_id":"glyph-job","slot":"right.bottom","review_criterion":"different rule"}
    ]);
    tx.execute("INSERT INTO run_view_state(run,revision,layout) VALUES(?,1,?)",
               params![RUN, layout.to_string()])?;
    let fresh = output(&dispatch(&tx, journal.cause, "s4", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(fresh["reviews"], json!([{"mount":"compare","checks":checks}]));
    assert_eq!(fresh["heads"], json!([{"kind":"summary","seq":moved,"payload":{"mean":0.5}}]));
    assert_eq!(
        dispatch(&tx, journal.cause, "s3", "glyph_summarize", r#"{"stream":"loss"}"#)?,
        refused(ToolRefusalCode::ToolArgumentsInvalid)
    );
    Ok(())
}

#[test]
fn source_index_reports_only_measured_field_names_from_small_heads() -> Result<()> {
    let mut journal = journal("field-index", GRANTED)?;
    let tx = journal.db.transaction()?;
    tx.execute("INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
               params![RUN, "profile", r#"{"source":"profile","plugin":"rex"}"#, journal.cause])?;
    for (call, label) in [("small", "private".to_owned()), ("oversized", "x".repeat(8192))] {
        let payload = json!({"source":"profile","kind":"measurement","payload":{"samples":[{"job":label,"wait":7,"compute":3}]}});
        let seq = crate::journal::append_test_fact(&tx, RUN, "source.fact", journal.cause, payload)?;
        tx.execute("INSERT OR REPLACE INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)",
                   params![RUN, "profile", "measurement", seq])?;
        let index = output(&dispatch(&tx, journal.cause, call, "glyph_summarize", "{}")?)?;
        let mut expected = json!({"source":"profile","dialect":null});
        if call == "small" {
            expected["fact_seq"] = seq.into();
            expected["measurement_fields"] = json!(["compute", "wait"]);
        }
        assert_eq!(index["sources"], json!([expected]));
    }
    Ok(())
}

#[test]
fn table_gaps_belong_to_the_same_row_as_their_labels() -> Result<()> {
    let body = json!({"payload":{"samples":[{"job":"J1","wait":7},
        {"job":"J2","wait":0,"compute":11},{"job":"J3","wait":2,"compute":null}]}});
    let head = FactHead {kind:"measurement".into(),seq:3,payload:RawValue::from_string(body.to_string())?};
    let tables = serde_json::to_value(episode_tables(&[head], false)?)?;
    assert_eq!(tables[0]["missing_examples"], json!([
        {"row_index":0,"labels":{"job":"J1"},"unmeasured":["compute"]},
        {"row_index":2,"labels":{"job":"J3"},"unmeasured":["compute"]}
    ]));
    Ok(())
}

#[test]
fn exact_achievement_preserves_absence_and_rollout_identity() -> Result<()> {
    let board = json!({"payload":{"hillclimb":{
        "paired_policies":{"seed":"incumbent","selected":"candidate"},
        "held_out":{"pairs":2,"mean_delta":2.0,"ci_low":null,"ci_high":null},
        "paired_worlds":[
            {"world":"one","seed_achievements":["collect_iron"],"champion_achievements":["make_iron_pickaxe"],
             "seed_rollout":"s1","champion_rollout":"c1"},
            {"world":"two","seed_achievements":[],"champion_achievements":null,
             "seed_rollout":"s2","champion_rollout":"c2"}
        ]
    }}});
    let project = |body: &Value, id: &str| -> Result<Value> {
        let head = FactHead {kind:"state".into(),seq:7,payload:RawValue::from_string(body.to_string())?};
        output(&achievement::project("craftax", id, &[head])?)
    };
    let result = project(&board, "collect_iron")?;
    assert_eq!(result["observed_in_pair"], true);
    assert_eq!(result["retention"], json!({"baseline_eligible":1,"retained":0,"lost":1,
        "eligible_outcome_unknown":0,"eligibility_unknown":0}));
    let mut incomplete = board.clone();
    let worlds = &mut incomplete["payload"]["hillclimb"]["paired_worlds"];
    worlds[0]["champion_achievements"] = Value::Null;
    worlds[1]["seed_achievements"] = Value::Null;
    assert_eq!(project(&incomplete, "collect_iron")?["retention"], json!({"baseline_eligible":1,
        "retained":0,"lost":0,"eligible_outcome_unknown":1,"eligibility_unknown":1}));
    assert_eq!(result["measurements"], json!({"positive_mean_gain":true, "all_eligible_retained":false,
        "positive_ci_lower_bound":null}));
    let mut complete = board.clone();
    let held = &mut complete["payload"]["hillclimb"]["held_out"];
    held["ci_low"] = json!(0.25);
    held["ci_high"] = json!(1.5);
    assert!(project(&complete, "collect_iron")?["measurements"]["positive_ci_lower_bound"].is_null());
    complete["payload"]["hillclimb"]["held_out"]["ci_method"] = json!("paired_t_95_gepa_live_v1");
    // A purported interval that excludes the producer mean is inconsistent.
    assert!(project(&complete, "collect_iron")?["measurements"]["positive_ci_lower_bound"].is_null());
    complete["payload"]["hillclimb"]["held_out"]["ci_high"] = json!(2.5);
    assert_eq!(project(&complete, "collect_iron")?["measurements"]["positive_ci_lower_bound"], true);
    assert!(project(&incomplete, "collect_iron")?["measurements"]["all_eligible_retained"].is_null());
    let unresolved = project(&board, "iron")?;
    assert_eq!(unresolved["observed_in_pair"], false);
    assert_eq!(unresolved["observed_id_examples"], json!(["collect_iron", "make_iron_pickaxe"]));
    assert_eq!(result["rows"][0], json!({"world":"one","seed":true,"selected":false,"seed_rollout":"s1","selected_rollout":"c1"}));
    assert_eq!(result["rows"][1]["selected"], Value::Null);
    assert_eq!(result["held_out"]["mean_delta"], 2.0);
    assert_eq!(result["seq"], 7);
    let mut duplicate = board;
    duplicate["payload"]["hillclimb"]["paired_worlds"][1]["world"] = json!("one");
    assert_eq!(project(&duplicate, "collect_iron")?["status"], "paired_evidence_unavailable");
    Ok(())
}

#[test]
fn glyph_summarize_lists_active_mounted_panels_sorted_bounded_and_run_scoped() -> Result<()> {
    use engine_core::limits::SIDE_PANELS_LIVE_MAX;

    let mut journal = journal("mounted-panels", GRANTED)?;
    let tx = journal.db.transaction()?;
    for source in ["loss", "latency"] {
        let reg = json!({"source": source, "plugin": "rex"}).to_string();
        tx.execute("INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)", params![RUN, source, reg, journal.cause])?;
    }
    let fact = crate::journal::append_test_fact(&tx, RUN, "source.fact", journal.cause, json!({"source":"loss","kind":"measurement","payload":{}}))?;
    tx.execute("INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)", params![RUN, "loss", "measurement", fact])?;
    tx.execute("INSERT INTO runs VALUES('other-run')", [])?;
    for (run, panel_id, source, view) in [
        (RUN, "zeta-panel", "loss", "episodes"),
        (RUN, "alpha-panel", "loss", "timeline"),
        (RUN, "beta-panel", "latency", "chart"),
        ("other-run", "foreign-panel", "loss", "episodes"),
    ] {
        let spec = json!({"view": view, "stale_after_ms": 30_000}).to_string();
        tx.execute(
            "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq) VALUES(?,?,?,?,?,NULL)",
            params![run, panel_id, "visualizer", source, spec],
        )?;
    }
    let index = output(&dispatch(&tx, journal.cause, "idx", "glyph_summarize", "{}")?)?;
    assert_eq!(index["mounted_panels"], json!([
        {"panel_id":"alpha-panel","source_id":"loss","view":"timeline"},
        {"panel_id":"beta-panel","source_id":"latency","view":"chart"},
        {"panel_id":"zeta-panel","source_id":"loss","view":"episodes"},
    ]));
    let expected_loss = json!([
        {"panel_id":"alpha-panel","source_id":"loss","view":"timeline"},
        {"panel_id":"zeta-panel","source_id":"loss","view":"episodes"},
    ]);
    let by_source = output(&dispatch(&tx, journal.cause, "src", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(by_source["mounted_panels"], expected_loss);
    let by_seq = output(&dispatch(&tx, journal.cause, "seq", "glyph_summarize", &json!({"fact_seq": fact}).to_string())?)?;
    assert_eq!(by_seq["mounted_panels"], expected_loss);

    tx.execute("DELETE FROM side_panels_v1 WHERE run=?1 AND panel_id='alpha-panel'", [RUN])?;
    let after_retire = output(&dispatch(&tx, journal.cause, "after", "glyph_summarize", r#"{"source":"loss"}"#)?)?;
    assert_eq!(after_retire["mounted_panels"], json!([{"panel_id":"zeta-panel","source_id":"loss","view":"episodes"}]));

    for i in 0..=SIDE_PANELS_LIVE_MAX {
        let spec = json!({"view": "episodes", "stale_after_ms": 30_000}).to_string();
        tx.execute(
            "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq) VALUES(?,?,?,?,?,NULL)",
            params![RUN, format!("cap-{i:02}"), "loss", "loss", spec],
        )?;
    }
    let capped = output(&dispatch(&tx, journal.cause, "cap", "glyph_summarize", "{}")?)?;
    assert_eq!(capped["mounted_panels"].as_array().map(Vec::len), Some(SIDE_PANELS_LIVE_MAX));
    Ok(())
}

#[test]
fn bridge_discovery_is_run_scoped_and_hides_endpoints() -> Result<()> {
    let mut journal = journal("streams", GRANTED)?;
    let tx = journal.db.transaction()?;
    for (run, name) in [(RUN,"command-0123456789ab"),("other","elsewhere")] {
        tx.execute("INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state)
                    VALUES(?,?,'private-path',5000,300000,?,'following')", params![run,name,journal.cause])?;
    }
    let list = output(&dispatch(&tx,journal.cause,"list","glyph_summarize","{}")?)?.to_string();
    assert!(list.contains("command-0123456789ab") && !list.contains("elsewhere") && !list.contains("private-path"));
    let res = output(&dispatch(&tx,journal.cause,"lookup","glyph_summarize",r#"{"source":"command-0123456789ab"}"#)?)?;
    assert_eq!(res["status"], "stream");
    assert!(!res.to_string().contains("private-path"));
    Ok(())
}

#[test]
fn glyph_summarize_exposes_only_matching_owner_views_before_mount() -> Result<()> {
    use engine_core::view_state::{Change, Manage};

    let mut journal = journal("owner-view-discovery", GRANTED)?;
    let mut changes = Vec::<Change>::new();
    for source in ["supply", "demand"] {
        let registration = json!({"source":source,"plugin":"rex","views":["chart"]});
        journal.db.execute(
            "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
            params![RUN, source, registration.to_string(), journal.cause],
        )?;
        changes.push(serde_json::from_value(json!({
            "change":"mount",
            "mount":{"id":format!("owner-{source}"),"source_id":source,"view_id":"chart",
                     "slot":"right.bottom","density":"full","emits":null,"consumes":null}
        }))?);
    }
    crate::surface::view::manage(&mut journal.db, RUN, &Manage::Apply { expected_revision: 0, changes })?;
    let tx = journal.db.transaction()?;
    let fact = crate::journal::append_test_fact(
        &tx, RUN, "source.fact", journal.cause, json!({"source":"supply","kind":"measurement","payload":{}}),
    )?;
    let expected = json!([{"panel_id":"owner-supply","view":"chart"}]);
    for (call, args) in [("by-source", json!({"source":"supply"})), ("by-fact", json!({"fact_seq":fact}))] {
        let result = output(&dispatch(&tx, journal.cause, call, "glyph_summarize", &args.to_string())?)?;
        assert_eq!(result["owner_mounts"], expected);
        assert!(result.get("mounted_panels").is_none());
    }
    assert_eq!(crate::surface::view::load(&tx, RUN)?.revision, 1);
    Ok(())
}

/// q6149c19 04B: the retained value was past its validity and the tool said nothing about it.
#[test]
fn glyph_summarize_says_a_retained_value_is_stale_and_since_when() -> Result<()> {
    const EXPIRED_MS: i64 = 1_766_283_845_250;
    const FAR_FUTURE_MS: i64 = 4_102_444_800_000;
    let mut journal = journal("retained", GRANTED)?;
    let tx = journal.db.transaction()?;
    let reading = |tx: &Transaction, value: i64, until: i64| -> Result<i64> {
        let measurement = json!({"project":"evals","value":value,"source_cursor":value,
                                 "source_time_ms":EXPIRED_MS - 15_000,"valid_until_ms":until});
        let seq = crate::journal::append_test_fact(tx, RUN, "source.fact", journal.cause,
            json!({"source":"queue","kind":"state","payload":{"measurement":measurement}}))?;
        tx.execute(
            "INSERT INTO surface_measurement_heads(run,source,seq) VALUES(?1,'queue',?2)
             ON CONFLICT(run,source) DO UPDATE SET seq=excluded.seq",
            params![RUN, seq],
        )?;
        Ok(seq)
    };
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,'queue',?,?)",
        params![RUN, r#"{"source":"queue","plugin":"rex"}"#, journal.cause],
    )?;
    let ask = |tx: &Transaction, call: &str, args: &serde_json::Value| -> Result<serde_json::Value> {
        output(&dispatch(tx, journal.cause, call, "glyph_summarize", &args.to_string())?)
    };
    let unmeasured = ask(&tx, "none", &json!({"source":"queue"}))?;
    assert!(unmeasured.get("measurement").is_none());

    let expired = reading(&tx, 7, EXPIRED_MS)?;
    let by_source = ask(&tx, "s1", &json!({"source":"queue"}))?["measurement"].clone();
    let by_fact = ask(&tx, "f1", &json!({"fact_seq":expired}))?["measurement"].clone();
    let listed = ask(&tx, "l1", &json!({}))?["sources"][0]["measurement"].clone();
    for told in [&by_source, &by_fact, &listed] {
        assert_eq!(told["journal_seq"], json!(expired));
        assert_eq!(told["value"], json!(7));
        assert_eq!(told["freshness"], "stale", "{told}");
        assert_eq!(told["stale_since"], "2025-12-21T02:24:05.250Z", "{told}");
        assert!(told["observed_at"].as_str().is_some_and(|at| at > "2026"), "{told}");
    }

    // A newer reading inside its validity is never called stale, nor fresh: no connection is known.
    let current = reading(&tx, 5, FAR_FUTURE_MS)?;
    let told = ask(&tx, "s2", &json!({"source":"queue"}))?["measurement"].clone();
    assert_eq!((&told["journal_seq"], &told["freshness"]), (&json!(current), &json!("unknown")));
    assert!(told.get("stale_since").is_none(), "{told}");
    // A citation of the older fact still names the current reading.
    assert_eq!(ask(&tx, "f2", &json!({"fact_seq":expired}))?["measurement"]["journal_seq"], json!(current));

    // A stalled producer's reading is stale from its badge, inside its validity too.
    tx.execute(
        "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq) VALUES(?,'p','visualizer','queue','{}',?)",
        params![RUN, current],
    )?;
    let badge = crate::journal::append_test_fact(&tx, RUN, "panel.stale", current, json!({"panel_id":"p","source":"queue"}))?;
    let badged_at: String = tx.query_row("SELECT at FROM event_time WHERE run=? AND seq=?", params![RUN, badge], |row| row.get(0))?;
    let told = ask(&tx, "s3", &json!({"source":"queue"}))?["measurement"].clone();
    assert_eq!((&told["freshness"], &told["stale_since"]), (&json!("stale"), &json!(badged_at)));
    Ok(())
}
