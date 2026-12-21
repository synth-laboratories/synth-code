//! Unit and real-journal tests for `Source::File` observation and probe validation diagnostics.
#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::file_observer::{
    FILE_MONITOR_BYTES_MAX, FILE_MONITOR_FILES_MAX, observe_file, validate_file_glob,
};
use super::model::ObservationRefused;
use super::store;
use crate::profile_agents::{ToolCatalog, store as profiles};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use anyhow::{Result, bail};
use rusqlite::{Connection, Transaction, params};
use std::fs;
use std::os::unix::fs::symlink;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

const RUN: &str = "monitor-file-run";
const IDENTITY: &str = "monitor-file-run/turn-1";
const TURN: &str = "turn-1";

struct TempJournal {
    root: PathBuf,
    workspace: PathBuf,
    outside: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for TempJournal {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn temp_journal(label: &str, bind_workspace: bool) -> Result<TempJournal> {
    let stamp = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
    let root = std::env::temp_dir().join(format!(
        "monitor-file-{label}-{}-{stamp}",
        std::process::id()
    ));
    let journal_dir = root.join("journal");
    let workspace = root.join("workspace");
    let outside = root.join("outside");
    fs::create_dir_all(&journal_dir)?;
    fs::create_dir_all(&workspace)?;
    fs::create_dir_all(&outside)?;
    let policy = crate::agent_tools::policy_with_side_grant(
        r#""monitor_create", "monitor_update", "monitor_delete", "monitor_list""#,
    )?;
    fs::write(journal_dir.join("synth-code.toml"), policy)?;
    let mut db = crate::journal::open(&journal_dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    if bind_workspace {
        tx.execute(
            "INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)",
            [workspace.to_string_lossy().as_ref()],
        )?;
    }
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    profiles::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &profiles::ChangeActor::User)?;
    tx.commit()?;
    Ok(TempJournal { root, workspace, outside, db, cause })
}

fn dispatch(tx: &Transaction, actor: &str, cause: i64, call_id: &str, name: &str, arguments: &str) -> Result<ToolDispatch> {
    let step = StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor, cause };
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent)
        .dispatch(tx, &step, &ToolCall { call_id, name, arguments })
}

fn settled_json(dispatch: ToolDispatch) -> Result<serde_json::Value> {
    let Some(text) = dispatch.settled_output() else {
        bail!("expected settled tool output, got AwaitingApproval");
    };
    Ok(serde_json::from_str(&text)?)
}

fn event_count(tx: &Transaction, kind: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?", params![RUN, kind], |r| r.get(0))?)
}

