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

/// Prints the bytes a probe gets from each path under its folder; a closed one counts as none.
const READS_ALL: &str = r#"import json, os
seen = {}
for folder, _, names in os.walk("."):
    for name in names:
        try:
            seen[name.split(".")[0]] = len(open(os.path.join(folder, name)).read())
        except OSError:
            pass
for name in (".synth-notebook/page.json", "papers/.Synth-Evidence/deep.json", "Library/Application Support/Synth Code/Notebook/threads.json"):
    try:
        seen[os.path.basename(name).split(".")[0]] = len(open(name).read())
    except OSError:
        pass
print(json.dumps({"status": "running", "fields": {key: seen.get(key, 0) for key in ("page", "deep", "threads", "plain")}}))
"#;

#[test]
fn a_probe_reads_the_project_and_no_notebook() {
    let test = "monitors::probe_runner::tests::probe_workspace_tests::a_probe_reads_the_project_and_no_notebook";
    let Some(home) = std::env::var_os("PROBE_NOTEBOOK_CHILD") else {
        // The owner's notebook folder is found from HOME, so the case runs in a process of its own.
        let tw = TempWorkspace::new("notebook");
        let status = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", test])
            .current_dir(&tw.workspace)
            .env("HOME", &tw.workspace)
            .env("PROBE_NOTEBOOK_CHILD", &tw.root)
            .status()
            .unwrap();
        assert!(status.success(), "{test} failed in its child");
        return;
    };
    let root = PathBuf::from(home);
    let tw = TempWorkspace { workspace: root.join("workspace"), outside: root.join("outside"), root };
    // The project is the home folder here: only then does the owner's folder lie in the project.
    for name in [
        ".synth-notebook/page.json",
        "papers/.synth-evidence/deep.json",
        "Library/Application Support/Synth Code/Notebook/threads.json",
        "papers/plain.txt",
    ] {
        tw.write(name, "made up");
    }
    tw.write("run.py", READS_ALL);
    let reading = run_approved("python3 run.py", &tw).unwrap();
    let seen = ["page", "deep", "threads", "plain"].map(|name| reading.observation.fields.get(name).copied());
    assert_eq!(seen, [Some(0.0), Some(0.0), Some(0.0), Some(7.0)]);
}

#[test]
fn a_probe_runs_no_script_of_a_notebook_store() {
    let tw = TempWorkspace::new("notebook-script");
    tw.write("papers/.synth-notebook/page.json", "made up private line\n");
    assert!(matches!(
        compute_approval_pin("sh papers/.synth-notebook/page.json", Some(&tw.workspace)),
        Err(ProbeObservationError::ProbePathEscape { .. })
    ));
}
