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