#[test]
fn source_file_observes_workspace_jsonl_and_emits_monitor_fired_on_change_and_threshold() -> Result<()> {
    let mut j = temp_journal("jsonl-fire", true)?;
    let queue_spec = serde_json::json!({
        "id": "queue-changed",
        "spec": {
            "source": {"type": "file", "glob": "Queue.jsonl"},
            "condition": {"type": "changed"},
            "every": {"type": "interval", "ms": 1000},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });
    let reviews_spec = serde_json::json!({
        "id": "reviews-threshold",
        "spec": {
            "source": {"type": "file", "glob": "reviews.jsonl"},
            "condition": {"type": "threshold", "field": "records", "op": "ge", "value": 2.0},
            "every": {"type": "interval", "ms": 1000},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });

    {
        let tx = j.db.transaction()?;
        let r1 = settled_json(dispatch(&tx, "advisor", j.cause, "f1", "monitor_create", &queue_spec.to_string())?)?;
        assert_eq!(r1["output"]["status"], "applied", "{r1}");
        let r2 = settled_json(dispatch(&tx, "advisor", j.cause, "f2", "monitor_create", &reviews_spec.to_string())?)?;
        assert_eq!(r2["output"]["status"], "applied", "{r2}");

        // Pass 1 before files exist: baseline observed cleanly, neither fires.
        let p1 = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert!(p1.fired.is_empty(), "{:?}", p1.fired);
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 0);
        tx.commit()?;
    }

    // Create Queue.jsonl with 1 record and reviews.jsonl with 1 record.
    fs::write(j.workspace.join("Queue.jsonl"), "{\"id\":\"q1\",\"status\":\"open\"}\n")?;
    fs::write(j.workspace.join("reviews.jsonl"), "{\"id\":\"r1\",\"verdict\":\"ok\"}\n")?;
    {
        let tx = j.db.transaction()?;
        let p2 = crate::wakes::ticker::journal_pass(&tx, 2_000)?;
        assert_eq!(p2.fired.len(), 1, "only queue-changed should fire: {:?}", p2.fired);
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 1);
        let payload: String = tx.query_row(
            "SELECT payload FROM events WHERE run=? AND kind='monitor.fired' ORDER BY seq DESC LIMIT 1",
            [RUN],
            |r| r.get(0),
        )?;
        let fired: serde_json::Value = serde_json::from_str(&payload)?;
        assert_eq!(fired["monitor_id"], "queue-changed");
        assert_eq!(fired["evidence"]["counts"]["files"], 1);
        assert_eq!(fired["evidence"]["counts"]["records"], 1);
        assert_eq!(fired["evidence"]["fields"]["records"], 1.0);

        // Pass 3 with unchanged files: zero duplicate wakes.
        let p3 = crate::wakes::ticker::journal_pass(&tx, 3_000)?;
        assert!(p3.fired.is_empty(), "unchanged files re-fired: {:?}", p3.fired);
        tx.commit()?;
    }

    // Append second record to reviews.jsonl: threshold >= 2 fires once.
    fs::write(
        j.workspace.join("reviews.jsonl"),
        "{\"id\":\"r1\",\"verdict\":\"ok\"}\n{\"id\":\"r2\",\"verdict\":\"approved\"}\n",
    )?;
    {
        let tx = j.db.transaction()?;
        let p4 = crate::wakes::ticker::journal_pass(&tx, 4_000)?;
        assert_eq!(p4.fired.len(), 1, "reviews-threshold should fire: {:?}", p4.fired);
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 2);
        let payload: String = tx.query_row(
            "SELECT payload FROM events WHERE run=? AND kind='monitor.fired' ORDER BY seq DESC LIMIT 1",
            [RUN],
            |r| r.get(0),
        )?;
        let fired: serde_json::Value = serde_json::from_str(&payload)?;
        assert_eq!(fired["monitor_id"], "reviews-threshold");
        assert_eq!(fired["evidence"]["counts"]["records"], 2);
        assert_eq!(fired["evidence"]["counts"]["unique_lines"], 2);

        // Pass 5 with unchanged reviews.jsonl: level dedup prevents storm-firing.
        let p5 = crate::wakes::ticker::journal_pass(&tx, 5_000)?;
        assert!(p5.fired.is_empty(), "unchanged threshold re-fired: {:?}", p5.fired);
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 2);
        tx.commit()?;
    }
    Ok(())
}

