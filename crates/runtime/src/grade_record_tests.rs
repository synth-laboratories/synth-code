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
fn command_inline_and_failed_terminal_event_recover_grades_once() -> Result<()> {
    use sha2::{Digest, Sha256};
    let dir = std::env::temp_dir().join(format!("sc-inline-grade-{}", std::process::id()));
    std::fs::create_dir(&dir)?;
    let mut db = started(&dir)?;
    let tx = db.transaction()?;
    let cause = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let operation = OperationId(measurement().job);
    let glyph = crate::research_actions::mounted_glyph_path(&dir, &operation)?;
    std::fs::create_dir_all(glyph.join("producers"))?;
    let root = glyph.parent().context("job root")?;
    crate::glyph_bridge::register_op::follow_launched(
        &tx, RUN, &crate::command_run::stream_id(&operation), &glyph,
        engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
    )?;
    std::fs::write(root.join("job.json"),
        json!({"schema":"synth-code.command-job.v1","operation":operation.0,"writes":[]}).to_string())?;
    let receipt = serde_json::value::to_raw_value(&json!({"job":operation.0,"status":"started"}))?;
    let read = || -> Result<serde_json::Value> {
        let output = crate::command_result::inline(&tx, RUN, cause, &receipt)?;
        Ok(serde_json::from_str::<serde_json::Value>(&output)?["output"].clone())
    };
    ensure!(read()?["result"].is_null());
    let mut grade = measurement();
    grade.job.clear();
    let bytes = serde_json::to_vec(&json!({"run":RUN,"measurement":grade}))?;
    let key = format!("{:x}", Sha256::digest(&bytes));
    std::fs::write(root.join("stdout.log"), format!("TOKEN=secret\nsynth-grade-v1 {key}\n"))?;
    let exit = root.join("exit.json");
    std::fs::write(&exit, r#"{"ending":"exited","status":0,"duration_ms":10}"#)?;
    let output = read()?;
    ensure!(output["result"]["grades"].is_null());
    ensure!(!output.to_string().contains("secret"));
    let store = dir.join("command-grades");
    std::fs::create_dir(&store)?;
    std::fs::write(store.join(&key), b"tampered")?;
    ensure!(read()?["result"]["grades"].is_null());
    std::fs::write(store.join(&key), bytes)?;
    ensure!(evaluated(&tx, "another", &key)?.is_none());
    std::fs::write(&exit, r#"{"ending":"exited","status":1,"duration_ms":10}"#)?;
    ensure!(read()?["result"]["grades"].is_null());
    std::fs::write(&exit, r#"{"ending":"exited","status":0,"duration_ms":10}"#)?;
    let output = read()?;
    ensure!(output["result"]["grades"][0]["recorded"] == true, "{output}");
    ensure!(read()? == output);
    // Summary-only scripts can hide the evaluator's stdout. A private reference
    // channel preserves all grades, without duplicating a replayed reference.
    std::fs::create_dir_all(root.join("tmp"))?;
    grade.candidate = "revision".into();
    let bytes = serde_json::to_vec(&json!({"run":RUN,"measurement":grade}))?;
    let second = format!("{:x}", Sha256::digest(&bytes));
    std::fs::write(store.join(&second), bytes)?;
    grade.candidate = "another-revision".into();
    let bytes = serde_json::to_vec(&json!({"run":RUN,"measurement":grade}))?;
    let third = format!("{:x}", Sha256::digest(&bytes));
    std::fs::write(store.join(&third), bytes)?;
    std::fs::write(root.join("stdout.log"), "summary only\n")?;
    std::fs::write(root.join("tmp/grade-refs"),
        format!("synth-grade-v1 {key}\nsynth-grade-v1 {second}\nsynth-grade-v1 {third}\nsynth-grade-v1 {key}\n"))?;
    std::fs::write(&exit, r#"{"ending":"cancelled","duration_ms":10}"#)?;
    ensure!(read()?["result"]["grades"].is_null());
    std::fs::write(&exit, r#"{"ending":"exited","status":1,"duration_ms":10}"#)?;
    std::fs::write(root.join("stderr.log"), "Error: JavaScript cell failed after evaluation\n")?;
    let run_id = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";
    let row = json!({
        "schema":"synth.trace-stream-event.v2", "run_id":run_id, "producer_id":"p",
        "epoch":"e", "seq":1, "kind":"command:progress", "subject":run_id,
        "body":{"closed_by":"worker","exit_status":1,"duration_ms":10,"lifecycle":"failed"}
    });
    let mut repeated = row.clone();
    repeated["seq"] = json!(2);
    std::fs::write(glyph.join("producers/p.ndjson"), format!("{row}\n{repeated}\n"))?;
    crate::glyph_bridge::pass(&tx, 100)?;
    crate::glyph_bridge::pass(&tx, 200)?;
    let during_wake: i64 = tx.query_row("SELECT count(*) FROM native_domain_events WHERE run=? AND kind=?",
        params![RUN,native::MEASUREMENT_GRADE], |row| row.get(0))?;
    ensure!(during_wake == 3);
    let wake = |source: serde_json::Value| -> Result<Option<serde_json::Value>> {
        let payload = json!({"trigger":{"monitor":{"monitor":{"source":source}}}});
        crate::command_result::resume_context(&tx, RUN, &payload.to_string())
    };
    let stream = crate::command_run::stream_id(&operation);
    ensure!(wake(json!({"type":"timer","stream":stream}))?.is_none());
    ensure!(wake(json!({"type":"glyph","stream":"other-stream"}))?.is_none());
    let source = json!({"type":"glyph","stream":stream});
    let summary = wake(source.clone())?.context("command wake")?;
    ensure!(summary["state"] == "failed" && summary["already_read"] == false);
    ensure!(summary["latest_run_progress"]["distinct_edits"] == 2);
    ensure!(summary["job_grade_seq"].is_i64());
    ensure!(summary["job_grade_seq"] == summary["latest_run_progress"]["through_seq"]);
    ensure!(wake(source)? == Some(summary));
    let batch = read()?;
    ensure!(batch["result"]["state"] == "failed");
    ensure!(batch["result"]["exit_status"] == 1);
    ensure!(batch["result"]["experiment_progress"]["distinct_edits"] == 2, "{batch}");
    ensure!(batch["result"]["grades"].as_array().context("recovered grades")?.len() == 3);
    ensure!(batch["result"]["grades"][1]["candidate"] == "revision");
    ensure!(batch["result"]["grades"][2]["candidate"] == "another-revision");
    ensure!(read()? == batch);
    let count: i64 = tx.query_row("SELECT count(*) FROM native_domain_events WHERE run=? AND kind=?",
        params![RUN,native::MEASUREMENT_GRADE], |row| row.get(0))?;
    ensure!(count == 3);
    std::fs::write(&exit, r#"{"ending":"exited","status":0,"duration_ms":10}"#)?;
    // A full batch still fits when the helper prepends a verified baseline.
    let mut refs = String::new();
    for index in 0..17 {
        grade.candidate = format!("candidate-{index}");
        let bytes = serde_json::to_vec(&json!({"run":RUN,"measurement":grade}))?;
        let digest = format!("{:x}", Sha256::digest(&bytes));
        std::fs::write(store.join(&digest), bytes)?;
        refs.push_str(&format!("synth-grade-v1 {digest}\n"));
    }
    std::fs::write(root.join("tmp/grade-refs"), format!("synth-grade-v1 {key}\n{refs}"))?;
    let full = read()?;
    let rows = full["result"]["grades"].as_array().context("batch grades")?;
    ensure!(rows.len() == 17 && rows[0]["candidate"] == "baseline");
    ensure!(rows[16]["candidate"] == "candidate-15");
    ensure!(read()? == full);
    std::fs::write(root.join("tmp/grade-refs"), refs)?;
    ensure!(read()?["result"]["grades"].as_array().context("candidate cap")?.len() == 16);
    drop(tx);
    drop(db);
    std::fs::remove_dir_all(dir)?;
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
    add(14,"high2",45.,true,"a")?;
    ensure!(experiment_progress(&tx,RUN,14)?["best"]["value"]==50.);
    Ok(())
}
