//! SYN-6714: grade_record's typed validation, its journal fact shape, and Core's guide contract.
use super::*;
use anyhow::{Context, ensure};
use engine_core::lifecycle::OperationId;
use rusqlite::{Connection, params};

const RUN: &str = "grade-record";
const CORE_DOC: &str = include_str!("../agents/core.md");

fn measurement() -> Measurement {
    Measurement {
        metric: "bench_ns_per_op".into(),
        value: 1840.5,
        higher_is_better: false,
        seeds: vec!["1".into(), "2".into(), "3".into()],
        candidate: "baseline".into(),
        job: "a".repeat(64),
    }
}

#[test]
fn valid_measurement_passes_and_each_bad_field_is_named() {
    assert_eq!(validate(&measurement()), Ok(()));
    let cases: [(fn(&mut Measurement), &str, &str); 6] = [
        (|m| m.value = f64::NAN, "grade_record_value_not_finite", "value"),
        (|m| m.value = f64::INFINITY, "grade_record_value_not_finite", "value"),
        (|m| m.seeds.clear(), "grade_record_seeds_invalid", "seeds"),
        (|m| m.seeds.push(" ".into()), "grade_record_text_invalid", "seeds"),
        (|m| m.metric = "x".repeat(TEXT_MAX + 1), "grade_record_text_invalid", "metric"),
        (|m| m.job = "a\nb".into(), "grade_record_text_invalid", "job"),
    ];
    for (mutate, code, field) in cases {
        let mut bad = measurement();
        mutate(&mut bad);
        assert_eq!(validate(&bad), Err(Invalid { code, field }));
    }
}

