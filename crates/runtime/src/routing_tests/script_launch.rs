//! lane:scriptlaunch (SYN-6629): Core proposes `script_launch`, the owner approves, the settle
//! registers the launch's own Glyph stream, Core creates `finished`/`failed` monitors on it, the
//! script's (or the worker's) rows arrive, the monitor fires and Core's woken turn is queued.
//!
//! The Glyph rows are producer files the real launcher and worker wrote (`script_launch.py`,
//! `script_supervisor.py`): `complete` (the script closed its own `OptimizerRun`) and `failed`
//! (an import error; the worker wrote the `failed` lifecycle). The settle hook runs by direct
//! call with the receipt delivery returns, as `routing_tests/advisor.rs` does for evaluations.
use super::{initialize, request};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry};
use crate::wakes::{self, Pass};
use anyhow::{Context, Result};
use engine_core::lifecycle::OperationId;
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

const RUN: &str = "routing";
const TURN: &str = "core-1";
const COMPLETE: &str = include_str!("../glyph_bridge/fixtures/script-launch-complete.ndjson");
const FAILED: &str = include_str!("../glyph_bridge/fixtures/script-launch-failed.ndjson");
const SCRIPT: &str = "print('optimize')\n";
/// A script that opened its run and measured, then ran past a 1 s timeout: its own producer
/// plus the worker's `in_doubt` producer on the same run, in the real directory layout.
const TIMEOUT: [(&str, &str); 2] = [
    ("producers/c517af9c-cbd0-5590-a490-af2c52270814/5480ddc4-339f-434f-8f49-1590de108a92.ndjson", include_str!("../glyph_bridge/fixtures/script-launch-timeout/producers/c517af9c-cbd0-5590-a490-af2c52270814/5480ddc4-339f-434f-8f49-1590de108a92.ndjson")),
    ("producers/dad5f593-ebf2-40ce-ad25-55241ef1aa67/ea1a40bd-999c-4c11-9842-d0cb87fb9509.ndjson", include_str!("../glyph_bridge/fixtures/script-launch-timeout/producers/dad5f593-ebf2-40ce-ad25-55241ef1aa67/ea1a40bd-999c-4c11-9842-d0cb87fb9509.ndjson")),
];
/// The rows and output of a real `tests/script_launch_dspy_offline.py` run: the worker's
/// `preparing_env` snapshot (packages ["dspy==3.5.0"]) on its own producer, then the DSPy
/// compile's `CompilationTrace` rows on the launched run, and the script's `result.json`.
const PACKAGES_RUN: &str = "61657fbf-2803-5b4b-8f29-8f81d8abb124";
const PACKAGES: [(&str, &str); 2] = [
    ("producers/ca0e8b51-d033-5966-bb9f-a0342c8f3108/d41b42a4-0f50-4edc-bd04-a5a714e0585c.ndjson", include_str!("../glyph_bridge/fixtures/script-launch-packages/producers/ca0e8b51-d033-5966-bb9f-a0342c8f3108/d41b42a4-0f50-4edc-bd04-a5a714e0585c.ndjson")),
    ("producers/e7797ee0-3574-4e05-ac3d-26f408edd245/8840c973-10e3-48a7-b4d2-f407120348cc.ndjson", include_str!("../glyph_bridge/fixtures/script-launch-packages/producers/e7797ee0-3574-4e05-ac3d-26f408edd245/8840c973-10e3-48a7-b4d2-f407120348cc.ndjson")),
];
const PACKAGES_RESULT: &str = include_str!("../glyph_bridge/fixtures/script-launch-packages/result.json");

fn configured(db: Connection, workspace: &Path) -> Result<Connection> {
    let mut db = initialize(db)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    let tx = db.transaction()?;
    tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [workspace.to_str().context("utf8")?])?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, TURN, cause])?;
    tx.commit()?;
    Ok(db)
}

fn scratch(tag: &str) -> Result<PathBuf> {
    let dir = std::env::temp_dir().join(format!("sc-script-launch-{tag}-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(dir.join("workspace"))?;
    Ok(std::fs::canonicalize(&dir)?)
}

fn step(cause: i64) -> StepContext<'static> {
    StepContext { run: RUN, identity: "routing/core-1", step: 0, turn: TURN, actor: "core", cause }
}

fn dispatch(db: &mut Connection, id: &str, name: &str, arguments: &Value) -> Result<ToolDispatch> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let arguments = arguments.to_string();
    let dispatched = ToolRegistry::for_edition().dispatch(&tx, &step(cause), &ToolCall { call_id: id, name, arguments: &arguments })?;
    tx.commit()?;
    Ok(dispatched)
}