#[test]
fn source_file_counts_lines_unique_non_empty_and_records_across_globs() -> Result<()> {
    let j = temp_journal("glob-metrics", true)?;
    fs::create_dir_all(j.workspace.join("logs/sub"))?;
    fs::write(
        j.workspace.join("logs/a.jsonl"),
        "{\"id\":1}\r\n\n{\"id\":1}\nnot-json\n",
    )?;
    fs::write(j.workspace.join("logs/sub/b.jsonl"), "{\"id\":2}\n")?;
    fs::write(j.workspace.join("items.json"), r#"[{"a":1},{"a":2},{"a":3}]"#)?;

    let recursive = observe_file(&j.workspace, "logs/**/*.jsonl", 100)
        .map_err(|e| anyhow::anyhow!("{e:?}"))?;
    let obs = &recursive.observation;
    assert_eq!(obs.counts.get("files"), Some(&2));
    assert_eq!(obs.counts.get("lines"), Some(&5));
    assert_eq!(obs.counts.get("non_empty_lines"), Some(&4));
    assert_eq!(obs.counts.get("unique_lines"), Some(&3));
    assert_eq!(obs.counts.get("records"), Some(&3));
    assert_eq!(obs.fields.get("records"), Some(&3.0));
    assert_eq!(obs.shape, "logs/a.jsonl,logs/sub/b.jsonl");
    assert!(recursive.evidence_ref.as_deref().is_some_and(|r| r.starts_with("file://logs/**/*.jsonl#")));

    let json_arr = observe_file(&j.workspace, "./items.json", 200)
        .map_err(|e| anyhow::anyhow!("{e:?}"))?;
    assert_eq!(json_arr.observation.counts.get("files"), Some(&1));
    assert_eq!(json_arr.observation.counts.get("records"), Some(&3));
    Ok(())
}

#[test]
fn source_file_fails_closed_on_path_traversal_and_escaping_symlinks() -> Result<()> {
    let mut j = temp_journal("escape", true)?;
    let secret = j.outside.join("secret.jsonl");
    fs::write(&secret, "{\"secret\":true}\n")?;

    // 1. Creation-time validation refuses traversal, absolute paths, backslashes, control chars.
    {
        let tx = j.db.transaction()?;
        for (idx, bad_glob) in [
            "../outside/secret.jsonl",
            "sub/../../secret.jsonl",
            "/etc/passwd",
            "bad\\path.jsonl",
            "bad\npath.jsonl",
            "dir/",
        ]
        .into_iter()
        .enumerate()
        {
            assert!(validate_file_glob(bad_glob).is_err(), "expected invalid glob: {bad_glob:?}");
            let req = serde_json::json!({
                "id": format!("bad-{idx}"),
                "spec": {
                    "source": {"type": "file", "glob": bad_glob},
                    "condition": {"type": "changed"},
                    "every": {"type": "interval", "ms": 1000},
                    "debounce_ms": 0,
                    "cooldown_ms": 0,
                    "on_fire": {"badge": {"type": "none"}},
                    "expires": {"type": "run_end"},
                    "retention": "run_scoped"
                }
            });
            let out = settled_json(dispatch(&tx, "advisor", j.cause, &format!("b{idx}"), "monitor_create", &req.to_string())?)?;
            assert_eq!(out["output"]["status"], "refused", "{bad_glob}: {out}");
            assert_eq!(out["output"]["refusal"]["code"], "invalid", "{bad_glob}: {out}");
            assert_eq!(out["output"]["refusal"]["cause"]["code"], "file_glob_invalid", "{bad_glob}: {out}");
            assert!(store::load(&tx, RUN, &format!("bad-{idx}"))?.is_none());
        }
        tx.commit()?;
    }

    // 2. Observation-time containment refuses escaping symlinks (direct, directory, wildcard, dangling).
    symlink(&secret, j.workspace.join("escape.jsonl"))?;
    symlink(&j.outside, j.workspace.join("linkdir"))?;
    symlink(j.outside.join("missing.jsonl"), j.workspace.join("dangling.jsonl"))?;

    for glob in ["../outside/secret.jsonl", "/etc/passwd", "escape.jsonl", "linkdir/secret.jsonl", "*.jsonl", "dangling.jsonl"] {
        let err = observe_file(&j.workspace, glob, 100).unwrap_err();
        assert!(
            matches!(err, ObservationRefused::FileFailed { .. }),
            "expected FileFailed for {glob:?}, got {err:?}"
        );
    }

    // 3. Real ticker pass on a monitor watching an escaping symlink never fires.
    let tx = j.db.transaction()?;
    let req = serde_json::json!({
        "id": "symlink-watch",
        "spec": {
            "source": {"type": "file", "glob": "escape.jsonl"},
            "condition": {"type": "threshold", "field": "files", "op": "ge", "value": 1.0},
            "every": {"type": "interval", "ms": 1000},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });
    let created = settled_json(dispatch(&tx, "advisor", j.cause, "sym1", "monitor_create", &req.to_string())?)?;
    assert_eq!(created["output"]["status"], "applied", "{created}");
    let pass = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
    assert!(pass.fired.is_empty(), "escaping symlink fired: {:?}", pass.fired);
    assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 0);
    Ok(())
}

#[test]
fn source_file_fails_closed_when_unbound_or_bounds_exceeded() -> Result<()> {
    let mut unbound = temp_journal("unbound", false)?;
    {
        let tx = unbound.db.transaction()?;
        let req = serde_json::json!({
            "id": "unbound-watch",
            "spec": {
                "source": {"type": "file", "glob": "Queue.jsonl"},
                "condition": {"type": "changed"},
                "every": {"type": "interval", "ms": 1000},
                "debounce_ms": 0,
                "cooldown_ms": 0,
                "on_fire": {"badge": {"type": "none"}},
                "expires": {"type": "run_end"},
                "retention": "run_scoped"
            }
        });
        let created = settled_json(dispatch(&tx, "advisor", unbound.cause, "u1", "monitor_create", &req.to_string())?)?;
        assert_eq!(created["output"]["status"], "applied", "{created}");
        let pass = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert!(pass.fired.is_empty());
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 0);
        let state = store::load(&tx, RUN, "unbound-watch")?.expect("file monitor exists").state;
        assert!(state.last.is_none());
        assert_eq!(state.file_refusal.as_deref(), Some("file_workspace_unbound"));

        tx.execute(
            "INSERT INTO binding(id,target) VALUES(1,?)",
            [unbound.workspace.to_string_lossy().as_ref()],
        )?;
        let pass = crate::wakes::ticker::journal_pass(&tx, 2_000)?;
        assert!(pass.fired.is_empty());
        let state = store::load(&tx, RUN, "unbound-watch")?.expect("file monitor exists").state;
        assert!(state.last.is_some());
        assert!(state.file_refusal.is_none());

        fs::write(unbound.workspace.join("Queue.jsonl"), "{}\n")?;
        let pass = crate::wakes::ticker::journal_pass(&tx, 3_000)?;
        assert_eq!(pass.fired.len(), 1);
        assert_eq!(event_count(&tx, super::facts::MONITOR_FIRED)?, 1);
    }

    let j = temp_journal("bounds", true)?;
    // Exceeding file byte cap fails closed.
    let oversize = vec![b'a'; FILE_MONITOR_BYTES_MAX + 1];
    fs::write(j.workspace.join("huge.jsonl"), &oversize)?;
    let err = observe_file(&j.workspace, "huge.jsonl", 100).unwrap_err();
    assert_eq!(
        err,
        ObservationRefused::FileFailed { cause: "file_bytes_limit_exceeded".to_owned() }
    );

    // Exceeding matched file count cap fails closed.
    fs::create_dir_all(j.workspace.join("many"))?;
    for i in 0..=FILE_MONITOR_FILES_MAX {
        fs::write(j.workspace.join(format!("many/f{i:03}.jsonl")), "{}\n")?;
    }
    let err = observe_file(&j.workspace, "many/*.jsonl", 100).unwrap_err();
    assert_eq!(
        err,
        ObservationRefused::FileFailed { cause: "file_match_limit_exceeded".to_owned() }
    );
    Ok(())
}

