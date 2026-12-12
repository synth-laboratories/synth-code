//! Unit & OS-sandbox integration tests for `probe_runner` (SYN-6465), including planted negative controls.
#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::*;
use crate::monitors::model::{ObservationRefused, ProbeObservationError, SourceStatus};
use crate::monitors::store::{Approval, ProbeApprovalPin};
use std::fs::Permissions;
use std::os::unix::fs::symlink;
use std::process::Command;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

struct TempWorkspace {
    root: PathBuf,
    workspace: PathBuf,
    outside: PathBuf,
}

impl TempWorkspace {
    fn new(label: &str) -> Self {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!(
            "sc-probe-test-{label}-{}-{stamp}",
            std::process::id()
        ));
        let workspace = root.join("workspace");
        let outside = root.join("outside");
        fs::create_dir_all(&workspace).unwrap();
        fs::create_dir_all(&outside).unwrap();
        Self {
            root,
            workspace,
            outside,
        }
    }

    fn write(&self, rel: &str, body: &str) -> PathBuf {
        let path = self.workspace.join(rel);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(&path, body).unwrap();
        path
    }
}

impl Drop for TempWorkspace {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn approved_pin(cmd: &str, ws: &Path) -> ProbeApprovalPin {
    compute_approval_pin(cmd, Some(ws)).unwrap()
}

#[test]
fn unapproved_probe_never_spawns_process() {
    let tw = TempWorkspace::new("unapproved");
    let cmd = "/bin/sleep 30";
    let pin = approved_pin(cmd, &tw.workspace);
    let started = Instant::now();
    let res = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Pending,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        100,
    );
    assert_eq!(
        res,
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeNotApproved
        })
    );
    assert!(
        started.elapsed() < Duration::from_millis(500),
        "pending probe must refuse before spawn"
    );
}

#[test]
fn approved_probe_without_pin_is_refused_before_spawn() {
    let tw = TempWorkspace::new("missing-pin");
    let started = Instant::now();
    let res = run_probe(
        "/bin/sleep 30",
        ProbeAuth {
            approval: Approval::Approved,
            pin: None,
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        100,
    );
    assert_eq!(
        res,
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeNotApproved
        })
    );
    assert!(started.elapsed() < Duration::from_millis(500));
}

#[test]
fn tampered_command_post_approval_refused_before_spawn() {
    let tw = TempWorkspace::new("tamper-cmd");
    let pin = approved_pin("python3 -c 'print(1)'", &tw.workspace);
    let started = Instant::now();
    let res = run_probe(
        "/bin/sleep 30",
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        100,
    );
    assert!(matches!(
        res,
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeDigestMismatch {
                target: "command",
                ..
            }
        })
    ));
    assert!(started.elapsed() < Duration::from_millis(500));
}

#[test]
fn tampered_workspace_script_post_approval_refused_before_spawn() {
    let tw = TempWorkspace::new("tamper-script");
    tw.write("scripts/watch.sh", "printf '%s' '{\"fields\":{\"x\":1}}'\n");
    let cmd = "sh scripts/watch.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    assert_eq!(pin.script_path.as_deref(), Some("scripts/watch.sh"));
    assert!(pin.script_sha256.is_some());

    // Execute once before tamper: succeeds.
    let ok = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        100,
    )
    .unwrap();
    assert_eq!(ok.observation.fields.get("x"), Some(&1.0));

    // Tamper 1 byte after approval: must refuse before spawning (even if tampered body sleeps).
    tw.write("scripts/watch.sh", "sleep 30\n");
    let started = Instant::now();
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        200,
    );
    assert!(matches!(
        err,
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeDigestMismatch {
                target: "script",
                ..
            }
        })
    ));
    assert!(started.elapsed() < Duration::from_millis(500));
}

