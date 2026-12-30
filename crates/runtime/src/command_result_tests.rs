//! SYN-6713: command_result's state mapping, bounded tail, gap-free paging, redaction and the
//! changed-file listing with sha256.
use super::*;
use anyhow::{Context, ensure};

const SYNTHETIC_PEM_LABEL: &str = "PRIVATE KEY";

fn scratch(name: &str) -> Result<PathBuf> {
    let root = std::env::temp_dir().join(format!("command-result-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root)?;
    Ok(root)
}

fn exit(ending: Ending, status: Option<i64>, code: Option<&str>) -> Exit {
    Exit { ending, status, code: code.map(str::to_owned), duration_ms: 42, file_manifest: None, ended_ms: None }
}

#[test]
fn exit_three_reads_failed_with_its_exit_code() {
    let failed = ending(Some(&exit(Ending::Exited, Some(3), None)));
    assert_eq!(failed["state"], "failed");
    assert_eq!(failed["exit_status"], 3);
    assert_eq!(failed["duration_ms"], 42);
    assert_eq!(ending(Some(&exit(Ending::Exited, Some(0), None)))["state"], "done");
    assert_eq!(ending(Some(&exit(Ending::Timeout, Some(-9), Some("command_timeout"))))["state"], "timeout");
    let cancelled = ending(Some(&exit(Ending::Cancelled, Some(-15), Some("command_cancelled"))));
    assert_eq!(cancelled["state"], "cancelled");
    assert_eq!(cancelled["ending"], "command_cancelled");
    assert_eq!(ending(Some(&exit(Ending::Signaled, Some(-11), Some("command_signal_11"))))["signal"], 11);
    assert_eq!(ending(None)["state"], "running");
}

#[test]
fn ten_megabytes_tail_is_bounded_and_pages_tile_the_log() -> Result<()> {
    let root = scratch("paging")?;
    let log = root.join("output.log");
    let mut data = String::new();
    let mut line = 0;
    while data.len() < 10 * 1024 * 1024 {
        data.push_str(&format!("line {line:08} {}\n", "x".repeat(line % 300)));
        line += 1;
    }
    std::fs::write(&log, &data)?;
    let tailed = tail(&log, true);
    let text = tailed["text"].as_str().context("tail text")?;
    ensure!(text.len() <= SCRIPT_RESULT_TAIL_BYTES && !text.is_empty(), "tail not bounded: {}", text.len());
    ensure!(data.ends_with(text) && tailed["truncated"] == true, "tail is not the log's end");
    let (mut joined, mut offset, mut pages) = (String::new(), Some(0_u64), 0);
    while let Some(at) = offset {
        let read = page(&log, at, true);
        ensure!(read["offset"] == at, "page offset");
        let text = read["text"].as_str().context("page text")?;
        ensure!(text.len() <= PAGE_BYTES, "page too large");
        joined.push_str(text);
        offset = read["next_offset"].as_u64();
        pages += 1;
        ensure!(pages < 1_000, "paging does not converge");
    }
    ensure!(joined == data, "pages leave a gap or overlap ({} vs {} bytes)", joined.len(), data.len());
    Ok(())
}

#[test]
fn reading_log_windows_preserves_redaction_context() -> Result<()> {
    let root = scratch("redaction-windows")?;
    let log = root.join("output.log");
    let filler = "visible input report\n".repeat(4_500);
    let sensitive = "synthetic private key payload\n";
    let preface = format!("{filler}-----BEGIN {SYNTHETIC_PEM_LABEL}-----\n");
    let body = sensitive.repeat(4_500);
    std::fs::write(
        &log,
        format!("{preface}{body}-----END {SYNTHETIC_PEM_LABEL}-----\nend\n"),
    )?;
    let inside = page(&log, preface.len() as u64, true);
    let text = inside["text"].as_str().context("page text")?;
    ensure!(!text.contains(sensitive) && text.contains(REDACTED));
    let last = tail(&log, true);
    let text = last["text"].as_str().context("tail text")?;
    ensure!(!text.contains(sensitive) && text.ends_with("end\n"));
    let unaligned = page(&log, preface.len() as u64 + 1, true);
    ensure!(unaligned["reason"] == "redaction_unavailable" && unaligned["text"].is_null());
    std::fs::write(&log, b"visible\nTOKEN=partial")?;
    assert_eq!(page(&log, 0, false)["text"], "visible\n");
    assert_eq!(tail(&log, false)["text"], "visible\n");
    Ok(())
}

#[test]
fn fake_tokens_in_output_are_redacted() {
    let fake = format!("sk-ant-{}", "a".repeat(40));
    let text = format!(
        "token {fake} ok\nAuthorization: Bearer abcdef123456\nOPENAI_API_KEY=supersecretvalue\napi_key: hunter2hunter2\n\
         -----BEGIN RSA {SYNTHETIC_PEM_LABEL}-----\nMIIabc\n-----END RSA {SYNTHETIC_PEM_LABEL}-----\nplain line stays"
    );
    let out = redact(&text);
    for secret in [fake.as_str(), "abcdef123456", "supersecretvalue", "hunter2hunter2", "MIIabc"] {
        assert!(!out.contains(secret), "{secret} leaked: {out}");
    }
    assert!(out.contains("token [redacted] ok") && out.contains("OPENAI_API_KEY=[redacted]"), "{out}");
    assert!(out.ends_with("plain line stays"), "{out}");
}

#[test]
fn a_printed_sign_in_file_is_redacted_and_ordinary_json_is_not() {
    let file = "{\n  \"access_token\": \"abc 123\\\"def\",\n  'password': 'hunter two',\n  \"max_tokens\": 4096\n}\nPASSWORD=\"p@ss word\"";
    let shown = "{\n  \"access_token\": \"[redacted]\",\n  'password': '[redacted]',\n  \"max_tokens\": 4096\n}\nPASSWORD=\"[redacted]\"";
    assert_eq!(redact(file), shown);
}

#[test]
fn terminal_manifest_is_retained_even_for_failed_commands() {
    let mut failed = exit(Ending::Exited, Some(3), None);
    failed.file_manifest = Some(json!({
        "status": "complete", "reason": null,
        "files": [{"path": "/out/summary.json", "bytes": 1048577, "sha256": "a".repeat(64)}],
        "omitted": 0,
    }));
    assert_eq!(ending(Some(&failed))["state"], "failed");
    assert_eq!(files(Some(&failed))["files"][0]["bytes"], 1048577);
    assert_eq!(files(Some(&failed))["files"][0]["sha256"], "a".repeat(64));
    failed.file_manifest = Some(json!({
        "status": "incomplete", "reason": "byte_limit", "files": [], "omitted": 1,
    }));
    assert_eq!(files(Some(&failed))["reason"], "byte_limit");
    failed.file_manifest = Some(json!({"status": "wrong"}));
    assert_eq!(files(Some(&failed))["reason"], "manifest_unavailable");
    assert_eq!(files(None)["reason"], "job_running");
}


/// The film of 22 December: `latexmk` in the project, four declared files, 3 KB of its own noise.
const LATEXMK: &str = "Use of uninitialized value in concatenation (.) or string at latexmk line 1425.\npdflatex: pdflatex33219.fls: Operation not permitted\nLatexmk: No log file was found, neither the expected one, 'odd.log', nor one in '.'.\n";

fn hinted(exit: &Exit, stderr: Option<&str>, stdout: Option<&str>, workspace: Option<&Path>) -> Value {
    let job = Job {
        schema: JOB_SCHEMA.to_owned(), operation: "a".repeat(64), cwd: Some(PathBuf::from("/project")),
        writes: vec![PathBuf::from("/project/odd.pdf"), PathBuf::from("/project/build")], started_ms: None,
    };
    json!(recovery::hint(&job, Some(exit), &Output { stderr, stdout }, workspace))
}

#[test]
fn a_reported_system_refusal_names_the_line_and_what_was_writable() -> Result<()> {
    let failed = exit(Ending::Exited, Some(12), None);
    let project = Some(Path::new("/project"));
    let hint = hinted(&failed, Some(LATEXMK), Some("Latexmk: applying rule 'pdflatex'...\n"), project);
    ensure!(hint["code"] == "system_refusal_reported", "{hint}");
    ensure!(hint["reported"] == "pdflatex: pdflatex33219.fls: Operation not permitted", "{hint}");
    ensure!(hint["writable"] == json!(["odd.pdf", "build"]), "{hint}");
    let message = hint["message"].as_str().context("message")?;
    ensure!(message.contains("literal name, not a pattern") && message.contains("more than one cause"), "{message}");
    ensure!(!message.contains("sandbox"), "the text does not say who refused: {message}");
    ensure!(message.ends_with("pass it one folder as its output folder and list that folder."), "what to do next: {message}");

    let read_only = "touch: x: Read-only file system\n";
    ensure!(hinted(&failed, None, Some(read_only), project)["reported"] == read_only.trim(), "a merged stream counts");
    ensure!(hinted(&failed, Some(LATEXMK), None, None)["writable"] == json!(["/project/odd.pdf", "/project/build"]));
    let collision = format!("{LATEXMK}FileExistsError: [Errno 17] File exists: 'build'\n");
    ensure!(hinted(&failed, Some(&collision), None, project)["code"] == "writable_root_already_exists");
    Ok(())
}

/// What Python 3.14.10 printed on Linux for `Pool`, without its folders.
const FORKSERVER: &str = "Traceback (most recent call last):\n  File \"/lib/python3.14/multiprocessing/forkserver.py\", line 89, in connect_to_new_process\n    self.ensure_running()\n    ~~~~~~~~~~~~~~~~~~~^^\n  File \"/lib/python3.14/multiprocessing/forkserver.py\", line 165, in ensure_running\n    with socket.socket(socket.AF_UNIX) as listener:\n         ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^\n  File \"/lib/python3.14/socket.py\", line 236, in __init__\n    _socket.socket.__init__(self, family, type, proto, fileno)\n    ~~~~~~~~~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\nPermissionError: [Errno 1] Operation not permitted\n";

#[test]
fn a_refused_forkserver_is_named_and_a_like_error_is_not() -> Result<()> {
    let failed = exit(Ending::Exited, Some(1), None);
    let hint = hinted(&failed, Some(FORKSERVER), None, None);
    ensure!(hint["code"] == "python_forkserver_refused", "{hint}");
    let message = hint["message"].as_str().context("message")?;
    ensure!(message.contains("spawn or fork") && !message.contains('\n'), "{message}");
    for (from, to) in [
        ("multiprocessing/forkserver.py", "mine/forkserver.py"),
        ("python3.14/socket.py", "python3.14/tempfile.py"),
        ("Operation not permitted", "Operation not permitted: 'notes.txt'"),
    ] {
        let other = hinted(&failed, Some(&FORKSERVER.replace(from, to)), None, None);
        ensure!(other["code"] == "system_refusal_reported", "{from}: {other}");
    }
    Ok(())
}

#[test]
fn a_system_refusal_is_reported_only_for_a_status_above_zero() {
    for ended in [
        exit(Ending::Exited, Some(0), None),
        exit(Ending::Timeout, Some(-9), Some("command_timeout")),
        exit(Ending::Signaled, Some(-11), Some("command_signal_11")),
        exit(Ending::Exited, None, None),
    ] {
        assert!(hinted(&ended, Some(LATEXMK), None, None).is_null(), "{:?}", ended.ending);
    }
    assert!(hinted(&exit(Ending::Exited, Some(1), None), Some("undefined control sequence\n"), None, None).is_null());
}

#[test]
fn registered_external_job_does_not_become_a_command_result() -> Result<()> {
    let mut db = Connection::open_in_memory()?;
    db.execute_batch("CREATE TABLE glyph_sources(run TEXT, stream TEXT, endpoint TEXT)")?;
    let job = "a".repeat(64);
    let stream = format!("job-{}", &job[..32]);
    db.execute(
        "INSERT INTO glyph_sources VALUES (?1, ?2, ?3)",
        params!["test-run", stream, "/research-jobs/fixture/glyph"],
    )?;
    let tx = db.transaction()?;
    for argument in [&job, &stream] {
        let dispatch = read(
            &tx,
            "test-run",
            0,
            &json!({"job": argument, "offset": null, "stream": null}).to_string(),
        )?;
        let ToolDispatch::RefusedWith { code, refusal } = dispatch else {
            anyhow::bail!("external research job entered command-result custody");
        };
        assert_eq!(code, ToolRefusalCode::CommandResultUnknownJob);
        assert_eq!(refusal.code, "command_result_unknown_job");
        assert_eq!(refusal.stage, "result");
        assert!(refusal.cause.contains("command_run jobs in this run"));
        assert!(refusal.cause.contains("registered source facts"));
    }
    Ok(())
}

/// A successful exit alone is insufficient. The input must request research
/// and the dispatch must identify this job.
#[test]
fn comparison_belongs_to_the_original_research_command_once() -> Result<()> {
    replay_comparison("research-replay", None)
}

#[test]
fn comparison_survives_queued_input_and_worker_activity_before_registration() -> Result<()> {
    replay_comparison("research-queued", Some("input.queued"))?;
    replay_comparison("research-worker", Some("input.quarantined"))
}

fn replay_comparison(name: &str, interleaved: Option<&str>) -> Result<()> {
    use crate::journal::append_test_fact as append;
    use sha2::{Digest, Sha256};

    let root = scratch(name)?;
    let mut db = crate::journal::open(&root)?;
    let tx = db.transaction()?;
    let operation = "b".repeat(64);
    let stream = crate::command_run::stream_id_for_job(&operation);
    let command = crate::research_actions::state_directory(&tx)?.join("research-effects").join(&operation);
    let glyph = command.join("glyph");
    std::fs::create_dir_all(&glyph)?;
    // No final Glyph row. With both leases released the bridge can recover
    // the exit from the supervisor's record, even without another tool call.
    for lease in [crate::command_custody::WORKER_LEASE, crate::command_custody::COMMAND_LEASE] {
        std::fs::File::create(command.join(lease))?;
    }
    let record = json!({"schema":JOB_SCHEMA,"operation":operation});
    std::fs::write(command.join("job.json"), record.to_string())?;
    let mut job = CommandJob {
        root: command.clone(),
        record: Job { schema: JOB_SCHEMA.to_owned(), operation: operation.clone(), cwd: None, writes: vec![], started_ms: None },
        end: End::Recorded { exit: exit(Ending::Exited, Some(0), None), by_ms: None },
    };
    let sample = r#"{"kind":"paired","metric":"fruit","baseline":"A","candidate":"B","pairs":[["w",4,5],["v",3,1]],"mean_diff":99,"ci":[88,100]}"#;
    let output = command.join("stdout.log");
    let extra = format!("{sample}\n{{\"mean\":0.5}}\n");
    for (run, raw) in [("normal", extra.as_str()), ("rejected", extra.as_str()), ("study", sample)] {
        std::fs::write(&output, raw)?;
        let result = || json!({"stdout":{"bytes":raw.len()}});
        let mut input = json!({"id":"work","from":"owner","target":"core","parts":[{"type":"text","text":"Compare fruit"}]});
        if run != "normal" {
            input["research_revision"] = json!(0);
        }
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
        let start = append(&tx, run, "run.started", 0, ())?;
        let ask = append(&tx, run, "input.received", start, input)?;
        tx.execute("INSERT INTO turns VALUES(?1,'work','core',?2,NULL)", params![run, ask])?;
        let step = append(&tx, run, "step.answered", ask, json!({}))?;
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
             VALUES(?1,'work',0,'digest','key','answered',?2,?3)",
            params![run,ask,step],
        )?;
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
             VALUES(?,'work',0,1,'call','command_run','{}','settled','compute')", [run],
        )?;
        // A different operation can share the complete stream prefix.
        let other = format!("{}c", &operation[..operation.len() - 1]);
        assert_eq!(stream, crate::command_run::stream_id_for_job(&other));
        let sibling = append(&tx, run, "effect.dispatching", step, json!({
            "effect":"compute", "change":{"dispatch":{"operation":other}}
        }))?;
        let dispatch = append(&tx, run, "effect.dispatching", step, json!({
            "effect":"compute", "change":{"dispatch":{"operation":operation}}
        }))?;
        // The last run owns the delivery. The first two exercise old direct
        // registrations without a stored delivery record.
        if run == "study" {
            tx.execute(
                "INSERT INTO effects(run,id,name,phase,cursor) VALUES(?,'compute','command_run','succeeded',?)",
                params![run, dispatch],
            )?;
            tx.execute(
                "INSERT INTO effect_delivery(run,id,operation,origin_seq,dispatch_seq)
                 VALUES(?,'compute',?,?,?)",
                params![run, operation, step, dispatch],
            )?;
            if let Some(kind) = interleaved {
                append(&tx, run, kind, ask, json!({"id":"later"}))?;
            }
        }
        let registered = crate::glyph_bridge::register(&tx, run, &crate::glyph_bridge::Registration {
            stream: stream.clone(), endpoint: glyph.clone(), window_ms: Some(100), stall_ms: Some(200),
        })?;
        if run == "study" {
            let link: i64 = tx.query_row(
                "SELECT cause FROM events WHERE run=? AND seq=?", params![run, registered], |row| row.get(0),
            )?;
            assert_eq!(link != dispatch, interleaved.is_some());
            // Reject missing, unrelated and stale dispatches even if the
            // registration immediately followed the right one.
            for fence in [None, Some(step), Some(sibling), Some(registered)] {
                tx.execute("UPDATE effect_delivery SET dispatch_seq=? WHERE run=?", params![fence, run])?;
                let mut reply = result();
                comparison::attach(&tx, run, &job, &mut reply)?;
                ensure!(reply == result(), "attributed sample with invalid dispatch {fence:?}");
            }
            // A conflicting operation is not a legacy journal. A different
            // turn cannot display the original measurement either.
            for (op, turn) in [(&other, "work"), (&operation, "later")] {
                tx.execute(
                    "UPDATE effect_delivery SET dispatch_seq=?,operation=?,turn=? WHERE run=?",
                    params![dispatch, op, turn, run],
                )?;
                let mut reply = result();
                comparison::attach(&tx, run, &job, &mut reply)?;
                ensure!(reply == result(), "attributed sample with conflicting operation or turn");
            }
            tx.execute("UPDATE effect_delivery SET turn='work' WHERE run=?", [run])?;
        }
        // Core polled too early and never asks again. Only a supervisor exit
        // makes even perfectly formed measurements eligible for the transcript.
        let exit_path = command.join(EXIT_RECORD);
        let Ok(pending) = command_job(&tx, run, &stream)? else { anyhow::bail!("missing launch") };
        ensure!(ended_result(&tx, run, step, &pending)?.is_none());
        let facts = || tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind LIKE 'research.comparison%'",
            [run], |row| row.get::<_, i64>(0),
        );
        ensure!(facts()? == 0);
        std::fs::write(&exit_path, r#"{"ending":"exited","status":0,"duration_ms":42}"#)?;
        ensure!(matches!(channel(&tx, run, &stream)?, Channel::Closed { status: Some(0), .. }));
        crate::glyph_bridge::pass(&tx, 1_000)?;
        ensure!(facts()? == i64::from(run != "normal"), "missed exit for {run}");
        crate::glyph_bridge::pass(&tx, 2_000)?;
        std::fs::remove_file(exit_path)?;
        let mut reply = result();
        comparison::attach(&tx, run, &job, &mut reply)?;
        if run == "normal" {
            ensure!(reply == result());
            continue;
        }
        let mut page = json!({"output_stream":"stdout","output":{"offset":0,"bytes":raw.len()}});
        comparison::attach(&tx, run, &job, &mut page)?;
        if run == "rejected" {
            ensure!(reply["comparison_error"] == "paired_extra_output");
            ensure!(reply["comparison_recovery"].is_string() && reply.get("comparison").is_none());
            ensure!(page["comparison_error"] == reply["comparison_error"]);
            let facts: Vec<(String, String)> = tx.prepare(
                "SELECT kind,payload FROM events JOIN history_events USING (run,seq)
                 WHERE kind LIKE 'research.comparison%' AND run=? AND cause=?",
            )?.query_map(params![run, step], |row| Ok((row.get(0)?, row.get(1)?)))?
                .collect::<rusqlite::Result<_>>()?;
            ensure!(facts.len() == 1 && facts[0].0 == "research.comparison.rejected");
            let payload: Value = serde_json::from_str(&facts[0].1)?;
            ensure!(payload == json!({"job":operation,"code":"paired_extra_output",
                "stdout_sha256":format!("{:x}", Sha256::digest(raw.as_bytes()))}));
            std::fs::write(&output, sample)?;
            let mut changed = json!({"stdout":{"bytes":sample.len()}});
            comparison::attach(&tx, run, &job, &mut changed)?;
            ensure!(changed["comparison_error"] == "command_output_changed" && changed.get("comparison").is_none());
            continue;
        }
        ensure!(reply["comparison"]["difference"] == -0.5);
        ensure!(reply["comparison"].get("mean_diff").is_none() && reply["comparison"].get("ci").is_none());
        ensure!(reply["comparison"]["stdout_sha256"] == format!("{:x}", Sha256::digest(raw.as_bytes())));
        ensure!(page["comparison"] == reply["comparison"]);
        let mut again = result();
        comparison::attach(&tx, run, &job, &mut again)?;
        ensure!(again == reply, "replay changed: {again:?} from {reply:?}");
        std::fs::write(&output, sample.replace("4,5", "4,9"))?;
        let mut changed = result();
        comparison::attach(&tx, run, &job, &mut changed)?;
        ensure!(changed["comparison_error"] == "command_output_changed" && changed.get("comparison").is_none());
        job.end = End::Recorded { exit: exit(Ending::Exited, Some(1), None), by_ms: None };
        let mut failed = result();
        comparison::attach(&tx, run, &job, &mut failed)?;
        ensure!(failed == result());
        let facts: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events JOIN history_events USING (run,seq)
             WHERE kind='research.comparison' AND run=? AND cause=?",
            params![run, step], |row| row.get(0),
        )?;
        ensure!(facts == 1);
    }
    tx.rollback()?;
    drop(db);
    std::fs::remove_dir_all(root)?;
    Ok(())
}