#[test]
fn monitor_create_and_update_surface_specific_probe_validation_causes_and_hints() -> Result<()> {
    let mut j = temp_journal("probe-causes", true)?;
    let tx = j.db.transaction()?;

    let cases = [
        ("pipe", "cat reviews.jsonl | wc -l", "probe_command_invalid", "shell_metacharacter_refused", "python3 -c"),
        ("subst", "echo $(wc -l reviews.jsonl)", "probe_command_invalid", "shell_expansion_refused", "python3 -c"),
        ("newline", "python3 -c 'import json\nprint(1)'", "probe_command_invalid", "control_char_in_command", "single line"),
        ("escape", "python3 ../outside.py", "probe_path_escape", "../outside.py", "workspace-relative"),
    ];
    for (id, command, expected_code, expected_detail, expected_hint) in cases {
        let req = serde_json::json!({
            "id": format!("p-{id}"),
            "spec": {
                "source": {"type": "probe", "command": command},
                "condition": {"type": "changed"},
                "every": {"type": "interval", "ms": 5000},
                "debounce_ms": 0,
                "cooldown_ms": 0,
                "on_fire": {"badge": {"type": "none"}},
                "expires": {"type": "run_end"},
                "retention": "run_scoped"
            }
        });
        let out = settled_json(dispatch(&tx, "advisor", j.cause, id, "monitor_create", &req.to_string())?)?;
        assert_eq!(out["output"]["status"], "refused", "{id}: {out}");
        assert_eq!(out["output"]["refusal"]["code"], "probe_invalid", "{id}: {out}");
        let cause = out["output"]["refusal"]["cause"].as_str().unwrap_or_default();
        assert!(cause.contains(expected_code), "{id}: missing {expected_code} in {cause:?}");
        assert!(cause.contains(expected_detail), "{id}: missing {expected_detail} in {cause:?}");
        assert!(cause.contains(expected_hint), "{id}: missing hint {expected_hint} in {cause:?}");
    }

    // Verify `monitor_update` also surfaces the specific cause (not just bare `probe_command_invalid`).
    let job_req = serde_json::json!({
        "id": "upd-target",
        "spec": {
            "source": {"type": "job", "id": "j1"},
            "condition": {"type": "finished"},
            "every": {"type": "on_commit"},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });
    let created = settled_json(dispatch(&tx, "advisor", j.cause, "u-create", "monitor_create", &job_req.to_string())?)?;
    assert_eq!(created["output"]["status"], "applied", "{created}");
    let bad_upd = serde_json::json!({
        "id": "upd-target",
        "spec": {
            "source": {"type": "probe", "command": "cat Queue.jsonl | wc -l"},
            "condition": {"type": "changed"},
            "every": {"type": "interval", "ms": 5000},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });
    let updated = settled_json(dispatch(&tx, "advisor", j.cause, "u-upd", "monitor_update", &bad_upd.to_string())?)?;
    assert_eq!(updated["output"]["status"], "refused", "{updated}");
    let upd_cause = updated["output"]["refusal"]["cause"].as_str().unwrap_or_default();
    assert!(upd_cause.contains("probe_command_invalid"), "{upd_cause}");
    assert!(upd_cause.contains("shell_metacharacter_refused"), "{upd_cause}");
    Ok(())
}


#[test]
fn stale_file_wakes_once_per_observed_episode_across_journal_reopen() -> Result<()> {
    let mut journal = temp_journal("stale-episode", true)?;
    let heartbeat = journal.workspace.join("heartbeat.json");
    fs::write(&heartbeat, br#"{"cursor":42}"#)?;
    let spec = serde_json::json!({
        "id": "heartbeat-stale",
        "spec": {
            "source": {"type": "file", "glob": "heartbeat.json"},
            "condition": {"type": "stale", "after_ms": 5000},
            "every": {"type": "interval", "ms": 1000},
            "debounce_ms": 0,
            "cooldown_ms": 0,
            "on_fire": {"badge": {"type": "none"}},
            "expires": {"type": "run_end"},
            "retention": "run_scoped"
        }
    });
    {
        let tx = journal.db.transaction()?;
        let reply = settled_json(dispatch(
            &tx, "advisor", journal.cause, "stale-1", "monitor_create", &spec.to_string(),
        )?)?;
        assert_eq!(reply["output"]["status"], "applied");
        let baseline = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert!(baseline.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
        let stale = crate::wakes::ticker::journal_pass(&tx, 6_000)?;
        assert_eq!(stale.fired.iter().filter(|wake| wake.key == "monitor:heartbeat-stale").count(), 1);
        let unchanged = crate::wakes::ticker::journal_pass(&tx, 7_000)?;
        assert!(unchanged.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
        // Reproduce a journal that first fired before the episode latch existed.
        tx.execute(
            "UPDATE monitors_v1 SET state=json_remove(state, '$.stale_episode_notified')
             WHERE run=? AND id='heartbeat-stale'",
            [RUN],
        )?;
        tx.commit()?;
    }
    drop(std::mem::replace(&mut journal.db, Connection::open_in_memory()?));
    journal.db = crate::journal::open(&journal.root.join("journal"))?;
    {
        let tx = journal.db.transaction()?;
        let resumed = crate::wakes::ticker::journal_pass(&tx, 8_000)?;
        assert!(resumed.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
        tx.commit()?;
    }
    fs::write(&heartbeat, br#"{"cursor":43}"#)?;
    let tx = journal.db.transaction()?;
    let recovered = crate::wakes::ticker::journal_pass(&tx, 9_000)?;
    assert!(recovered.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
    // A later episode may have the original digest after observable recovery.
    fs::write(&heartbeat, br#"{"cursor":42}"#)?;
    let reused_digest = crate::wakes::ticker::journal_pass(&tx, 10_000)?;
    assert!(reused_digest.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
    let stalled_again = crate::wakes::ticker::journal_pass(&tx, 15_000)?;
    assert_eq!(
        stalled_again.fired.iter().filter(|wake| wake.key == "monitor:heartbeat-stale").count(),
        1,
    );
    let unchanged_again = crate::wakes::ticker::journal_pass(&tx, 16_000)?;
    assert!(unchanged_again.fired.iter().all(|wake| wake.key != "monitor:heartbeat-stale"));
    let count: i64 = tx.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'
         AND json_extract(payload,'$.key')='monitor:heartbeat-stale'",
        [RUN],
        |row| row.get(0),
    )?;
    assert_eq!(count, 2);
    tx.commit()?;
    Ok(())
}
