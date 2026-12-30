//! Safe, digest-pinned, read-only sandboxed executor for approved probe monitors (SYN-6465).
//!
//! Security invariants (fail-closed, no unsandboxed fallback):
//! 1. Only `Approval::Approved` monitors with a matching `probe_pins_v1` SHA-256 pin may run.
//! 2. Command text and any referenced workspace script are verified via constant-time SHA-256
//!    immediately before execution; workspace scripts are opened with `O_NOFOLLOW` and staged
//!    into an immutable per-invocation `0500` copy to eliminate TOCTOU races.
//! 3. Subprocesses run with `env_clear()` plus only minimal `PATH`, `LC_ALL=C`, and a read-only
//!    empty `TMPDIR` (never inheriting API keys or host credentials).
//! 4. OS read-only, network-denied sandboxing wraps every invocation ([`probe_sandbox`]).
//! 5. Probe stdout is parsed strictly by [`probe_output`], keeping `Unavailable` distinct from `0.0`.
#[path = "probe_command.rs"]
mod probe_command;
#[cfg(target_os = "macos")]
#[path = "probe_macos_python.rs"]
mod probe_macos_python;
#[path = "probe_output.rs"]
mod probe_output;
#[path = "probe_sandbox.rs"]
mod probe_sandbox;
#[cfg(target_os = "linux")]
#[path = "socket_filter.rs"]
mod socket_filter;

use super::model::{ObservationRefused, ProbeObservationError};
use super::store::{Approval, ProbeApprovalPin};
use engine_core::limits::{
    FRAME_BYTES_MAX, INPUT_BYTES_MAX, MONITOR_NAME_CHARS_MAX, MONITOR_OBSERVATION_FIELDS_MAX,
    PROBE_TIMEOUT_SECONDS, STEP_INBOX_BYTES, TOOL_REFUSAL_CAUSE_CHARS_MAX,
};
use probe_command::{ScriptOperand, is_trusted_system_path, locate_script_operand, parse_command};
pub(crate) use probe_output::{ProbeReading, parse_probe_output};
use probe_sandbox::{EphemeralProbeDir, build_sandboxed_command, execute_bounded};
use sha2::{Digest, Sha256};
use std::ffi::CString;
use std::fmt::Write as _;
use std::fs::{self, File};
use std::io::{self, Read};
use std::os::unix::fs::PermissionsExt;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

/// Upper bound on probe stdout JSON bytes (`limits.toml`: `rust_step_inbox_bytes`).
pub(crate) const PROBE_STDOUT_BYTES_MAX: usize = STEP_INBOX_BYTES;
/// Upper bound on retained probe stderr bytes (`limits.toml`: `rust_input_bytes_max`).
pub(super) const PROBE_STDERR_BYTES_MAX: usize = INPUT_BYTES_MAX;
/// Upper bound on one workspace probe script (`limits.toml`: `rust_frame_bytes_max`).
pub(crate) const PROBE_SCRIPT_BYTES_MAX: usize = FRAME_BYTES_MAX;
/// Maximum argv entries admitted for a probe (`limits.toml`: `rust_monitor_observation_fields_max`).
pub(super) const PROBE_ARGS_MAX: usize = MONITOR_OBSERVATION_FIELDS_MAX;
/// Maximum characters kept in a single-line error preview (`limits.toml`).
pub(super) const PROBE_ERROR_CAUSE_CHARS_MAX: usize = TOOL_REFUSAL_CAUSE_CHARS_MAX;
/// Maximum characters admitted for `evidence_ref` / explicit `digest` / `shape` (`limits.toml`).
pub(super) const PROBE_LABEL_CHARS_MAX: usize = MONITOR_NAME_CHARS_MAX;
/// Default per-probe wall timeout (`limits.toml`: `probe_timeout_seconds`); kept under
/// `journal_actor::JOURNAL_TIMEOUT` (8 s).
pub(crate) const PROBE_DEFAULT_TIMEOUT: Duration = Duration::from_secs(PROBE_TIMEOUT_SECONDS);
/// Aggregate synchronous probe budget per ticker pass: two probe timeouts, half of
/// `JOURNAL_TIMEOUT`.
pub(crate) const PROBE_PASS_BUDGET: Duration = Duration::from_secs(PROBE_TIMEOUT_SECONDS * 2);