#[test]
fn command_parser_refuses_shell_injection_traversal_and_wrappers() {
    let bad_commands = [
        "",
        "   ",
        "echo hi; rm -rf /",
        "echo hi | cat",
        "echo hi && id",
        "echo hi > out",
        "cat < in",
        "echo `id`",
        "echo $(id)",
        "echo ${SECRET}",
        "echo 'unclosed",
        "echo \"unclosed",
        "echo trailing\\",
        "echo bad\nline",
        "echo bad\0nul",
        "env python3 -c 'print(1)'",
        "/usr/bin/env sh -c 'true'",
        "sh -s",
        "python3 -",
        "awk -fscript.awk",
    ];
    for cmd in bad_commands {
        let err = compute_approval_pin(cmd, None);
        assert!(
            matches!(err, Err(ProbeObservationError::ProbeCommandInvalid { .. })),
            "expected ProbeCommandInvalid for {cmd:?}, got {err:?}"
        );
    }
    for escape in ["cat ../secret", "python3 sub/../../evil.py", "./../run.sh"] {
        assert!(
            matches!(
                compute_approval_pin(escape, None),
                Err(ProbeObservationError::ProbePathEscape { .. })
            ),
            "expected ProbePathEscape for {escape:?}"
        );
    }
    let too_many = format!("echo {}", vec!["a"; PROBE_ARGS_MAX].join(" "));
    assert!(matches!(
        compute_approval_pin(&too_many, None),
        Err(ProbeObservationError::ProbeCommandInvalid { .. })
    ));
    // Git revision range `main..HEAD` is NOT a parent-dir traversal component.
    assert!(compute_approval_pin("git log main..HEAD", None).is_ok());
}

#[test]
fn symlink_script_outside_path_oversize_and_cwd_escape_are_refused() {
    let tw = TempWorkspace::new("paths");
    let secret_script = tw.outside.join("escape.py");
    fs::write(&secret_script, "print('{}')\n").unwrap();
    symlink(&secret_script, tw.workspace.join("link.py")).unwrap();
    assert!(matches!(
        compute_approval_pin("python3 link.py", Some(&tw.workspace)),
        Err(ProbeObservationError::ProbePathEscape { .. })
    ));
    let abs_outside = format!("python3 {}", secret_script.display());
    assert!(matches!(
        compute_approval_pin(&abs_outside, Some(&tw.workspace)),
        Err(ProbeObservationError::ProbePathEscape { .. })
    ));
    assert!(matches!(
        compute_approval_pin("python3 missing.py", Some(&tw.workspace)),
        Err(ProbeObservationError::ProbeScriptInvalid { .. })
    ));
    let big = "x".repeat(PROBE_SCRIPT_BYTES_MAX + 1);
    tw.write("huge.py", &big);
    assert!(matches!(
        compute_approval_pin("python3 huge.py", Some(&tw.workspace)),
        Err(ProbeObservationError::ProbeScriptInvalid { cause, .. }) if cause == "script_too_large"
    ));

    // Symlinked directory in `relative_cwd` and `..` traversal both fail closed.
    symlink(&tw.outside, tw.workspace.join("dirlink")).unwrap();
    let cmd = "python3 -c 'print(1)'";
    let pin = approved_pin(cmd, &tw.workspace);
    for bad_cwd in [
        PathBuf::from("../outside"),
        PathBuf::from("dirlink"),
        tw.outside.clone(),
    ] {
        let mut cfg = ProbeRunnerConfig::new(tw.workspace.clone());
        cfg.relative_cwd = Some(bad_cwd.clone());
        let res = run_probe(
            cmd,
            ProbeAuth {
                approval: Approval::Approved,
                pin: Some(&pin),
            },
            &cfg,
            1,
        );
        assert!(
            matches!(
                res,
                Err(ObservationRefused::ProbeFailed {
                    error: ProbeObservationError::ProbePathEscape { .. }
                })
            ),
            "expected ProbePathEscape for cwd={bad_cwd:?}, got {res:?}"
        );
    }
}