fn pass(db: &mut Connection, observed_ms: i64) -> Result<Pass> {
    let tx = db.transaction()?;
    let pass = wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn launch_args(credentials: Value) -> Value {
    json!({"name": "demo", "script": "opt.py", "script_sha256": format!("{:x}", Sha256::digest(SCRIPT)),
           "inputs": [], "timeout_seconds": 60, "network": false, "credentials": credentials, "packages": []})
}

/// Propose, approve and settle one launch with the receipt delivery returns; the stream it names.
fn launched(db: &mut Connection, state: &Path, call: &str, operation: &OperationId) -> Result<String> {
    let ToolDispatch::AwaitingApproval { effect_id, digest } = dispatch(db, call, "script_launch", &launch_args(json!([])))? else {
        anyhow::bail!("script_launch did not propose");
    };
    let glyph = crate::research_actions::mounted_glyph_path(state, operation)?;
    std::fs::create_dir_all(glyph.join("producers"))?;
    let stream = crate::script_launch::stream_id("demo", operation);
    let receipt = json!({"effect": effect_id, "status": "started", "job": operation.0, "stream": stream,
        "window_ms": engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS, "run_id": "00000000-0000-5000-8000-000000000000"});
    let tx = db.transaction()?;
    crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
    let output = serde_json::value::to_raw_value(&receipt)?;
    crate::script_launch::record_launch(&tx, RUN, &effect_id, operation, &output)?;
    // A settle replayed on the lookup path re-follows the same endpoint without a refusal.
    crate::script_launch::record_launch(&tx, RUN, &effect_id, operation, &output)?;
    tx.commit()?;
    Ok(stream)
}

fn monitor(db: &mut Connection, call: &str, stream: &str, condition: &str) -> Result<String> {
    let id = format!("{stream}-{condition}");
    let args = json!({"id": id, "spec": {
        "source": {"type": "glyph", "stream": stream}, "condition": {"type": condition},
        "every": {"type": "on_commit"}, "debounce_ms": 0, "cooldown_ms": 0,
        "on_fire": {"badge": {"type": "none"}}, "expires": {"type": "after_fire"}, "retention": "run_scoped"}});
    let output: Value = serde_json::from_str(&dispatch(db, call, "monitor_create", &args)?.settled_output().context("settled")?)?;
    assert_eq!(output["output"]["status"], "applied", "{output}");
    Ok(id)
}

fn write_rows(state: &Path, operation: &OperationId, rows: &str) -> Result<()> {
    let producer = crate::research_actions::mounted_glyph_path(state, operation)?.join("producers/p");
    std::fs::create_dir_all(&producer)?;
    std::fs::write(producer.join("e.ndjson"), rows)?;
    Ok(())
}

fn rejected(db: &mut Connection, stream: &str, at: i64) -> Result<u64> {
    let tx = db.transaction()?;
    let observed = crate::glyph_bridge::observe(&tx, RUN, stream, u64::try_from(at)?)?
        .map_err(|refused| anyhow::anyhow!("{refused:?}"))?;
    Ok(observed.counts.get("rejected").copied().unwrap_or(0))
}

#[test]
fn script_launch_settles_started_and_wakes_core_on_finished_and_failed() -> Result<()> {
    const TEST: &str =
        "journal::routing_tests::script_launch::script_launch_settles_started_and_wakes_core_on_finished_and_failed";
    // A claim reserves a provider turn; run in a child whose provider interpreter is this binary.
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_none() {
        let output = std::process::Command::new(std::env::current_exe()?)
            .current_dir(env!("CARGO_MANIFEST_DIR"))
            .args(["--exact", TEST])
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .output()?;
        let stdout = String::from_utf8_lossy(&output.stdout);
        anyhow::ensure!(output.status.success(), "script launch wake test failed: {stdout}");
        anyhow::ensure!(stdout.contains("1 passed"), "the child ran no test: {stdout}");
        return Ok(());
    }
    let dir = scratch("wake")?;
    let workspace = dir.join("workspace");
    std::fs::write(workspace.join("opt.py"), SCRIPT)?;
    let journal = dir.join("journal.sqlite");
    let complete_op = OperationId("d".repeat(64));
    let failed_op = OperationId("e".repeat(64));
    let (finished_id, failed_id) = {
        let mut db = configured(Connection::open(&journal)?, &workspace)?;
        // Core alone is offered the script tools.
        let tx = db.transaction()?;
        let core = ToolRegistry::for_edition().step_definitions(&tx, &crate::turn_steps::StepKey { run: RUN, turn: TURN, step: 0 }, "core")?;
        for name in ["script_launch", "script_result", "credential_list"] {
            assert!(crate::tool_groups::ToolGroup::Scripts.tools().contains(&name), "no group opens {name}");
            assert!(crate::research_actions::definitions()?.iter().any(|tool| tool.name == name), "missing core tool {name}");
        }
        assert!(core.iter().any(|tool| tool.name == crate::tool_groups::TOOL), "Core cannot open the script tools");
        drop(tx);

        let complete = launched(&mut db, &dir, "l1", &complete_op)?;
        let failed = launched(&mut db, &dir, "l2", &failed_op)?;
        assert_ne!(complete, failed, "each launch registers its own stream");
        let window: i64 = db.query_row("SELECT window_ms FROM glyph_sources WHERE run=? AND stream=?", [RUN, complete.as_str()], |r| r.get(0))?;
        assert_eq!(u64::try_from(window)?, engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS);
        // Item 7.6: the accepted launch stream is projected onto `surface_sources` idempotently.
        let registered_events: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind='source.registered' AND json_extract(payload,'$.source')=?",
            [RUN, complete.as_str()],
            |r| r.get(0),
        )?;
        assert_eq!(registered_events, 1, "replayed record_launch duplicated source.registered");
        let snapshot = request(&mut db, json!({"op":"source.snapshot","source":complete}))?;
        assert_eq!(snapshot["registration"]["source"], complete);
        assert_eq!(snapshot["registration"]["transport"], "journal");
        assert_eq!(snapshot["facts"]["launch"]["fact"]["payload"]["operation_id"], complete_op.0);
        assert_eq!(snapshot["facts"]["launch"]["fact"]["payload"]["run_id"], "00000000-0000-5000-8000-000000000000");
        assert_eq!(snapshot["facts"]["launch"]["fact"]["payload"]["stream"], complete);
        assert_eq!(snapshot["facts"]["launch"]["fact"]["payload"]["status"], "started");
        // Guard: the same stream on another endpoint is a typed conflict, never silently unfollowed.
        let moved = request(&mut db, json!({"op":"glyph.register","stream":complete,"path":workspace}));
        assert_eq!(moved.err().map(|error| error.to_string()).as_deref(), Some("glyph_source_path_conflict"));

        let finished_id = monitor(&mut db, "m1", &complete, "finished")?;
        let failed_id = monitor(&mut db, "m2", &failed, "failed")?;
        assert!(pass(&mut db, 1_000)?.fired.is_empty(), "a launch with no rows fired");

        write_rows(&dir, &complete_op, COMPLETE)?;
        write_rows(&dir, &failed_op, FAILED)?;
        let mut keys: Vec<(String, String)> =
            pass(&mut db, 2_000)?.fired.into_iter().map(|fire| (fire.role, fire.key)).collect();
        keys.sort();
        assert_eq!(keys, [
            ("core".to_owned(), format!("monitor:{finished_id}")),
            ("core".to_owned(), format!("monitor:{failed_id}")),
        ]);
        assert_eq!(rejected(&mut db, &complete, 2_000)?, 0, "the bridge rejected the script's rows");
        let after_rows = request(&mut db, json!({"op":"source.events","source":complete,"view_id":"glyph-job","after":0,"limit":50}))?;
        let kinds: Vec<&str> = after_rows["events"]
            .as_array()
            .context("source events array")?
            .iter()
            .filter_map(|event| event.pointer("/payload/kind").or_else(|| event.get("kind")).and_then(Value::as_str))
            .collect();
        assert!(kinds.contains(&"launch") && kinds.contains(&"event"), "expected launch binding and mirrored bridge event: {kinds:?}");
        assert_eq!(rejected(&mut db, &failed, 2_000)?, 0, "the bridge rejected the worker's rows");
        assert!(pass(&mut db, 3_000)?.fired.is_empty(), "after_fire monitors fired twice");
        // A short job can end before Core's monitor_create: the terminal rows are already
        // ingested when the monitor appears, and it still fires on the next pass.
        let late_op = OperationId("f".repeat(64));
        let late = launched(&mut db, &dir, "l3", &late_op)?;
        write_rows(&dir, &late_op, FAILED)?;
        assert!(pass(&mut db, 4_000)?.fired.is_empty(), "no monitor exists yet");
        let late_id = monitor(&mut db, "m3", &late, "failed")?;
        let late_fired: Vec<String> = pass(&mut db, 5_000)?.fired.into_iter().map(|fire| fire.key).collect();
        assert_eq!(late_fired, [format!("monitor:{late_id}")], "a monitor created after the job ended never fired");
        // Two producers on one run: the script's rows, then the worker's in_doubt after the kill.
        let killed_op = OperationId("a".repeat(64));
        let killed = launched(&mut db, &dir, "l4", &killed_op)?;
        let killed_id = monitor(&mut db, "m4", &killed, "failed")?;
        let root = crate::research_actions::mounted_glyph_path(&dir, &killed_op)?;
        for (relative, rows) in TIMEOUT {
            std::fs::create_dir_all(root.join(relative).parent().context("producer dir")?)?;
            std::fs::write(root.join(relative), rows)?;
        }
        let killed_fired: Vec<String> = pass(&mut db, 6_000)?.fired.into_iter().map(|fire| fire.key).collect();
        assert_eq!(killed_fired, [format!("monitor:{killed_id}")], "a timed-out script's in_doubt did not fire failed");
        assert_eq!(rejected(&mut db, &killed, 6_000)?, 0, "the bridge rejected the two-producer run");
        // A failed script is never finalized; its supervisor's receipt says nothing more will come.
        let state = |db: &Connection| -> Result<String> {
            Ok(db.query_row("SELECT state FROM glyph_sources WHERE run=? AND stream=?", [RUN, killed.as_str()], |r| r.get(0))?)
        };
        assert_eq!(state(&db)?, "following");
        std::fs::write(root.parent().context("effect root")?.join("exit.json"), "{}")?;
        assert!(pass(&mut db, 7_000)?.fired.is_empty(), "the receipt fired a monitor again");
        assert_eq!(state(&db)?, "ended");
        (finished_id, failed_id)
    };
    // Core's woken turns are queued: one woken input per fired monitor, and a claim dispatches
    // a core turn whose context cites the monitor that woke it.
    let mut db = initialize(Connection::open(&journal)?)?;
    let prefix = format!("{}%", wakes::WOKEN_INPUT_PREFIX);
    let queued: i64 = db.query_row("SELECT count(*) FROM input_queue WHERE run=? AND id LIKE ?", [RUN, prefix.as_str()], |r| r.get(0))?;
    assert_eq!(queued, 4, "each fired monitor queues one woken core input");
    let crate::advice::jobs::Claim::Dispatch { id, work, .. } =
        crate::input_queue::claim(&mut db)?.context("woken core input claim")?
    else {
        anyhow::bail!("woken core input did not dispatch");
    };
    assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
    assert_eq!(work.role(), "core");
    let context = serde_json::to_value(&work)?["context"].as_str().context("turn context")?.to_owned();
    assert!(context.contains(&finished_id) || context.contains(&failed_id), "{context}");
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn script_launch_refuses_typed_before_any_card() -> Result<()> {
    let dir = scratch("refuse")?;
    let workspace = dir.join("workspace");
    std::fs::write(workspace.join("opt.py"), SCRIPT)?;
    let mut db = configured(Connection::open(dir.join("journal.sqlite"))?, &workspace)?;
    let refused = |dispatched: ToolDispatch| -> Result<String> {
        let output: Value = serde_json::from_str(&dispatched.settled_output().context("settled")?)?;
        Ok(output.pointer("/refusal/code").or(output.pointer("/output/refusal/code"))
            .and_then(Value::as_str).map_or_else(|| output.to_string(), str::to_owned))
    };
    let path = launch_args(json!([{"name": "PATH", "source": {"type": "env"}}]));
    assert!(refused(dispatch(&mut db, "r1", "script_launch", &path)?)?.contains("credential_name_refused"));
    let mut flag = launch_args(json!([]));
    flag["packages"] = json!(["--index-url=https://example.invalid"]);
    assert!(refused(dispatch(&mut db, "r2", "script_launch", &flag)?)?.contains("script_arguments_invalid"));
    let mut repeated = launch_args(json!([]));
    repeated["packages"] = json!(["dspy==3.5.1", "dspy==3.5.1"]);
    assert!(refused(dispatch(&mut db, "r6", "script_launch", &repeated)?)?.contains("script_arguments_invalid"));
    let mut url = launch_args(json!([]));
    url["packages"] = json!(["dspy @ https://example.invalid/x.whl"]);
    assert!(refused(dispatch(&mut db, "r3", "script_launch", &url)?)?.contains("script_arguments_invalid"));
    let mut slow = launch_args(json!([]));
    slow["timeout_seconds"] = json!(engine_core::limits::SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX + 1);
    assert!(refused(dispatch(&mut db, "r4", "script_launch", &slow)?)?.contains("script_arguments_invalid"));
    let mut stale = launch_args(json!([]));
    stale["script_sha256"] = json!("0".repeat(64));
    assert!(refused(dispatch(&mut db, "r5", "script_launch", &stale)?)?.contains("script_input_revision_changed"));
    // A credential its source does not hold is refused before the owner sees a card.
    let unset = launch_args(json!([{"name": "ABSENT_API_KEY", "source": {"type": "env"}}]));
    let unset = dispatch(&mut db, "r7", "script_launch", &unset)?;
    let cause = unset.settled_output().context("settled")?;
    assert!(cause.contains("ABSENT_API_KEY") && cause.contains("credential_list"), "{cause}");
    assert!(refused(unset)?.contains("script_credential_missing"));
    let elsewhere = dir.join(".env.other");
    std::fs::write(&elsewhere, "UNRELATED=1\n")?;
    let wrong_file = launch_args(json!([{"name": "ABSENT_API_KEY", "source": {"type": "dotenv", "path": elsewhere}}]));
    assert!(refused(dispatch(&mut db, "r8", "script_launch", &wrong_file)?)?.contains("script_credential_missing"));
    let proposals: i64 = db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='effect.proposed'", [RUN], |r| r.get(0))?;
    assert_eq!(proposals, 0, "a refused launch proposed a card");

    // credential_list returns names only; a sentinel value never reaches the reply.
    let value = format!("sentinel-{}", std::process::id());
    let dotenv = dir.join(".env.test");
    std::fs::write(&dotenv, format!("SCRIPT_TEST_API_KEY=\"{value}\"\nexport OTHER_TOKEN={value}\n"))?;
    let listed = dispatch(&mut db, "c1", "credential_list", &json!({"dotenv_paths": [dotenv]}))?;
    let listed = listed.settled_output().context("settled")?;
    assert!(!listed.contains(&value), "{listed}");
    assert!(listed.contains("SCRIPT_TEST_API_KEY") && listed.contains("OTHER_TOKEN"), "{listed}");
    // With no paths, the workspace root's `.env*` files are found: core has no directory listing.
    // A symlinked or nested `.env` is not followed.
    let project = workspace.join(".env");
    std::fs::write(&project, format!("PROJECT_API_KEY={value}\n"))?;
    std::fs::create_dir_all(workspace.join("sub"))?;
    std::fs::write(workspace.join("sub/.env"), format!("NESTED_API_KEY={value}\n"))?;
    std::os::unix::fs::symlink(&dotenv, workspace.join(".env.linked"))?;
    let found = dispatch(&mut db, "c2", "credential_list", &json!({}))?;
    let found = found.settled_output().context("settled")?;
    assert!(!found.contains(&value), "{found}");
    assert!(found.contains("PROJECT_API_KEY") && found.contains(r#""workspace":true"#), "{found}");
    assert!(!found.contains("NESTED_API_KEY") && !found.contains(".env.linked"), "{found}");
    // A proposal shows presence, never the value.
    let mut present = launch_args(json!([{"name": "SCRIPT_TEST_API_KEY", "source": {"type": "dotenv", "path": dotenv}}]));
    // Package pins are admitted (the worker installs them); the card pins them.
    present["packages"] = json!(["dspy==3.5.1"]);
    let ToolDispatch::AwaitingApproval { .. } = dispatch(&mut db, "p1", "script_launch", &present)? else {
        anyhow::bail!("script_launch with credentials did not propose");
    };
    let body: String = db.query_row(
        "SELECT body FROM effects WHERE run=? AND body LIKE '%SCRIPT_TEST_API_KEY%'", [RUN], |r| r.get(0))?;
    let body: Value = serde_json::from_str(&body)?;
    assert_eq!(body["presence"], json!({"SCRIPT_TEST_API_KEY": "present"}));
    drop(db);
    for file in ["journal.sqlite", "journal.sqlite-wal"] {
        let bytes = std::fs::read(dir.join(file)).unwrap_or_default();
        assert!(!bytes.windows(value.len()).any(|w| w == value.as_bytes()), "a credential value reached {file}");
    }
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Write the launcher's record and the worker's files for one launch, as `script_launch.py` does.
fn job_files(state: &Path, operation: &OperationId, stream: &str, credentials: &Value) -> Result<PathBuf> {
    let fixture_run = "093b4eb4-5519-57e1-8443-5dd7b85b072b";
    job_files_for(state, operation, stream, credentials, fixture_run)
}

fn job_files_for(state: &Path, operation: &OperationId, stream: &str, credentials: &Value, run: &str) -> Result<PathBuf> {
    let root = state.join("research-effects").join(&operation.0);
    std::fs::create_dir_all(root.join("output/nested"))?;
    std::fs::write(root.join("job.json"), json!({
        "schema": "synth-code.script-job.v2", "operation": operation.0, "stream": stream,
        "run_id": run, "credentials": credentials,
        "packages": ["dspy==3.5.0"], "argv": []}).to_string())?;
    Ok(root)
}

#[test]
fn script_result_reads_lifecycle_measurements_tails_and_outputs_redacted() -> Result<()> {
    let dir = scratch("result")?;
    let workspace = dir.join("workspace");
    std::fs::write(workspace.join("opt.py"), SCRIPT)?;
    let mut db = configured(Connection::open(dir.join("journal.sqlite"))?, &workspace)?;
    let reply = |db: &mut Connection, call: &str, stream: &str| -> Result<Value> {
        let settled = dispatch(db, call, "script_result", &json!({"stream": stream}))?.settled_output().context("settled")?;
        Ok(serde_json::from_str(&settled)?)
    };
    // An unregistered stream is a typed refusal, never a path lookup.
    let unknown = reply(&mut db, "u1", "demo-000000000000")?;
    assert_eq!(unknown.pointer("/refusal/code").or(unknown.pointer("/output/refusal/code")),
               Some(&json!("script_result_unknown_stream")), "{unknown}");

    let value = format!("sentinel-{}-result", std::process::id());
    let dotenv = dir.join(".env.result");
    std::fs::write(&dotenv, format!("SCRIPT_TEST_API_KEY=\"{value}\"\n"))?;
    let operation = OperationId("b".repeat(64));
    let stream = launched(&mut db, &dir, "l1", &operation)?;
    let root = job_files(&dir, &operation, &stream,
        &json!([{"name": "SCRIPT_TEST_API_KEY", "source": {"type": "dotenv", "path": dotenv}}]))?;
    std::fs::write(root.join("stdout.log"), format!("{}compiled with {value}\nbest 0.75\n", "x".repeat(8_000)))?;
    std::fs::write(root.join("stderr.log"), "")?;
    std::fs::write(root.join("output/nested/result.json"), format!("{{\"score\": 0.75, \"key\": \"{value}\"}}"))?;
    std::fs::write(root.join("output/weights.bin"), [0_u8, 159, 146, 150])?;
    // A symlink the script planted is never followed: the daemon reads only the output tree.
    std::fs::write(dir.join("host-only.txt"), "host file")?;
    std::os::unix::fs::symlink(dir.join("host-only.txt"), root.join("output/nested/link.txt"))?;
    // Running: no exit record yet, the rows so far.
    let running = reply(&mut db, "r1", &stream)?;
    let running = &running["output"];
    assert_eq!(running["state"], "running", "{running}");
    assert_eq!(running["run"]["lifecycle"], Value::Null, "{running}");

    write_rows(&dir, &operation, COMPLETE)?;
    std::fs::write(root.join("exit.json"), r#"{"ending": "exited", "status": 0, "closed": null}"#)?;
    let ended = reply(&mut db, "r2", &stream)?;
    let text = ended.to_string();
    assert!(!text.contains(&value), "a credential value reached the reply: {text}");
    let ended = &ended["output"];
    assert_eq!(ended["state"], "ended", "{ended}");
    assert_eq!(ended["run"]["lifecycle"], "completed");
    assert_eq!(ended["run"]["finalized"], true);
    assert_eq!(ended["run"]["measurements"], json!({"score": 0.75}));
    assert_eq!(ended["redaction"], "applied");
    let stdout = ended["stdout"]["text"].as_str().context("stdout tail")?;
    assert!(stdout.ends_with("compiled with [redacted]\nbest 0.75\n") && ended["stdout"]["truncated"] == true, "{stdout}");
    assert!(stdout.len() <= engine_core::limits::SCRIPT_RESULT_TAIL_BYTES + 16);
    let files = ended["outputs"]["files"].as_array().context("files")?;
    assert_eq!(files.len(), 2, "{files:?}");
    assert_eq!(files[0]["path"], "nested/result.json");
    assert_eq!(files[0]["text"], "{\"score\": 0.75, \"key\": \"[redacted]\"}");
    assert_eq!((files[1]["path"].as_str(), files[1]["binary"].as_bool()), (Some("weights.bin"), Some(true)));
    assert!(files[1].get("text").is_none());

    // A credential that no longer resolves: text is withheld, never returned unredacted.
    let gone = OperationId("9".repeat(64));
    let gone_stream = launched(&mut db, &dir, "l2", &gone)?;
    let gone_root = job_files(&dir, &gone, &gone_stream, &json!([{"name": "ABSENT_API_KEY", "source": {"type": "env"}}]))?;
    std::fs::write(gone_root.join("stdout.log"), "anything\n")?;
    std::fs::write(gone_root.join("output/nested/result.json"), "{}")?;
    let withheld = reply(&mut db, "r3", &gone_stream)?;
    let withheld = &withheld["output"];
    assert_eq!(withheld["redaction"], "unavailable");
    assert_eq!(withheld["stdout"]["text"], Value::Null);
    assert_eq!(withheld["outputs"]["files"][0]["withheld"], "redaction_unavailable");

    // A real packages launch: the bridge accepts the worker's preparing_env snapshot beside the
    // script's rows, and script_result reads the compile's lifecycle, measurements and output.
    let real = OperationId("8".repeat(64));
    let real_stream = launched(&mut db, &dir, "l3", &real)?;
    let real_root = job_files_for(&dir, &real, &real_stream, &json!([]), PACKAGES_RUN)?;
    for (relative, rows) in PACKAGES {
        let path = real_root.join("glyph").join(relative);
        std::fs::create_dir_all(path.parent().context("producer dir")?)?;
        std::fs::write(path, rows)?;
    }
    std::fs::write(real_root.join("output/result.json"), PACKAGES_RESULT)?;
    std::fs::write(real_root.join("exit.json"), r#"{"ending": "exited", "status": 0, "closed": null}"#)?;
    assert_eq!(rejected(&mut db, &real_stream, 7_000)?, 0, "the bridge rejected the packages launch's rows");
    let real_reply = reply(&mut db, "r4", &real_stream)?;
    let real_reply = &real_reply["output"];
    assert_eq!((real_reply["state"].as_str(), real_reply["run"]["lifecycle"].as_str()), (Some("ended"), Some("completed")), "{real_reply}");
    assert_eq!(real_reply["run"]["phase"], "preparing_env");
    assert_eq!(real_reply["run"]["measurements"]["best_validation_pct"], 50.0, "{real_reply}");
    let result = real_reply["outputs"]["files"][0]["text"].as_str().context("result.json text")?;
    assert_eq!(serde_json::from_str::<Value>(result)?["dspy"], "3.5.0");

    // read_file refuses credential files by name, naming credential_list.
    for path in [".env", ".env.local", "nested/.env.test"] {
        let refused = dispatch(&mut db, "f1", "read_file", &json!({"path": path}))?.settled_output().context("settled")?;
        assert!(refused.contains("credential_file_refused") && refused.contains("credential_list"), "{path}: {refused}");
    }
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// SYN-6713: `command_result` resolves a job through its registered stream, refuses an unknown
/// job, and reads state, exit code, redacted tail and the files written under the card's writes.
#[test]
fn command_result_reads_exit_tail_and_written_files() -> Result<()> {
    let dir = scratch("command-result")?;
    let workspace = dir.join("workspace");
    let mut db = configured(Connection::open(dir.join("journal.sqlite"))?, &workspace)?;
    let reply = |db: &mut Connection, call: &str, job: &str| -> Result<Value> {
        let settled = dispatch(db, call, "command_result", &json!({"job": job, "offset": null}))?
            .settled_output().context("settled")?;
        Ok(serde_json::from_str(&settled)?)
    };
    let unknown = reply(&mut db, "u1", &"c".repeat(64))?;
    assert_eq!(unknown.pointer("/refusal/code").or(unknown.pointer("/output/refusal/code")),
               Some(&json!("command_result_unknown_job")), "{unknown}");
    let operation = OperationId("c".repeat(64));
    let glyph = crate::research_actions::mounted_glyph_path(&dir, &operation)?;
    std::fs::create_dir_all(glyph.join("producers"))?;
    let tx = db.transaction()?;
    crate::glyph_bridge::register_op::follow_launched(&tx, RUN, &crate::command_run::stream_id(&operation), &glyph,
        engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS)?;
    tx.commit()?;
    let root = glyph.parent().context("root")?.to_path_buf();
    let out = workspace.join("out");
    std::fs::create_dir_all(&out)?;
    std::fs::write(root.join("job.json"), json!({"schema": "synth-code.command-job.v1", "operation": operation.0,
        "cwd": workspace, "writes": [out]}).to_string())?;
    std::fs::write(out.join("summary.json"), "{\"seeds\":2}")?;
    let token = format!("ghp_{}", "Z".repeat(36));
    let collision = "FileExistsError: [Errno 17] File exists: 'out'\n";
    std::fs::write(root.join("output.log"), format!("built\nleaked {token}\n"))?;
    std::fs::write(root.join("stderr.log"), collision)?;
    let running = reply(&mut db, "r1", &operation.0)?;
    assert_eq!(running["output"]["state"], "running", "{running}");
    assert!(running["output"].get("recovery_hint").is_none());
    let measured = br#"{"seeds":2}"#;
    std::fs::write(root.join("exit.json"), json!({
        "ending": "exited", "status": 3, "code": null, "duration_ms": 9,
        "file_manifest": {"status": "complete", "reason": null, "omitted": 0, "files": [{
            "path": out.join("summary.json"), "bytes": measured.len(),
            "sha256": format!("{:x}", Sha256::digest(measured)),
        }]},
    }).to_string())?;
    std::fs::write(out.join("summary.json"), b"replaced after completion")?;
    let ended = reply(&mut db, "r2", &operation.0)?;
    assert!(!ended.to_string().contains(&token), "{ended}");
    let ended = &ended["output"];
    assert_eq!((ended["state"].as_str(), ended["exit_status"].as_i64()), (Some("failed"), Some(3)), "{ended}");
    assert_eq!(ended["output"]["text"], "built\nleaked [redacted]\n");
    assert_eq!(ended["files"]["status"], "complete");
    let file = &ended["files"]["files"][0];
    assert_eq!(file["bytes"], measured.len());
    assert!(file["path"].as_str().is_some_and(|p| p.ends_with("out/summary.json")), "{ended}");
    assert_eq!(file["sha256"], format!("{:x}", Sha256::digest(b"{\"seeds\":2}")));
    // The started receipt's `stream` names the same job (the Craftax rehearsal's Core passed it).
    let by_stream = reply(&mut db, "s1", &crate::command_run::stream_id(&operation))?;
    assert_eq!(by_stream["output"]["exit_status"].as_i64(), Some(3), "{by_stream}");
    let never_ran = reply(&mut db, "s2", "command-dddddddddddd")?;
    assert_eq!(never_ran.pointer("/refusal/code").or(never_ran.pointer("/output/refusal/code")),
               Some(&json!("command_result_unknown_job")), "{never_ran}");
    std::fs::write(root.join("stdout.log"), b"measurement\n")?;
    std::fs::write(root.join("stderr.log"), format!("warning {token}\n"))?;
    let split = reply(&mut db, "r3", &operation.0)?;
    assert_eq!(split["output"]["output_stream"], "stdout");
    assert_eq!(split["output"]["stdout"]["text"], "measurement\n");
    assert_eq!(split["output"]["stderr"]["text"], "warning [redacted]\n");
    let page = dispatch(&mut db, "r4", "command_result", &json!({
        "job":operation.0, "offset":0, "stream":"stderr",
    }))?.settled_output().context("settled log page")?;
    let page: Value = serde_json::from_str(&page)?;
    assert_eq!(page["output"]["output_stream"], "stderr");
    assert_eq!(page["output"]["output"]["text"], "warning [redacted]\n");
    let owner_page = request(&mut db, json!({
        "op":"command_log","job":operation.0,"offset":0,"stream":"stderr",
    }))?;
    assert_eq!(owner_page["text"], "warning [redacted]\n");
    assert!(split["output"].get("recovery_hint").is_none());
    std::fs::write(root.join("stderr.log"), collision)?;
    let failed = reply(&mut db, "r5", &operation.0)?;
    let failed = &failed["output"];
    assert_eq!(failed["state"], "failed");
    assert_eq!(failed["exit_status"], 3);
    assert_eq!(failed["stderr"]["text"], collision);
    assert_eq!(failed["recovery_hint"]["code"], "writable_root_already_exists");
    let message = failed["recovery_hint"]["message"].as_str().context("recovery message")?;
    assert!(message.contains("fresh child path") && message.contains("leave the child out of writes"));
    std::fs::write(root.join("stderr.log"), collision.replace("'out'", "'out/run-1'"))?;
    let child = reply(&mut db, "r6", &operation.0)?;
    assert!(child["output"].get("recovery_hint").is_none());
    std::fs::write(root.join("stderr.log"), "pdflatex: pdflatex33219.fls: Operation not permitted\n")?;
    let refused = reply(&mut db, "r7", &operation.0)?;
    let hint = &refused["output"]["recovery_hint"];
    assert_eq!((&hint["code"], &hint["writable"]), (&json!("system_refusal_reported"), &json!(["out"])), "{refused}");
    let viewer_request = serde_json::from_value(json!({
        "version":crate::protocol::WIRE_VERSION,"run":RUN,"viewer":"test-viewer",
        "command":{"op":"command_log","job":operation.0,"offset":0,"stream":"stderr"},
    }))?;
    let Err(denied) = crate::journal::read(&db, viewer_request) else {
        anyhow::bail!("viewer could read owner logs");
    };
    let refusal = denied.downcast_ref::<crate::fault::Refusal>().context("typed viewer refusal")?;
    assert_eq!(refusal.code, crate::fault::RefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::ViewerAccessDenied));
    assert_eq!(refusal.failed_check, "viewer_scoped_read");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Nothing expands `writes`, so a pattern would put a card in front of the owner that grants nothing useful.
#[test]
fn a_write_path_written_as_a_pattern_is_refused_before_a_card() -> Result<()> {
    let dir = scratch("write-pattern")?;
    let workspace = dir.join("workspace");
    let mut db = configured(Connection::open(dir.join("journal.sqlite"))?, &workspace)?;
    std::fs::create_dir_all(workspace.join("app/[id]"))?;
    std::fs::write(workspace.join("what?.txt"), "kept\n")?;
    let job = |path: &str| json!({"argv": ["latexmk", "-pdf", "odd.tex"], "command": null, "cwd": ".",
        "timeout_seconds": 300, "writes": ["odd.pdf", path], "network": "off"});
    let automation = |path: &str| json!({"action": "validate", "automation_id": null, "label": "Paper", "definition": {
        "type": "dag", "then": {"type": "none"},
        "steps": [{"id": "build", "needs": [], "job": job(path), "attempts_max": 1}]}});
    let cards = |db: &Connection| Ok::<i64, anyhow::Error>(db.query_row("SELECT count(*) FROM effects", [], |row| row.get(0))?);

    for (call, path) in ["pdflatex*.fls", "run?.log", "seed[12].csv", "app/[id]/page*.tsx", "app/[slug]/page.tsx"].into_iter().enumerate() {
        for (tool, arguments, code) in [
            ("command_run", job(path), "command_write_path_pattern"),
            ("temper_automation", automation(path), "automation_command_invalid"),
        ] {
            let ToolDispatch::RefusedWith { refusal, .. } = dispatch(&mut db, &format!("{tool}-{call}"), tool, &arguments)? else {
                anyhow::bail!("{tool} accepted {path}");
            };
            assert_eq!(refusal.code, code, "{path}: {}", refusal.cause);
            assert!(refusal.cause.ends_with(path) && refusal.cause.contains("list a folder"), "{}", refusal.cause);
        }
    }
    assert_eq!(cards(&db)?, 0);

    for (call, path) in ["what?.txt", "app/[id]", "app/[id]/page.tsx"].into_iter().enumerate() {
        let asked = dispatch(&mut db, &format!("real-{call}"), "command_run", &job(path))?;
        assert!(matches!(asked, ToolDispatch::AwaitingApproval { .. }), "{path}: {asked:?}");
        let valid = dispatch(&mut db, &format!("valid-{call}"), "temper_automation", &automation(path))?;
        assert!(matches!(valid, ToolDispatch::Completed { .. }), "{path}: {valid:?}");
    }
    assert_eq!(cards(&db)?, 3);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}