pub(super) const SAFE_PATH: &str = "/usr/bin:/bin";
pub(super) const TRUSTED_BIN_DIRS: [&str; 2] = ["/usr/bin", "/bin"];

/// Authoritative approval state supplied by the caller before execution.
#[derive(Clone, Copy, Debug)]
pub(crate) struct ProbeAuth<'a> {
    pub(crate) approval: Approval,
    pub(crate) pin: Option<&'a ProbeApprovalPin>,
}

/// Execution bounds and workspace binding for a probe invocation.
#[derive(Clone, Debug)]
pub(crate) struct ProbeRunnerConfig {
    pub(crate) workspace_root: PathBuf,
    pub(crate) relative_cwd: Option<PathBuf>,
    pub(crate) timeout: Duration,
    pub(crate) pass_deadline: Option<Instant>,
    pub(crate) max_stdout_bytes: usize,
}

impl ProbeRunnerConfig {
    pub(crate) fn new(workspace_root: PathBuf) -> Self {
        Self {
            workspace_root,
            relative_cwd: None,
            timeout: PROBE_DEFAULT_TIMEOUT,
            pass_deadline: None,
            max_stdout_bytes: PROBE_STDOUT_BYTES_MAX,
        }
    }

    fn run_within_pass<T>(
        &self,
        timeout: Duration,
        run: impl FnOnce(Duration) -> Result<T, ProbeObservationError>,
    ) -> Result<T, ProbeObservationError> {
        let Some(deadline) = self.pass_deadline else {
            return run(timeout);
        };
        let remaining = deadline.saturating_duration_since(Instant::now());
        let pass_budget_exceeded = || ProbeObservationError::ProbePassBudgetExceeded {
            budget_ms: u64::try_from(PROBE_PASS_BUDGET.as_millis()).unwrap_or(u64::MAX),
        };
        if remaining.is_zero() {
            return Err(pass_budget_exceeded());
        }
        run(timeout.min(remaining)).map_err(|error| {
            if remaining < timeout && Instant::now() >= deadline {
                pass_budget_exceeded()
            } else {
                error
            }
        })
    }
}

#[derive(Clone, Debug)]
pub(super) struct VerifiedScript {
    pub(super) rel_path: String,
    pub(super) bytes: Vec<u8>,
    pub(super) sha256: String,
}

impl VerifiedScript {
    /// The script's own workspace folder (`""` for the workspace root), put first on the
    /// staged copy's import path so `import sibling` resolves (SYN-6710). The sandbox already
    /// grants the whole workspace read-only, so this widens nothing: siblings are read live
    /// (not digest-pinned), stay read-only, and a symlink out of the workspace is still denied.
    pub(super) fn source_dir(&self) -> &str {
        self.rel_path.rsplit_once('/').map_or("", |(dir, _)| dir)
    }
}

/// Card note for a pinned script: its siblings are imported from the workspace as they are.
pub(crate) const SCRIPT_SIBLINGS_NOTE: &str = "only this script is digest-pinned; modules it imports from its own folder are read live, read-only";

/// Lowercase 64-character SHA-256 hex digest.
pub(crate) fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