#[test]
fn secret_env_vars_are_stripped_inside_probe_process() {
    const TEST: &str =
        "monitors::probe_runner::tests::secret_env_vars_are_stripped_inside_probe_process";
    if std::env::var_os("SYNTH_PROBE_SECRET_CANARY").is_none() {
        let output = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", TEST])
            .env("SYNTH_PROBE_SECRET_CANARY", "super-secret-canary-value")
            .env("LINEAR_API_KEY", "lin_secret_test")
            .env("OPENAI_API_KEY", "sk_secret_test")
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            output.status.success(),
            "child test failed:\n{stdout}\n{stderr}"
        );
        assert!(stdout.contains("1 passed"), "child ran no test: {stdout}");
        return;
    }
    let tw = TempWorkspace::new("env-strip");
    tw.write(
        "check_env.sh",
        "#!/bin/sh\nset -eu\ntest -z \"${SYNTH_PROBE_SECRET_CANARY:-}\"\ntest -z \"${LINEAR_API_KEY:-}\"\ntest -z \"${OPENAI_API_KEY:-}\"\ntest -z \"${HOME:-}\"\ntest \"$PATH\" = \"/usr/bin:/bin\"\ntest \"$LC_ALL\" = \"C\"\ntest -n \"$TMPDIR\"\nprintf '{\"counts\":{\"sh_clean\":1}}'\n",
    );
    let sh_cmd = "sh check_env.sh";
    let sh_pin = approved_pin(sh_cmd, &tw.workspace);
    let sh_reading = run_probe(
        sh_cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&sh_pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        43,
    )
    .unwrap();
    assert_eq!(sh_reading.observation.counts.get("sh_clean"), Some(&1));
}

#[test]
fn sandbox_denies_workspace_write_tmpdir_write_outside_read_and_network() {
    let tw = TempWorkspace::new("sandbox-ro");
    tw.write("data.json", r#"{"queue": 7}"#);
    let outside_secret = fs::canonicalize(&tw.outside).unwrap().join("secret.txt");
    fs::write(&outside_secret, "top-secret").unwrap();
    // A real listener makes the network assertion independent of public egress.
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    // Resolve distro alternatives before entering the sandbox, which omits /etc.
    let netcat = fs::canonicalize("/usr/bin/nc").expect("resolve the netcat fixture");
    assert!(
        Command::new(&netcat)
            .args(["-w", "1", "-z", "127.0.0.1", &port.to_string()])
            .status()
            .unwrap()
            .success(),
        "the unsandboxed listener must be reachable"
    );
    let script = format!(
        r#"set -eu
test "$(cat data.json)" = '{{"queue": 7}}'
if (printf bad > mutated.txt); then exit 11; fi
if (printf bad > "$TMPDIR/mut.txt"); then exit 12; fi
if cat {outside:?}; then exit 13; fi
test -x {netcat:?}
if {netcat:?} -w 1 -z 127.0.0.1 {port}; then
    exit 14
else
    test "$?" -eq 1
fi
printf '%s' '{{"status":"running","fields":{{"queue":7}}}}'
"#,
        outside = outside_secret.to_string_lossy(),
        netcat = netcat.to_string_lossy(),
    );
    tw.write("probes/ro.sh", &script);
    let cmd = "sh probes/ro.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let reading = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        10,
    )
    .unwrap();
    assert_eq!(reading.observation.fields.get("queue"), Some(&7.0));
    assert!(!tw.workspace.join("mutated.txt").exists());
}

#[test]
fn direct_executable_workspace_script_runs_sandboxed_and_pins_digest() {
    let tw = TempWorkspace::new("direct-exec");
    let script = tw.write(
        "probes/check.sh",
        "#!/bin/sh\nprintf '{\"status\":\"finished\",\"fields\":{\"ok\":1}}'\n",
    );
    fs::set_permissions(&script, Permissions::from_mode(0o755)).unwrap();
    let cmd = "./probes/check.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let reading = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        50,
    )
    .unwrap();
    assert_eq!(reading.observation.status, SourceStatus::Finished);
    assert_eq!(reading.observation.fields.get("ok"), Some(&1.0));

    tw.write(
        "probes/check.sh",
        "#!/bin/sh\nprintf '{\"status\":\"finished\",\"fields\":{\"ok\":2}}'\n",
    );
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        60,
    );
    assert!(matches!(
        err,
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeDigestMismatch {
                target: "script",
                ..
            }
        })
    ));
}