#[test]
fn schema_matches_the_typed_arguments() -> Result<()> {
    let schema: serde_json::Value = serde_json::from_str(SCHEMA)?;
    let required: Vec<&str> =
        schema["required"].as_array().context("required")?.iter().filter_map(|v| v.as_str()).collect();
    assert_eq!(required, ["metric", "value", "higher_is_better", "seeds", "candidate", "job"]);
    let round: Measurement = serde_json::from_value(serde_json::to_value(measurement())?)?;
    assert_eq!(round, measurement());
    assert!(serde_json::from_str::<Measurement>(r#"{"metric":"m","value":1,"higher_is_better":true,"seeds":["1"],"candidate":"c","job":"j","extra":1}"#).is_err());
    Ok(())
}

fn started(dir: &std::path::Path) -> Result<Connection> {
    let mut db = crate::journal::open(dir)?;
    let request = serde_json::from_value(json!({
        "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": {"op": "start"}
    }))?;
    let tx = db.transaction()?;
    crate::journal::append_request(&tx, request)?;
    tx.commit()?;
    Ok(db)
}

#[test]
fn record_appends_one_measurement_fact_with_the_argument_payload() -> Result<()> {
    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("sc-grade-record-{}-{nonce}", std::process::id()));
    std::fs::create_dir(&dir)?;
    let mut db = started(&dir)?;
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let step = StepContext { run: RUN, identity: "j/grade-record/t", step: 1, turn: "t", actor: "core", cause };
    let arguments = serde_json::to_string(&measurement())?;
    let check_refusal = |expected| -> Result<()> {
        let refusal = record(&tx, &step, &arguments)?;
        let ToolDispatch::RefusedWith { refusal, .. } = refusal else {
            anyhow::bail!("unverified job did not refuse");
        };
        ensure!(refusal.code == "grade_record_job_unverified" && refusal.cause == expected);
        Ok(())
    };
    check_refusal("no_job")?;
    let operation = OperationId(measurement().job);
    let glyph = crate::research_actions::mounted_glyph_path(&dir, &operation)?;
    std::fs::create_dir_all(glyph.join("producers"))?;
    let root = glyph.parent().context("job root")?;
    crate::glyph_bridge::register_op::follow_launched(
        &tx, RUN, &crate::command_run::stream_id(&operation), &glyph,
        engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
    )?;
    std::fs::write(
        root.join("job.json"),
        json!({"schema":"synth-code.command-job.v1","operation":operation.0,"writes":[]}).to_string(),
    )?;
    check_refusal("job_exit_unavailable")?;
    let exit = root.join("exit.json");
    std::fs::write(&exit, r#"{"ending":"exited","status":3,"code":null,"duration_ms":9}"#)?;
    check_refusal("job_did_not_succeed")?;
    std::fs::write(&exit, r#"{"ending":"exited","status":0,"code":null,"duration_ms":9}"#)?;
    let ToolDispatch::Completed { .. } = record(&tx, &step, &arguments)? else {
        anyhow::bail!("a valid measurement is recorded");
    };
    let bad = record(&tx, &step, r#"{"metric":"m","value":1,"higher_is_better":true,"seeds":[],"candidate":"c","job":"j"}"#)?;
    ensure!(matches!(bad, ToolDispatch::RefusedWith { .. }), "an empty seed set is refused");
    tx.commit()?;
    let payload: String = db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind='source.fact' AND json_extract(payload,'$.kind')=?2",
        params![RUN, native::MEASUREMENT_GRADE],
        |r| r.get(0),
    )?;
    let fact: serde_json::Value = serde_json::from_str(&payload)?;
    let text = fact.to_string();
    for key in ["bench_ns_per_op", "1840.5", "higher_is_better", "baseline"] {
        ensure!(text.contains(key), "the fact carries {key}: {text}");
    }
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn core_guide_measures_with_command_run_and_records_grades() {
    for needle in ["`command_run`", "`command_result`", "`grade_record`", "baseline", "same seeds", "`restore_sha256`",
        "before-and-after table", "When `command_run` is unavailable",
        "exact commands and working directory in one shell code block", "Report results only after measurement."] {
        assert!(CORE_DOC.contains(needle), "agents/core.md names {needle}");
    }
    assert!(CORE_DOC.contains("Probes are for\n     watching, not running"), "probes are not for builds or measurements");
    assert!(crate::command_run::DESCRIPTION.contains("Example"), "command_run carries a short example");
    assert!(crate::command_run::DESCRIPTION.contains("grade_record"));
}

#[test]
fn grade_record_is_offered_to_core() -> Result<()> {
    let tools = crate::research_actions::definitions()?;
    ensure!(tools.iter().filter(|tool| tool.name == TOOL).count() == 1, "grade_record is in Core's definitions");
    Ok(())
}

#[test]
fn progress_tracks_distinct_matched_edits_and_preserves_old_receipts() -> Result<()> {
    let db = Connection::open_in_memory()?;
    let tx = db.unchecked_transaction()?;
    tx.execute_batch("CREATE TABLE native_domain_events(run,seq,kind,payload)")?;
    let add = |seq: i64, name: &str, value: f64, higher: bool, seed: &str| -> Result<()> {
        let payload = json!({"metric":"m","higher_is_better":higher,"seeds":[seed],
                             "candidate":name,"value":value});
        tx.execute("INSERT INTO native_domain_events VALUES(?,?,?,?)",
                   params![RUN,seq,native::MEASUREMENT_GRADE,payload.to_string()])?;
        Ok(())
    };
    add(1,"baseline",5.,false,"a")?;
    for i in 2..=9 {
        add(i,&format!("c{i}"),if i%2==0 {5.} else {7.},false,"a")?;
    }
    add(10,"c2",5.,false,"a")?;
    add(11,"other",0.,false,"b")?;
    add(12,"high",50.,true,"a")?;
    let progress = experiment_progress(&tx,RUN,10)?;
    ensure!(progress["best"]["candidate"]=="baseline" && progress["edits_without_gain"]==8);
    ensure!(progress["ties_since_best"]==4 && progress["next"].as_str().is_some_and(|s|s.contains("different")));
    add(13,"better",3.,false,"a")?;
    ensure!(experiment_progress(&tx,RUN,13)?["edits_without_gain"]==0);
    ensure!(experiment_progress(&tx,RUN,10)?==progress);
    // The same metric on another seed set must not read as the same series.
    ensure!(experiment_progress(&tx,RUN,11)?["seed_set"] != progress["seed_set"]);
    add(14,"high2",45.,true,"a")?;
    ensure!(experiment_progress(&tx,RUN,14)?["best"]["value"]==50.);
    Ok(())
}