/// Constant-time string equality for hex SHA-256 digest comparisons.
pub(crate) fn constant_time_eq(left: &str, right: &str) -> bool {
    let (a, b) = (left.as_bytes(), right.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0_u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Compute the SHA-256 approval pin for `command` (and any workspace script it executes).
pub(crate) fn compute_approval_pin(
    command: &str,
    workspace_root: Option<&Path>,
) -> Result<ProbeApprovalPin, ProbeObservationError> {
    let argv = parse_command(command)?;
    let command_sha256 = sha256_hex(command.as_bytes());
    let Some(script) = locate_script_operand(&argv)? else {
        return Ok(ProbeApprovalPin {
            command_sha256,
            script_path: None,
            script_sha256: None,
        });
    };
    let Some(workspace) = workspace_root else {
        return Err(ProbeObservationError::ProbeWorkspaceUnbound);
    };
    let workspace_real = canonical_workspace(workspace)?;
    let verified = read_workspace_script(workspace, &workspace_real, &script.raw)?;
    Ok(ProbeApprovalPin {
        command_sha256,
        script_path: Some(verified.rel_path),
        script_sha256: Some(verified.sha256),
    })
}

/// Verify approval + SHA-256 pins, execute `command` inside an offline read-only sandbox,
/// and parse its deterministic JSON payload.
pub(crate) fn run_probe(
    command: &str,
    auth: ProbeAuth<'_>,
    config: &ProbeRunnerConfig,
    observed_at_ms: u64,
) -> Result<ProbeReading, ObservationRefused> {
    let fail = |error: ProbeObservationError| ObservationRefused::ProbeFailed { error };
    if auth.approval != Approval::Approved {
        return Err(fail(ProbeObservationError::ProbeNotApproved));
    }
    let Some(pin) = auth.pin else {
        return Err(fail(ProbeObservationError::ProbeNotApproved));
    };
    let actual_cmd_sha = sha256_hex(command.as_bytes());
    if !constant_time_eq(&pin.command_sha256, &actual_cmd_sha) {
        return Err(fail(ProbeObservationError::ProbeDigestMismatch {
            target: "command",
            expected: pin.command_sha256.clone(),
            actual: actual_cmd_sha,
        }));
    }
    let workspace_real = canonical_workspace(&config.workspace_root).map_err(fail)?;
    let rel_cwd = match &config.relative_cwd {
        Some(rel) => Some(validate_relative_dir(&workspace_real, rel).map_err(fail)?),
        None => None,
    };
    let argv = parse_command(command).map_err(fail)?;
    let script_op = locate_script_operand(&argv).map_err(fail)?;
    let staged_input = verify_script_pin(
        &config.workspace_root,
        &workspace_real,
        script_op.as_ref(),
        pin,
    )
    .map_err(fail)?;
    let ephemeral = EphemeralProbeDir::create(staged_input.as_ref()).map_err(fail)?;
    let resolved_prog = match (&script_op, &staged_input) {
        (Some(op), Some(_)) if op.is_executable => None,
        _ => Some(resolve_trusted_executable(&argv[0]).map_err(fail)?),
    };
    #[cfg(target_os = "macos")]
    let resolved_prog = resolved_prog
        .map(|program| probe_macos_python::resolve_python_shim(program, config))
        .transpose()
        .map_err(fail)?;
    let closed = config.run_within_pass(config.timeout, |limit| closed_folders(&workspace_real, limit)).map_err(fail)?;
    let mut cmd = build_sandboxed_command(
        &workspace_real,
        &closed,
        rel_cwd.as_deref(),
        &ephemeral,
        &argv,
        resolved_prog.as_deref(),
        script_op.as_ref(),
        staged_input.as_ref(),
    )
    .map_err(fail)?;
    let stdout = config
        .run_within_pass(config.timeout, |timeout| {
            execute_bounded(&mut cmd, timeout, config.max_stdout_bytes)
        })
        .map_err(fail)?;
    parse_probe_output(&stdout, observed_at_ms)
}

/// The folders of WORKSPACE that are off limits or hold a person's notebooks. macOS closes stores by name, so only
/// the owner's folders are listed there.
fn closed_folders(workspace: &Path, limit: Duration) -> Result<Vec<PathBuf>, ProbeObservationError> {
    let off_limits = |refusal: crate::effect_refusal::EffectRefusal| ProbeObservationError::ProbeSpawnFailed {
        cause: sanitize_line(&format!("off_limits: {}", refusal.cause)),
    };
    if let Some(refusal) = crate::off_limits::refused(workspace) {
        return Err(off_limits(refusal));
    }
    let mut closed = crate::notebook_privacy::owner_folders();
    closed.extend(crate::off_limits::folders().map_err(off_limits)?.iter().filter_map(|folder| folder.canonicalize().ok()));
    closed.retain(|folder| folder.starts_with(workspace));
    #[cfg(target_os = "linux")]
    closed.extend(crate::notebook_privacy::stores_in(workspace, Instant::now() + limit).map_err(|error| {
        ProbeObservationError::ProbeSpawnFailed {
            cause: sanitize_line(&format!("notebook_stores_not_searched: {error}")),
        }
    })?);
    #[cfg(not(target_os = "linux"))]
    let _ = limit;
    Ok(closed)
}

fn canonical_workspace(workspace: &Path) -> Result<PathBuf, ProbeObservationError> {
    let invalid = |err: io::Error| ProbeObservationError::ProbeWorkspaceInvalid {
        cause: sanitize_line(&err.to_string()),
    };
    let real = fs::canonicalize(workspace).map_err(invalid)?;
    if !fs::metadata(&real).map_err(invalid)?.is_dir() {
        return Err(ProbeObservationError::ProbeWorkspaceInvalid {
            cause: "workspace_not_directory".to_owned(),
        });
    }
    Ok(real)
}

fn normalize_workspace_rel(
    workspace_raw: &Path,
    workspace_real: &Path,
    candidate: &str,
) -> Result<Vec<String>, ProbeObservationError> {
    let escape = || ProbeObservationError::ProbePathEscape {
        path: candidate.to_owned(),
    };
    let path = Path::new(candidate);
    let relative = if path.is_absolute() {
        path.strip_prefix(workspace_real)
            .or_else(|_| path.strip_prefix(workspace_raw))
            .map_err(|_| escape())?
    } else {
        path
    };
    let mut parts = Vec::new();
    for component in relative.components() {
        match component {
            Component::CurDir => {}
            Component::Normal(part) => {
                let text = part.to_str().ok_or_else(escape)?;
                if text.is_empty() || text.contains('\0') || crate::notebook_privacy::is_store(part) {
                    return Err(escape());
                }
                parts.push(text.to_owned());
            }
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(escape());
            }
        }
    }
    if parts.is_empty() {
        return Err(escape());
    }
    Ok(parts)
}

fn open_dir_nofollow(
    workspace_real: &Path,
    parts: &[String],
    raw: &str,
) -> Result<File, ProbeObservationError> {
    let mut current =
        File::open(workspace_real).map_err(|err| ProbeObservationError::ProbeWorkspaceInvalid {
            cause: sanitize_line(&err.to_string()),
        })?;
    let mut walked = workspace_real.to_path_buf();
    for part in parts {
        walked.push(part);
        let name =
            CString::new(part.as_str()).map_err(|_| ProbeObservationError::ProbePathEscape {
                path: raw.to_owned(),
            })?;
        current = crate::files::open_at(&current, &name, libc::O_RDONLY | libc::O_DIRECTORY)
            .map_err(|err| {
                // macOS reports ENOTDIR rather than ELOOP for `O_DIRECTORY | O_NOFOLLOW` on symlinks.
                if err.raw_os_error() == Some(libc::ENOTDIR)
                    && fs::symlink_metadata(&walked).is_ok_and(|meta| meta.file_type().is_symlink())
                {
                    ProbeObservationError::ProbePathEscape {
                        path: raw.to_owned(),
                    }
                } else {
                    map_open_error(raw, &err)
                }
            })?;
    }
    Ok(current)
}

fn validate_relative_dir(
    workspace_real: &Path,
    rel: &Path,
) -> Result<String, ProbeObservationError> {
    let raw = rel.to_string_lossy().into_owned();
    let escape = || ProbeObservationError::ProbePathEscape { path: raw.clone() };
    if rel.is_absolute() {
        return Err(escape());
    }
    let mut parts = Vec::new();
    for component in rel.components() {
        match component {
            Component::CurDir => {}
            Component::Normal(part) => parts.push(part.to_str().ok_or_else(escape)?.to_owned()),
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(escape());
            }
        }
    }
    let _ = open_dir_nofollow(workspace_real, &parts, &raw)?;
    let joined = parts
        .iter()
        .fold(workspace_real.to_path_buf(), |acc, p| acc.join(p));
    let real = fs::canonicalize(&joined).map_err(|err| map_open_error(&raw, &err))?;
    if !real.starts_with(workspace_real) {
        return Err(escape());
    }
    Ok(parts.join("/"))
}