#[test]
fn runaway_sleep_probe_is_killed_at_timeout_with_group_cleanup() {
    let tw = TempWorkspace::new("timeout");
    let cmd = "sh -c 'sleep 30 & sleep 30'";
    let pin = approved_pin(cmd, &tw.workspace);
    let mut cfg = ProbeRunnerConfig::new(tw.workspace.clone());
    cfg.timeout = Duration::from_millis(150);
    let started = Instant::now();
    let res = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &cfg,
        100,
    );
    match res {
        Err(ObservationRefused::ProbeFailed {
            error:
                ProbeObservationError::ProbeTimeout {
                    timeout_ms: 150,
                    group_killed: true,
                    elapsed_ms,
                },
        }) => assert!(elapsed_ms >= 150, "elapsed {elapsed_ms} below timeout"),
        other => panic!("expected ProbeTimeout, got {other:?}"),
    }
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "timeout overran: {:?}",
        started.elapsed()
    );
}

#[test]
fn oversized_stdout_refused_fail_closed_and_chatty_stderr_never_deadlocks() {
    let tw = TempWorkspace::new("oversize");
    let payload = r#"{"digest":"abcdef"}"#;
    tw.write("payload.json", payload);
    let cmd = "cat payload.json";
    let pin = approved_pin(cmd, &tw.workspace);
    let mut exact = ProbeRunnerConfig::new(tw.workspace.clone());
    exact.max_stdout_bytes = payload.len();
    assert!(
        run_probe(
            cmd,
            ProbeAuth {
                approval: Approval::Approved,
                pin: Some(&pin)
            },
            &exact,
            1
        )
        .is_ok()
    );

    let mut over = ProbeRunnerConfig::new(tw.workspace.clone());
    over.max_stdout_bytes = payload.len() - 1;
    assert_eq!(
        run_probe(
            cmd,
            ProbeAuth {
                approval: Approval::Approved,
                pin: Some(&pin)
            },
            &over,
            1
        ),
        Err(ObservationRefused::ProbeFailed {
            error: ProbeObservationError::ProbeOutputTooLarge {
                max_bytes: payload.len() - 1
            }
        })
    );

    tw.write(
        "noisy.sh",
        "set -eu\nhead -c 131072 /dev/zero | tr '\\000' e >&2\nprintf '%s' '{\"fields\":{\"v\":3}}'\n",
    );
    let noisy_cmd = "sh noisy.sh";
    let noisy_pin = approved_pin(noisy_cmd, &tw.workspace);
    let ok = run_probe(
        noisy_cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&noisy_pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        2,
    )
    .unwrap();
    assert_eq!(ok.observation.fields.get("v"), Some(&3.0));
}

#[test]
fn nonzero_exit_does_not_fabricate_zero_and_sanitizes_stderr() {
    let tw = TempWorkspace::new("nonzero");
    tw.write(
        "fail.sh",
        "printf 'first line\\nboom\\twith\\007bell\\n' >&2\nexit 7\n",
    );
    let cmd = "sh fail.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        99,
    );
    match err {
        Err(ObservationRefused::ProbeFailed {
            error:
                ProbeObservationError::ProbeNonZeroExit {
                    exit_code: Some(7),
                    signal: None,
                    stderr_preview,
                    stderr_tail,
                },
        }) => {
            assert_eq!(stderr_preview, "boom with bell");
            assert_eq!(
                stderr_tail,
                vec!["first line".to_owned(), "boom with bell".to_owned()]
            );
        }
        other => panic!("expected ProbeNonZeroExit(7), got {other:?}"),
    }
}

#[test]
fn nonzero_exit_keeps_last_twenty_stderr_lines_within_byte_bound() {
    use crate::monitors::probe_stderr::{PROBE_STDERR_TAIL_BYTES_MAX, PROBE_STDERR_TAIL_LINES_MAX};
    let tw = TempWorkspace::new("tail30");
    tw.write(
        "fail30.sh",
        "i=1\nwhile [ $i -le 30 ]; do echo \"line $i\" >&2; i=$((i+1)); done\nexit 1\n",
    );
    let cmd = "sh fail30.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        99,
    );
    let Err(ObservationRefused::ProbeFailed {
        error:
            ProbeObservationError::ProbeNonZeroExit {
                exit_code: Some(1),
                signal: None,
                stderr_tail,
                ..
            },
    }) = err
    else {
        panic!("expected ProbeNonZeroExit(1), got {err:?}");
    };
    assert_eq!(stderr_tail.len(), PROBE_STDERR_TAIL_LINES_MAX);
    assert_eq!(stderr_tail.first().map(String::as_str), Some("line 11"));
    assert_eq!(stderr_tail.last().map(String::as_str), Some("line 30"));
    assert!(stderr_tail.iter().map(String::len).sum::<usize>() <= PROBE_STDERR_TAIL_BYTES_MAX);
}