mod repeated_sample {
    use super::*;
    use crate::journal::append_test_fact as append;
    use crate::turn_settlement::steering::Author;

    const RUN: &str = "repeat";
    const PARENT: &str = "reference";

    fn pairs(rows: Value) -> String {
        json!({"kind":"paired","metric":"fruit","baseline":"A","candidate":"B","pairs":rows}).to_string()
    }

    fn output(db: &Connection, job: &str) -> Result<PathBuf> {
        Ok(crate::research_actions::state_directory(db)?.join("research-effects").join(job).join("stdout.log"))
    }

    /// Drive the real command reader with a synthetic supervisor exit, without spawning a process.
    fn record(
        tx: &Transaction<'_>, input: i64, turn: &str, token: &str, index: i64, raw: &str,
    ) -> Result<Value> {
        if index == 0 {
            tx.execute("INSERT INTO turns VALUES(?1,?2,'core',?3,NULL)", params![RUN, turn, input])?;
        }
        let job = token.repeat(64);
        let stream = crate::command_run::stream_id_for_job(&job);
        let stdout = output(tx, &job)?;
        let dir = stdout.parent().context("output folder")?;
        let glyph = dir.join("glyph");
        std::fs::create_dir_all(&glyph)?;
        std::fs::write(dir.join("job.json"), json!({"schema":JOB_SCHEMA,"operation":job}).to_string())?;
        std::fs::write(dir.join(EXIT_RECORD), r#"{"ending":"exited","status":0,"duration_ms":42}"#)?;
        std::fs::write(&stdout, raw)?;
        let step = append(tx, RUN, "step.answered", input, json!({}))?;
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
             VALUES(?1,?2,?3,'digest',?4,'answered',?5,?6)",
            params![RUN, turn, index, token, input, step],
        )?;
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
             VALUES(?1,?2,?3,1,?4,'command_run','{}','settled',?4)",
            params![RUN, turn, index, token],
        )?;
        let dispatch = append(tx, RUN, "effect.dispatching", step, json!({
            "effect":token, "change":{"dispatch":{"operation":job}}
        }))?;
        let registered = append(tx, RUN, "glyph.source.registered", dispatch, json!({}))?;
        tx.execute(
            "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state)
             VALUES(?1,?2,?3,100,200,?4,'following')",
            params![RUN, stream, glyph.to_str().context("test endpoint")?, registered],
        )?;
        let Ok(command) = command_job(tx, RUN, &job)? else { anyhow::bail!("missing test command") };
        let mut result = json!({"stdout":{"bytes":raw.len()}});
        comparison::attach(tx, RUN, &command, &mut result)?;
        let mut replay = json!({"stdout":{"bytes":raw.len()}});
        comparison::attach(tx, RUN, &command, &mut replay)?;
        ensure!(result == replay, "replaying the job changed its comparison");
        Ok(result)
    }

    fn admit(db: &mut Connection, sender: Author, revision: Option<i64>, source: &Value) -> Result<i64> {
        let input: crate::protocol::OwnerInput = serde_json::from_value(json!({
            "id":"again","target":"core","parts":[{"type":"text","text":"Try a different condition"}],
            "research_revision":revision,"research_sample":source
        }))?;
        let receipt = crate::input_queue::submit_checked(
            db, RUN, input.submission, sender, None, input.research_revision, input.research_sample,
        )?;
        Ok(receipt.message_seq)
    }

    #[test]
    fn matching_a_sample_binds_the_ids_once_and_withholds_incomplete_estimates() -> Result<()> {
        let root = scratch("repeat-ids")?;
        let mut db = crate::journal::open(&root)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let start = append(&tx, RUN, "run.started", 0, ())?;
        let config = r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#;
        tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", params![RUN, config])?;
        let parent = append(&tx, RUN, "input.received", start, json!({
            "id":PARENT,"target":"core","from":"owner","parts":[{"type":"text","text":"Measure fruit"}],
            "research_revision":0
        }))?;
        let prior = pairs(json!([[7,1,2],["β",8,1],["bc",1,1],["a",2,3]]));
        let card = record(&tx, parent, PARENT, "a", 0, &prior)?;
        let seq: i64 = tx.query_row(
            "SELECT seq FROM events WHERE run=? AND kind='research.comparison'", [RUN], |r| r.get(0),
        )?;
        let sample = json!({
            "seq":seq,"job":card["comparison"]["job"],"stdout_sha256":card["comparison"]["stdout_sha256"]
        });
        let log = output(&tx, &"a".repeat(64))?;
        tx.commit()?;

        assert!(admit(&mut db, Author::Owner, None, &sample).is_err());
        assert!(admit(&mut db, Author::OutsideAgent, Some(0), &sample).is_err());
        for (field, wrong) in [
            ("seq", json!(parent)), ("job", json!("d".repeat(64))),
            ("stdout_sha256", json!("e".repeat(64))), ("count", json!(3)),
        ] {
            let mut other = sample.clone();
            other[field] = wrong;
            assert!(admit(&mut db, Author::Owner, Some(0), &other).is_err(), "{field}");
        }
        std::fs::write(&log, prior.replace("[7,1,2]", "[7,1,9]"))?;
        assert!(admit(&mut db, Author::Owner, Some(0), &sample).is_err());
        std::fs::remove_file(&log)?;
        assert!(admit(&mut db, Author::Owner, Some(0), &sample).is_err());
        let writes: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind IN ('goal.changed','input.received')",
            [RUN], |row| row.get(0),
        )?;
        assert_eq!(writes, 1, "an unavailable sample committed a partial research goal");
        std::fs::write(&log, &prior)?;
        let input = admit(&mut db, Author::Owner, Some(0), &sample)?;
        std::fs::remove_file(&log)?;
        drop(db);
        let mut db = crate::journal::open(&root)?;
        assert_eq!(admit(&mut db, Author::Owner, Some(0), &sample)?, input);
        assert!(admit(&mut db, Author::Owner, Some(0), &Value::Null).is_err());
        let mut other = sample.clone();
        other["seq"] = json!(parent);
        assert!(admit(&mut db, Author::Owner, Some(0), &other).is_err());

        let tx = db.transaction()?;
        for (index, token, rows) in [
            (0, "b", json!([[7,1,2],["bc",1,1],["a",2,3]])),
            (1, "c", json!([[7,1,2],["x",8,1],["bc",1,1],["a",2,3]])),
            (2, "d", json!([[7,1,2],["β",8,1],["c",1,1],["ab",2,3]])),
        ] {
            let reply = record(&tx, input, "again", token, index, &pairs(rows))?;
            ensure!(reply["comparison_error"] == "paired_sample_mismatch" && reply.get("comparison").is_none());
        }
        let valid = pairs(json!([["β",0,1],["a",2,3],["7",4,5],["bc",6,7]]));
        let reply = record(&tx, input, "again", "e", 3, &valid)?;
        ensure!(reply["comparison"]["sample_seq"] == seq && reply["comparison"]["difference"] == 1.0);
        ensure!(reply["comparison"]["count"] == 4);
        let facts: i64 = tx.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind LIKE 'research.comparison%'", [RUN], |r| r.get(0),
        )?;
        ensure!(facts == 5, "a retry posted new evidence");
        tx.rollback()?;
        drop(db);
        std::fs::remove_dir_all(root)?;
        Ok(())
    }
}