fn read_workspace_script(
    workspace_raw: &Path,
    workspace_real: &Path,
    raw: &str,
) -> Result<VerifiedScript, ProbeObservationError> {
    let invalid = |cause: String| ProbeObservationError::ProbeScriptInvalid {
        path: raw.to_owned(),
        cause,
    };
    let parts = normalize_workspace_rel(workspace_raw, workspace_real, raw)?;
    let (dirs, leaf_part) = parts.split_at(parts.len() - 1);
    let parent = open_dir_nofollow(workspace_real, dirs, raw)?;
    let leaf = CString::new(leaf_part[0].as_str()).map_err(|_| {
        ProbeObservationError::ProbePathEscape {
            path: raw.to_owned(),
        }
    })?;
    let file = crate::files::open_at(&parent, &leaf, libc::O_RDONLY | libc::O_NONBLOCK)
        .map_err(|err| map_open_error(raw, &err))?;
    let meta = file
        .metadata()
        .map_err(|err| invalid(sanitize_line(&err.to_string())))?;
    if !meta.is_file() {
        return Err(invalid("script_not_regular_file".to_owned()));
    }
    let cap = u64::try_from(PROBE_SCRIPT_BYTES_MAX).unwrap_or(u64::MAX);
    if meta.len() > cap {
        return Err(invalid("script_too_large".to_owned()));
    }
    let mut bytes = Vec::new();
    file.take(cap.saturating_add(1))
        .read_to_end(&mut bytes)
        .map_err(|err| invalid(sanitize_line(&err.to_string())))?;
    if bytes.len() > PROBE_SCRIPT_BYTES_MAX {
        return Err(invalid("script_grew_past_limit".to_owned()));
    }
    let rel_path = parts.join("/");
    let real = fs::canonicalize(workspace_real.join(&rel_path))
        .map_err(|err| map_open_error(raw, &err))?;
    if !real.starts_with(workspace_real) {
        return Err(ProbeObservationError::ProbePathEscape {
            path: raw.to_owned(),
        });
    }
    Ok(VerifiedScript {
        rel_path,
        sha256: sha256_hex(&bytes),
        bytes,
    })
}

