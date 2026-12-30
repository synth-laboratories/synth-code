//! OS read-only, network-denied sandbox wrapping and process-group custody for probes (SYN-6465).
use super::super::model::ProbeObservationError;
use super::super::probe_stderr::{redact_line, stderr_tail};
use super::probe_command::ScriptOperand;
use super::{PROBE_STDERR_BYTES_MAX, SAFE_PATH, VerifiedScript, is_executable_file, sanitize_line};
use crate::child_deadline::{Exit, Output, read_output, wait_exit};
use std::ffi::OsString;
use std::fs::{self, DirBuilder, OpenOptions, Permissions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStderr, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
#[cfg(target_os = "linux")]
use super::socket_filter::SOCKET_FILTER;
use std::thread;
use std::time::{Duration, Instant};

const GROUP_CLEANUP_WAIT: Duration = Duration::from_millis(500);
const GROUP_CLEANUP_POLL: Duration = Duration::from_millis(5);
const STDERR_DRAIN_CHUNK: usize = 1_024;
const DIR_CREATE_ATTEMPTS_MAX: usize = engine_core::limits::DIR_CREATE_ATTEMPTS_MAX;

/// Linux `ENOSYS` is `38` (`0x26`) on both x86_64 and aarch64, whereas macOS `ENOSYS` is `78`
/// (`0x4e`, which Linux interprets as `EREMCHG`).
#[cfg(any(target_os = "linux", test))]
const LINUX_ENOSYS: u8 = 0x26;
#[cfg(any(target_os = "linux", test))]
const MACOS_ENOSYS: u8 = 0x4e;
#[cfg(any(target_os = "linux", test))]
const BPF_INSN_BYTES: usize = 8;
#[cfg(any(target_os = "linux", test))]
const BPF_RET_ERRNO_MACOS_ENOSYS: [u8; BPF_INSN_BYTES] =
    [0x06, 0x00, 0x00, 0x00, MACOS_ENOSYS, 0x00, 0x05, 0x00];
#[cfg(any(target_os = "linux", test))]
const BPF_RET_ERRNO_LINUX_ENOSYS: [u8; BPF_INSN_BYTES] =
    [0x06, 0x00, 0x00, 0x00, LINUX_ENOSYS, 0x00, 0x05, 0x00];

/// Normalize `SECCOMP_RET_ERRNO | ENOSYS` instructions in a BPF socket filter to Linux `ENOSYS`
/// (`0x26` / 38) so bytecode generated on macOS (`0x4e`) never returns Linux `EREMCHG`.
#[cfg(any(target_os = "linux", test))]
fn linux_enosys_socket_filter(rules: &[u8]) -> Vec<u8> {
    assert_eq!(
        rules.len() % BPF_INSN_BYTES,
        0,
        "seccomp BPF filter must be 8-byte instruction aligned"
    );
    let mut normalized = Vec::with_capacity(rules.len());
    for insn in rules.chunks_exact(BPF_INSN_BYTES) {
        if insn == BPF_RET_ERRNO_MACOS_ENOSYS {
            normalized.extend_from_slice(&BPF_RET_ERRNO_LINUX_ENOSYS);
        } else {
            normalized.extend_from_slice(insn);
        }
    }
    normalized
}

#[cfg(target_os = "macos")]
const SANDBOX_EXEC_BIN: &str = "/usr/bin/sandbox-exec";
#[cfg(target_os = "linux")]
const BWRAP_BIN: &str = "/usr/bin/bwrap";
/// Bubblewrap reads its filter from a descriptor, which a shell can open for it.
#[cfg(target_os = "linux")]
const START_WITH_FILTER: &str = "exec 9<\"$1\" && shift && exec \"$@\"";

#[cfg(target_os = "macos")]
const MAC_SEATBELT_PROFILE: &str = r#"(version 1)
(deny default)
(allow process-fork process-exec)
(allow sysctl-read)
(allow file-read*
  (subpath "/System")
  (subpath "/usr")
  (subpath "/bin")
  (subpath "/Library/Developer/CommandLineTools")
  (subpath "/Library/Apple")
  (subpath "/private/var/db/timezone")
  (subpath (param "workspace"))
  (subpath (param "staged"))
  (subpath (param "tmpdir"))
  (literal "/")
  (literal "/dev/null")
  (literal "/dev/urandom")
  (literal "/dev/zero"))
(allow file-read-metadata)
(allow file-write-data (literal "/dev/null"))
(deny file-read* (regex #"/([.][sS][yY][nN][tT][hH]-[nN][oO][tT][eE][bB][oO][oO][kK]|[.][sS][yY][nN][tT][hH]-[eE][vV][iI][dD][eE][nN][cC][eE])/"))
(deny file-read-data file-read-xattr file-write* (regex #"/([.][sS][yY][nN][tT][hH]-[nN][oO][tT][eE][bB][oO][oO][kK]|[.][sS][yY][nN][tT][hH]-[eE][vV][iI][dD][eE][nN][cC][eE])(/|$)"))
"#;

fn private_file(path: &Path) -> io::Result<fs::File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
}

static NEXT_PROBE_NONCE: AtomicU64 = AtomicU64::new(1);

/// Private per-invocation staging and empty read-only `TMPDIR`; removed on drop.
pub(super) struct EphemeralProbeDir {
    root: PathBuf,
    tmpdir: PathBuf,
    staged_dir: PathBuf,
    staged_script: Option<PathBuf>,
}

impl EphemeralProbeDir {
    pub(super) fn create(script: Option<&VerifiedScript>) -> Result<Self, ProbeObservationError> {
        let spawn_err = |err: io::Error| ProbeObservationError::ProbeSpawnFailed {
            cause: sanitize_line(&err.to_string()),
        };
        let mut created_root = None;
        for _ in 0..DIR_CREATE_ATTEMPTS_MAX {
            let nonce = NEXT_PROBE_NONCE.fetch_add(1, Ordering::Relaxed);
            let candidate =
                std::env::temp_dir().join(format!("sc-probe-{}-{nonce}", std::process::id()));
            match DirBuilder::new().mode(0o700).create(&candidate) {
                Ok(()) => {
                    created_root = Some(candidate);
                    break;
                }
                Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(err) => return Err(spawn_err(err)),
            }
        }
        let root = created_root.ok_or_else(|| {
            spawn_err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "probe_temp_dir_exhausted",
            ))
        })?;
        let root_real = fs::canonicalize(&root).map_err(spawn_err)?;
        let (tmpdir, staged_dir) = (root_real.join("tmp"), root_real.join("staged"));
        DirBuilder::new().mode(0o700).create(&tmpdir).map_err(spawn_err)?;
        DirBuilder::new().mode(0o700).create(&staged_dir).map_err(spawn_err)?;
        let mut guard = Self {
            root: root_real,
            tmpdir,
            staged_dir,
            staged_script: None,
        };
        if let Some(verified) = script {
            let file_path = guard.staged_dir.join("probe_script");
            let mut file = private_file(&file_path).map_err(spawn_err)?;
            file.write_all(&verified.bytes).map_err(spawn_err)?;
            file.sync_all().map_err(spawn_err)?;
            drop(file);
            fs::set_permissions(&file_path, Permissions::from_mode(0o500)).map_err(spawn_err)?;
            guard.staged_script = Some(file_path);
        }
        fs::set_permissions(&guard.tmpdir, Permissions::from_mode(0o500)).map_err(spawn_err)?;
        fs::set_permissions(&guard.staged_dir, Permissions::from_mode(0o500)).map_err(spawn_err)?;
        Ok(guard)
    }
}

impl Drop for EphemeralProbeDir {
    fn drop(&mut self) {
        let _ = fs::set_permissions(&self.tmpdir, Permissions::from_mode(0o700));
        let _ = fs::set_permissions(&self.staged_dir, Permissions::from_mode(0o700));
        if let Some(script) = &self.staged_script {
            let _ = fs::set_permissions(script, Permissions::from_mode(0o700));
        }
        let _ = fs::remove_dir_all(&self.root);
    }
}

#[cfg(target_os = "macos")]
pub(super) fn build_sandboxed_command(
    workspace_real: &Path,
    closed: &[PathBuf],
    rel_cwd: Option<&str>,
    ephemeral: &EphemeralProbeDir,
    argv: &[String],
    resolved_prog: Option<&Path>,
    script_op: Option<&ScriptOperand>,
    verified_script: Option<&VerifiedScript>,
) -> Result<Command, ProbeObservationError> {
    if !is_executable_file(Path::new(SANDBOX_EXEC_BIN)) {
        return Err(ProbeObservationError::ProbeSandboxUnavailable {
            platform: "macos",
            cause: "sandbox_exec_missing".to_owned(),
        });
    }
    let cwd = match rel_cwd {
        Some(rel) if !rel.is_empty() => workspace_real.join(rel),
        _ => workspace_real.to_path_buf(),
    };
    let inner = inner_argv(
        argv,
        resolved_prog,
        script_op,
        ephemeral.staged_script.as_deref(),
    )?;
    let mut cmd = Command::new(SANDBOX_EXEC_BIN);
    let mut profile = MAC_SEATBELT_PROFILE.to_owned();
    if let Some(framework) =
        resolved_prog.and_then(super::probe_macos_python::framework_for_executable)
    {
        cmd.arg("-D").arg(param_kv("python_framework=", framework));
        // Keep the grant limited to the interpreter's selected framework, not its Xcode bundle.
        profile.push_str(concat!(
            r#"(allow file-read* (subpath (param "python_framework")))"#,
            "\n",
        ));
    }
    for (index, folder) in closed.iter().enumerate() {
        cmd.arg("-D").arg(param_kv(&format!("closed{index}="), folder));
        profile.push_str(&format!(
            "(deny file-read-data file-read-xattr (subpath (param \"closed{index}\")))\n"
        ));
    }
    cmd.args([
        OsString::from("-D"),
        param_kv("workspace=", workspace_real),
        OsString::from("-D"),
        param_kv("staged=", &ephemeral.staged_dir),
        OsString::from("-D"),
        param_kv("tmpdir=", &ephemeral.tmpdir),
        OsString::from("-p"),
        OsString::from(profile),
    ])
    .args(inner)
    .current_dir(&cwd)
    .env_clear()
    .env("PATH", SAFE_PATH)
    .env("LC_ALL", "C")
    .env("TMPDIR", &ephemeral.tmpdir);
    if let Some(verified) = verified_script {
        cmd.env("PYTHONPATH", workspace_real.join(verified.source_dir()));
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    Ok(cmd)
}

#[cfg(target_os = "macos")]
fn param_kv(prefix: &str, path: &Path) -> OsString {
    let mut out = OsString::from(prefix);
    out.push(path.as_os_str());
    out
}

#[cfg(target_os = "linux")]
pub(super) fn build_sandboxed_command(
    workspace_real: &Path,
    closed: &[PathBuf],
    rel_cwd: Option<&str>,
    ephemeral: &EphemeralProbeDir,
    argv: &[String],
    resolved_prog: Option<&Path>,
    script_op: Option<&ScriptOperand>,
    verified_script: Option<&VerifiedScript>,
) -> Result<Command, ProbeObservationError> {
    if !is_executable_file(Path::new(BWRAP_BIN)) {
        return Err(ProbeObservationError::ProbeSandboxUnavailable {
            platform: "linux",
            cause: "bwrap_missing".to_owned(),
        });
    }
    let chdir = match rel_cwd {
        Some(rel) if !rel.is_empty() => format!("/workspace/{rel}"),
        _ => "/workspace".to_owned(),
    };
    let mut cmd = match SOCKET_FILTER {
        Some(rules) => {
            let path = ephemeral.root.join("socket_filter");
            let rules = linux_enosys_socket_filter(rules);
            fs::write(&path, rules).map_err(|err| ProbeObservationError::ProbeSpawnFailed {
                cause: sanitize_line(&err.to_string()),
            })?;
            let mut started = Command::new("/bin/sh");
            started
                .args(["-c", START_WITH_FILTER, "sh"])
                .arg(path)
                .args([BWRAP_BIN, "--seccomp", "9"]);
            started
        }
        None => Command::new(BWRAP_BIN),
    };
    cmd.args([
        "--unshare-all",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ])
    .args([
        OsString::from("--ro-bind"),
        ephemeral.tmpdir.as_os_str().to_owned(),
        OsString::from("/tmp"),
    ])
    .args([
        OsString::from("--ro-bind"),
        workspace_real.as_os_str().to_owned(),
        OsString::from("/workspace"),
    ]);
    let mounted_script = match (&ephemeral.staged_script, verified_script) {
        (Some(staged), Some(verified)) => {
            let target = PathBuf::from(format!("/workspace/{}", verified.rel_path));
            cmd.args([
                OsString::from("--ro-bind"),
                staged.as_os_str().to_owned(),
                target.as_os_str().to_owned(),
            ]);
            Some(target)
        }
        _ => None,
    };
    for sys_dir in ["/usr", "/bin", "/lib", "/lib64"] {
        if Path::new(sys_dir).exists() {
            cmd.args(["--ro-bind", sys_dir, sys_dir]);
        }
    }
    // After the script, so that no mount opens a notebook again.
    for folder in closed.iter().filter_map(|folder| folder.strip_prefix(workspace_real).ok()) {
        // One labelled file, or a whole folder.
        if workspace_real.join(folder).is_file() {
            cmd.args(["--ro-bind", "/dev/null"]);
        } else {
            cmd.arg("--tmpfs");
        }
        cmd.arg(Path::new("/workspace").join(folder));
    }
    let inner = inner_argv(argv, resolved_prog, script_op, mounted_script.as_deref())?;
    cmd.args([
        "--chdir",
        &chdir,
        "--clearenv",
        "--setenv",
        "PATH",
        SAFE_PATH,
        "--setenv",
        "LC_ALL",
        "C",
        "--setenv",
        "TMPDIR",
        "/tmp",
    ]);
    // After `--clearenv`, which bwrap applies in argument order.
    if let Some(verified) = verified_script {
        let import_dir = match verified.source_dir() {
            "" => "/workspace".to_owned(),
            dir => format!("/workspace/{dir}"),
        };
        cmd.args(["--setenv", "PYTHONPATH", &import_dir]);
    }
    cmd.arg("--")
        .args(inner)
        .current_dir(workspace_real)
        .env_clear()
        .env("PATH", SAFE_PATH)
        .env("LC_ALL", "C")
        .env("TMPDIR", "/tmp")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    Ok(cmd)
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
pub(super) fn build_sandboxed_command(
    _workspace_real: &Path,
    _closed: &[PathBuf],
    _rel_cwd: Option<&str>,
    _ephemeral: &EphemeralProbeDir,
    _argv: &[String],
    _resolved_prog: Option<&Path>,
    _script_op: Option<&ScriptOperand>,
    _verified_script: Option<&VerifiedScript>,
) -> Result<Command, ProbeObservationError> {
    Err(ProbeObservationError::ProbeSandboxUnavailable {
        platform: std::env::consts::OS,
        cause: "unsupported_platform".to_owned(),
    })
}

fn inner_argv(
    argv: &[String],
    resolved_prog: Option<&Path>,
    script_op: Option<&ScriptOperand>,
    script_target: Option<&Path>,
) -> Result<Vec<OsString>, ProbeObservationError> {
    let mut inner = Vec::with_capacity(argv.len());
    match (script_op, script_target, resolved_prog) {
        (Some(op), Some(target), _) if op.is_executable => {
            inner.push(target.as_os_str().to_owned());
            inner.extend(argv[1..].iter().map(OsString::from));
        }
        (Some(op), Some(target), Some(prog)) => {
            inner.push(prog.as_os_str().to_owned());
            for (idx, arg) in argv.iter().enumerate().skip(1) {
                let item = if idx == op.arg_index {
                    target.as_os_str().to_owned()
                } else {
                    OsString::from(arg)
                };
                inner.push(item);
            }
        }
        (_, _, Some(prog)) => {
            inner.push(prog.as_os_str().to_owned());
            inner.extend(argv[1..].iter().map(OsString::from));
        }
        _ => {
            return Err(ProbeObservationError::ProbeCommandInvalid {
                cause: "missing_resolved_executable".to_owned(),
            });
        }
    }
    Ok(inner)
}

struct ProcessGroupGuard {
    child: Child,
    pgid: Option<i32>,
    reaped: bool,
}

impl ProcessGroupGuard {
    fn new(child: Child) -> Self {
        let pgid = i32::try_from(child.id()).ok().filter(|&id| id > 1);
        Self {
            child,
            pgid,
            reaped: false,
        }
    }

    fn kill_and_reap(&mut self) -> bool {
        if let Some(pgid) = self.pgid {
            // SAFETY: `pgid > 1` is the child's isolated process group created by `process_group(0)`.
            let _ = unsafe { libc::kill(-pgid, libc::SIGKILL) };
        }
        if !self.reaped {
            let _ = self.child.kill();
            let _ = self.child.wait();
            self.reaped = true;
        }
        if let Some(pgid) = self.pgid {
            // Second pass closes any fork race right before the group leader exited.
            // SAFETY: `pgid > 1` belonged to this probe's isolated process group.
            let _ = unsafe { libc::kill(-pgid, libc::SIGKILL) };
            return wait_group_absent(pgid);
        }
        true
    }

    fn finish_and_sweep(&mut self) -> io::Result<ExitStatus> {
        let status = self.child.wait()?;
        self.reaped = true;
        if let Some(pgid) = self.pgid {
            // SAFETY: `pgid > 1` belongs exclusively to this probe invocation's process group.
            let _ = unsafe { libc::kill(-pgid, libc::SIGKILL) };
            let _ = wait_group_absent(pgid);
        }
        Ok(status)
    }
}

impl Drop for ProcessGroupGuard {
    fn drop(&mut self) {
        if !self.reaped {
            let _ = self.kill_and_reap();
        }
    }
}

fn wait_group_absent(pgid: i32) -> bool {
    let deadline = Instant::now() + GROUP_CLEANUP_WAIT;
    loop {
        if group_is_absent(pgid) {
            return true;
        }
        if Instant::now() >= deadline {
            return false;
        }
        // SAFETY: `pgid > 1` is this probe's process group; re-signal any straggler while waiting.
        let _ = unsafe { libc::kill(-pgid, libc::SIGKILL) };
        thread::sleep(GROUP_CLEANUP_POLL);
    }
}

fn group_is_absent(pgid: i32) -> bool {
    // SAFETY: signal 0 checks process-group existence without sending a signal; `pgid > 1`.
    let rc = unsafe { libc::kill(-pgid, 0) };
    if rc == -1 && io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH) {
        return true;
    }
    #[cfg(target_os = "linux")]
    if linux_group_has_no_live_tasks(pgid) {
        return true;
    }
    false
}

/// On Linux inside container PID namespaces, a `SIGKILL`ed `bwrap` descendant reparented to an
/// unreaping subreaper stays visible to `kill(-pgid, 0)` as a zombie (`Z`/`X`) after exiting.
/// Returns `true` only when `/proc` is readable and zero non-zombie members remain in `pgid`.
#[cfg(target_os = "linux")]
fn linux_group_has_no_live_tasks(pgid: i32) -> bool {
    let Ok(entries) = fs::read_dir("/proc") else {
        return false;
    };
    let mut saw_any = false;
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(text) = name.to_str() else {
            continue;
        };
        if !text.bytes().all(|b| b.is_ascii_digit()) {
            continue;
        }
        let Ok(stat) = fs::read_to_string(entry.path().join("stat")) else {
            continue;
        };
        saw_any = true;
        let Some((_, rest)) = stat.rsplit_once(") ") else {
            continue;
        };
        let mut fields = rest.split_ascii_whitespace();
        let Some(state) = fields.next() else {
            continue;
        };
        let _ppid = fields.next();
        let Some(pgrp) = fields.next().and_then(|raw| raw.parse::<i32>().ok()) else {
            continue;
        };
        if pgrp == pgid && !matches!(state, "Z" | "X" | "x") {
            return false;
        }
    }
    saw_any
}

fn spawn_stderr_reader(mut stderr: ChildStderr) -> io::Result<thread::JoinHandle<Vec<u8>>> {
    thread::Builder::new()
        .name("probe-stderr-read".into())
        .spawn(move || {
            let mut kept = Vec::new();
            let mut chunk = [0_u8; STDERR_DRAIN_CHUNK];
            while let Ok(read) = stderr.read(&mut chunk) {
                if read == 0 {
                    break;
                }
                keep_tail(&mut kept, &chunk[..read], PROBE_STDERR_BYTES_MAX);
            }
            kept
        })
}

/// Append `bytes` to `kept`, then drop the oldest bytes so at most `cap` remain: a chatty
/// probe's failure detail is its last output, not the start of a kept prefix (SYN-6709).
fn keep_tail(kept: &mut Vec<u8>, bytes: &[u8], cap: usize) {
    kept.extend_from_slice(bytes);
    if kept.len() > cap {
        let excess = kept.len() - cap;
        kept.drain(..excess);
        // The cut lands mid-line: drop that fragment so a token missing its prefix is
        // never kept unredacted.
        if let Some(newline) = kept.iter().position(|byte| *byte == b'\n') {
            kept.drain(..=newline);
        }
    }
}

pub(super) fn execute_bounded(
    cmd: &mut Command,
    timeout: Duration,
    max_stdout_bytes: usize,
) -> Result<Vec<u8>, ProbeObservationError> {
    let timeout_ms = u64::try_from(timeout.as_millis()).unwrap_or(u64::MAX);
    let spawn_err = |err: io::Error| ProbeObservationError::ProbeSpawnFailed {
        cause: sanitize_line(&err.to_string()),
    };
    let started = Instant::now();
    let mut child = cmd.spawn().map_err(spawn_err)?;
    let (Some(stdout), Some(stderr)) = (child.stdout.take(), child.stderr.take()) else {
        let mut guard = ProcessGroupGuard::new(child);
        guard.kill_and_reap();
        return Err(ProbeObservationError::ProbeSpawnFailed {
            cause: "stdio_pipe_missing".to_owned(),
        });
    };
    let mut guard = ProcessGroupGuard::new(child);
    let stderr_handle = spawn_stderr_reader(stderr).map_err(|err| {
        guard.kill_and_reap();
        spawn_err(err)
    })?;
    let deadline = Instant::now() + timeout;
    let bytes = match read_output(stdout, max_stdout_bytes, deadline) {
        Ok(Output::Complete(bytes)) => bytes,
        Ok(Output::Oversize) => {
            guard.kill_and_reap();
            let _ = stderr_handle.join();
            return Err(ProbeObservationError::ProbeOutputTooLarge {
                max_bytes: max_stdout_bytes,
            });
        }
        Ok(Output::DeadlinePassed) => {
            let group_killed = guard.kill_and_reap();
            let _ = stderr_handle.join();
            return Err(ProbeObservationError::ProbeTimeout {
                timeout_ms,
                group_killed,
                elapsed_ms: elapsed_ms(started),
            });
        }
        Err(err) => {
            guard.kill_and_reap();
            let _ = stderr_handle.join();
            return Err(spawn_err(err));
        }
    };
    match wait_exit(&guard.child, deadline) {
        Ok(Exit::Exited) => {}
        Ok(Exit::DeadlinePassed) => {
            let group_killed = guard.kill_and_reap();
            let _ = stderr_handle.join();
            return Err(ProbeObservationError::ProbeTimeout {
                timeout_ms,
                group_killed,
                elapsed_ms: elapsed_ms(started),
            });
        }
        Err(err) => {
            guard.kill_and_reap();
            let _ = stderr_handle.join();
            return Err(spawn_err(err));
        }
    }
    let status = guard.finish_and_sweep().map_err(spawn_err)?;
    let stderr_bytes = stderr_handle.join().unwrap_or_default();
    if !status.success() {
        let preview = stderr_preview(&stderr_bytes);
        #[cfg(target_os = "linux")]
        if status.code() == Some(1) && preview.starts_with("bwrap:") {
            return Err(ProbeObservationError::ProbeSandboxUnavailable {
                platform: "linux",
                cause: preview,
            });
        }
        return Err(ProbeObservationError::ProbeNonZeroExit {
            exit_code: status.code(),
            signal: status.signal(),
            stderr_preview: preview,
            stderr_tail: stderr_tail(&stderr_bytes),
        });
    }
    Ok(bytes)
}

fn elapsed_ms(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX)
}

fn stderr_preview(bytes: &[u8]) -> String {
    let text = String::from_utf8_lossy(bytes);
    let last = text
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("");
    sanitize_line(&redact_line(last))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ephemeral_probe_dir_is_created_atomically_with_0700_and_cleaned_up() -> anyhow::Result<()> {
        let root_path = {
            let dir = EphemeralProbeDir::create(None).map_err(|err| anyhow::anyhow!("{err:?}"))?;
            let root_mode = fs::symlink_metadata(&dir.root)?.permissions().mode() & 0o777;
            let tmp_mode = fs::symlink_metadata(&dir.tmpdir)?.permissions().mode() & 0o777;
            let staged_mode = fs::symlink_metadata(&dir.staged_dir)?.permissions().mode() & 0o777;
            assert_eq!(root_mode, 0o700);
            assert_eq!(tmp_mode, 0o500);
            assert_eq!(staged_mode, 0o500);
            dir.root.clone()
        };
        assert!(!root_path.exists(), "ephemeral dir must be removed on drop");
        Ok(())
    }

    #[test]
    fn linux_enosys_socket_filter_rewrites_macos_enosys_0x4e_to_linux_0x26() {
        let sample = [
            // SECCOMP_RET_ERRNO | 0x4e (macOS ENOSYS / Linux EREMCHG)
            0x06, 0x00, 0x00, 0x00, 0x4e, 0x00, 0x05, 0x00,
            // SECCOMP_RET_ERRNO | 0x01 (EPERM) — must stay unchanged
            0x06, 0x00, 0x00, 0x00, 0x01, 0x00, 0x05, 0x00,
            // SECCOMP_RET_ALLOW — must stay unchanged
            0x06, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff, 0x7f,
        ];
        let fixed = linux_enosys_socket_filter(&sample);
        assert_eq!(&fixed[0..8], &BPF_RET_ERRNO_LINUX_ENOSYS);
        assert_eq!(fixed[4], 38);
        assert_eq!(&fixed[8..16], &sample[8..16]);
        assert_eq!(&fixed[16..24], &sample[16..24]);
        // Idempotent when already normalized.
        assert_eq!(linux_enosys_socket_filter(&fixed), fixed);
    }
}

#[cfg(test)]
#[test]
fn probe_staging_is_exclusive_and_private() -> io::Result<()> {
    let first = EphemeralProbeDir::create(None).map_err(|_| io::Error::other("probe staging"))?;
    let second = EphemeralProbeDir::create(None).map_err(|_| io::Error::other("probe staging"))?;
    assert_ne!(first.root, second.root);
    assert_eq!(
        fs::metadata(&first.root)?.permissions().mode() & 0o777,
        0o700
    );
    let path = first.root.join("file");
    let file = private_file(&path)?;
    assert_eq!(file.metadata()?.permissions().mode() & 0o777, 0o600);
    assert_eq!(
        private_file(&path).err().map(|refused| refused.kind()),
        Some(io::ErrorKind::AlreadyExists)
    );
    Ok(())
}
