//! Probe imports, deadlines and write isolation in staged workspaces.
use super::*;

fn run_approved(cmd: &str, tw: &TempWorkspace) -> Result<ProbeReading, ObservationRefused> {
    let pin = approved_pin(cmd, &tw.workspace);
    run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        70,
    )
}

#[test]
fn staged_python_script_imports_sibling_module_read_only() {
    let tw = TempWorkspace::new("sibling-import");
    tw.write("pkg/team.py", "QUEUE = 9\n");
    tw.write(
        "pkg/run.py",
        r#"import json, team
try:
    open(team.__file__ + ".w", "w").write("bad")
    wrote = 1
except OSError:
    wrote = 0
print(json.dumps({"status": "running", "fields": {"queue": team.QUEUE, "wrote": wrote}}))
"#,
    );
    let reading = run_approved("python3 pkg/run.py", &tw).unwrap();
    assert_eq!(reading.observation.fields.get("queue"), Some(&9.0));
    assert_eq!(reading.observation.fields.get("wrote"), Some(&0.0));
    assert!(!tw.workspace.join("pkg/team.py.w").exists());
}

#[test]
fn sibling_import_through_symlink_out_of_workspace_is_refused() {
    let tw = TempWorkspace::new("sibling-symlink");
    let outside = fs::canonicalize(&tw.outside).unwrap().join("team.py");
    fs::write(&outside, "QUEUE = 9\n").unwrap();
    tw.write(
        "pkg/run.py",
        "import json, team\nprint(json.dumps({\"status\": \"running\", \"fields\": {\"queue\": team.QUEUE}}))\n",
    );
    symlink(&outside, tw.workspace.join("pkg/team.py")).unwrap();
    let err = run_approved("python3 pkg/run.py", &tw).unwrap_err();
    assert!(
        matches!(
            &err,
            ObservationRefused::ProbeFailed {
                error: ProbeObservationError::ProbeNonZeroExit { .. }
            }
        ),
        "{err:?}"
    );
}

#[test]
fn script_outside_workspace_is_still_refused_with_sibling_imports() {
    let tw = TempWorkspace::new("sibling-outside");
    let outside = fs::canonicalize(&tw.outside).unwrap().join("run.py");
    fs::write(&outside, "print(1)\n").unwrap();
    let cmd = format!("python3 {}", outside.display());
    assert!(matches!(
        compute_approval_pin(&cmd, Some(&tw.workspace)),
        Err(ProbeObservationError::ProbePathEscape { .. })
    ));
}

#[test]
fn probe_timeout_is_its_own_named_limit_under_journal_timeout() {
    assert_eq!(
        PROBE_DEFAULT_TIMEOUT,
        Duration::from_secs(engine_core::limits::PROBE_TIMEOUT_SECONDS)
    );
    assert_eq!(
        ProbeRunnerConfig::new(PathBuf::from("/")).timeout,
        PROBE_DEFAULT_TIMEOUT
    );
    // `journal_actor::JOURNAL_TIMEOUT` is 8 s; one ticker pass must finish well inside it.
    assert!(PROBE_PASS_BUDGET < Duration::from_secs(8));
    assert!(PROBE_DEFAULT_TIMEOUT <= PROBE_PASS_BUDGET);
}

#[test]
fn probe_that_writes_to_workspace_fails_with_command_run_hint() {
    let tw = TempWorkspace::new("write-hint");
    tw.write("probes/w.sh", "printf bad > out.txt\n");
    let err = run_approved("sh probes/w.sh", &tw).unwrap_err();
    let ObservationRefused::ProbeFailed { error } = err else {
        panic!("{err:?}");
    };
    let detail = error.failure_detail();
    assert!(
        detail.hint.is_some_and(|hint| hint.contains("command_run")),
        "{error:?}"
    );
    assert!(!tw.workspace.join("out.txt").exists());
}