fn map_open_error(raw: &str, err: &io::Error) -> ProbeObservationError {
    if matches!(err.raw_os_error(), Some(libc::ELOOP)) {
        return ProbeObservationError::ProbePathEscape {
            path: raw.to_owned(),
        };
    }
    ProbeObservationError::ProbeScriptInvalid {
        path: raw.to_owned(),
        cause: sanitize_line(&err.to_string()),
    }
}

fn verify_script_pin(
    workspace_raw: &Path,
    workspace_real: &Path,
    script: Option<&ScriptOperand>,
    pin: &ProbeApprovalPin,
) -> Result<Option<VerifiedScript>, ProbeObservationError> {
    let Some(script) = script else {
        if pin.script_path.is_some() || pin.script_sha256.is_some() {
            return Err(ProbeObservationError::ProbeDigestMismatch {
                target: "script",
                expected: pin.script_sha256.clone().unwrap_or_default(),
                actual: "none".to_owned(),
            });
        }
        return Ok(None);
    };
    let verified = read_workspace_script(workspace_raw, workspace_real, &script.raw)?;
    let (Some(expected_path), Some(expected_sha)) = (&pin.script_path, &pin.script_sha256) else {
        return Err(ProbeObservationError::ProbeDigestMismatch {
            target: "script",
            expected: "missing_pin".to_owned(),
            actual: verified.sha256,
        });
    };
    if expected_path != &verified.rel_path || !constant_time_eq(expected_sha, &verified.sha256) {
        return Err(ProbeObservationError::ProbeDigestMismatch {
            target: "script",
            expected: expected_sha.clone(),
            actual: verified.sha256,
        });
    }
    Ok(Some(verified))
}

fn resolve_trusted_executable(prog: &str) -> Result<PathBuf, ProbeObservationError> {
    let invalid = |cause: String| ProbeObservationError::ProbeCommandInvalid { cause };
    if prog.contains('/') {
        if !is_trusted_system_path(prog) {
            return Err(invalid("untrusted_executable_path".to_owned()));
        }
        let path = PathBuf::from(prog);
        return if is_executable_file(&path) {
            Ok(path)
        } else {
            Err(invalid(format!("executable_not_found:{prog}")))
        };
    }
    for dir in TRUSTED_BIN_DIRS {
        let candidate = Path::new(dir).join(prog);
        if is_executable_file(&candidate) {
            return Ok(candidate);
        }
    }
    Err(invalid(format!("executable_not_found:{prog}")))
}

pub(super) fn is_executable_file(path: &Path) -> bool {
    fs::metadata(path).is_ok_and(|meta| meta.is_file() && (meta.permissions().mode() & 0o111 != 0))
}

pub(super) fn sanitize_line(raw: &str) -> String {
    let mut out = String::new();
    for ch in raw.chars().take(PROBE_ERROR_CAUSE_CHARS_MAX) {
        out.push(if ch.is_control() { ' ' } else { ch });
    }
    out.trim().to_owned()
}

#[cfg(test)]
#[path = "probe_eval_tests.rs"]
mod eval_tests;
#[cfg(test)]
#[path = "probe_runner_tests.rs"]
mod tests;