#[test]
fn signal_killed_probe_records_signal() {
    let tw = TempWorkspace::new("sigkill");
    tw.write("die.sh", "echo dying >&2\nkill -9 $$\n");
    let cmd = "sh die.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        99,
    );
    match err {
        // Direct child killed: `signal`. Under a wrapping sandbox shell the kill surfaces as the
        // shell convention 128 + 9; either way the failure keeps the stderr before death.
        Err(ObservationRefused::ProbeFailed {
            error:
                ProbeObservationError::ProbeNonZeroExit {
                    exit_code: None | Some(137),
                    signal,
                    stderr_tail,
                    ..
                },
        }) if signal.is_none_or(|signal| signal == 9) => {
            assert_eq!(stderr_tail, vec!["dying".to_owned()])
        }
        other => panic!("expected signal 9 or exit 137, got {other:?}"),
    }
}

#[test]
fn stderr_with_fake_token_is_redacted() {
    let tw = TempWorkspace::new("redact");
    // Assemble the synthetic token so the fixture still exercises the redactor's full pattern.
    let fake_token = concat!("sk-", "FAKEfake1234567890abcd");
    let script = format!("echo 'auth failed for {fake_token}' >&2\necho 'API_TOKEN=hunter2hunter2' >&2\nexit 1\n");
    tw.write("leak.sh", &script);
    let cmd = "sh leak.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        99,
    );
    let Err(ObservationRefused::ProbeFailed {
        error:
            ProbeObservationError::ProbeNonZeroExit {
                stderr_tail,
                stderr_preview,
                ..
            },
    }) = err
    else {
        panic!("expected ProbeNonZeroExit, got {err:?}");
    };
    let joined = format!("{stderr_preview}\n{}", stderr_tail.join("\n"));
    assert!(!joined.contains(fake_token), "{joined}");
    assert!(!joined.contains("hunter2"), "{joined}");
    assert_eq!(
        stderr_tail,
        vec![
            "auth failed for [redacted]".to_owned(),
            "API_TOKEN=[redacted]".to_owned()
        ]
    );
}

#[test]
fn chatty_probe_keeps_true_stderr_tail_past_input_cap() {
    let line = "noise-".repeat(16);
    let lines = PROBE_STDERR_BYTES_MAX / line.len() + 64;
    let tw = TempWorkspace::new("chatty");
    tw.write(
        "chatty.sh",
        &format!(
            "echo 'head line' >&2\ni=0\nwhile [ $i -lt {lines} ]; do echo '{line}' >&2; i=$((i+1)); done\necho 'final line' >&2\nexit 3\n"
        ),
    );
    let cmd = "sh chatty.sh";
    let pin = approved_pin(cmd, &tw.workspace);
    let err = run_probe(
        cmd,
        ProbeAuth {
            approval: Approval::Approved,
            pin: Some(&pin),
        },
        &ProbeRunnerConfig::new(tw.workspace.clone()),
        99,
    );
    let Err(ObservationRefused::ProbeFailed {
        error:
            ProbeObservationError::ProbeNonZeroExit {
                exit_code: Some(3),
                stderr_preview,
                stderr_tail,
                ..
            },
    }) = err
    else {
        panic!("expected ProbeNonZeroExit(3), got {err:?}");
    };
    assert_eq!(stderr_preview, "final line");
    assert_eq!(stderr_tail.last().map(String::as_str), Some("final line"));
    assert!(
        !stderr_tail.iter().any(|kept| kept == "head line"),
        "prefix kept instead of tail"
    );
}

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
