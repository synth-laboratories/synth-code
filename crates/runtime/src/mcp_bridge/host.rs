//! The one-shot MCP host subprocess (MCP_PLAN.md §8): `python -I -m synth_code.mcp_host <op>
//! --workspace <dir> --role <class> --run <id>`, JSON request on stdin, one JSON reply on stdout.
//!
//! Tokens never cross this boundary: the host holds credentials and the runtime sees only
//! the reply. Stdout is read to its cap before the exit wait, so a large catalog never fills
//! the pipe and deadlocks against the wait.

use std::{
    ffi::OsString,
    io::Write,
    path::PathBuf,
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};
#[cfg(unix)]
use std::os::unix::process::CommandExt;

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::paid_index::INDEX_SERVER;
use crate::child_deadline::{Exit, Output, read_output, wait_exit};

/// Upper bound on one host reply (`limits.toml`; mirrors `mcp_host_stdout_bytes_max`, §8).
pub(crate) const HOST_STDOUT_BYTES_MAX: usize = engine_core::limits::MCP_BRIDGE_HOST_REPLY_BYTES_MAX;
/// Upper bound on one host operation, connect included (`limits.toml`).
pub(crate) const HOST_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::MCP_BRIDGE_HOST_TIMEOUT_SECONDS);
/// The same for a paid call to the bundled Index server, whose searches take longer (`limits.toml`).
const INDEX_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::MCP_BRIDGE_INDEX_TIMEOUT_SECONDS);

/// How long one approved write on `server` may take, connect included.
pub(crate) fn write_timeout(server: &str) -> Duration {
    if server == INDEX_SERVER { INDEX_TIMEOUT } else { HOST_TIMEOUT }
}

/// Who asks, as Core's journal records it. The host receives it as arguments, apart from the
/// request a model wrote, and has no other source for it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Caller {
    pub(crate) run: String,
    pub(crate) workspace: PathBuf,
    /// The role class whose workspace grants the host enforces.
    pub(crate) role: String,
    /// Whose turn asks, as its provider calls name it, so that one account pays for all of it.
    /// None for the servers line, which calls no tool, and for a write approved before 0.0.8.
    pub(crate) turn: Option<String>,
}

/// The host operations of the v1 contract.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum HostOp {
    Catalog,
    Search,
    Describe,
    /// Whether the bundled Index server takes these arguments. It sends nothing and approves nothing.
    Check,
    Call,
    /// lane:mcprun: P5 read-only code mode.
    Run,
    PluginDiscover,
    PluginRead,
}

impl HostOp {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Catalog => "catalog",
            Self::Search => "search",
            Self::Describe => "describe",
            Self::Check => "check",
            Self::Call => "call",
            Self::Run => "run",
            Self::PluginDiscover => "plugin_discover",
            Self::PluginRead => "plugin_read",
        }
    }
}

/// The closed refusal codes of the host contract, plus the runtime's own host failures.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum McpRefusalCode {
    McpServerUnknown,
    McpServerDisabled,
    McpAuthRequired,
    McpAuthFailed,
    McpScopeInsufficient,
    McpToolUnknown,
    McpToolNotGranted,
    /// A read that would carry a key or a long text to a server elsewhere.
    McpTextNeedsApproval,
    McpCatalogDrift,
    McpArgumentsInvalid,
    McpTimeout,
    McpTransportFailed,
    McpResultTooLarge,
    McpCallInDoubt,
    /// The workspace has no trust record for this server (mcptrust lane).
    McpWorkspaceUntrusted,
    /// The server answers only a named run, and the host was given none.
    McpCallerUnnamed,
    /// The workspace's own settings file was refused (`ProjectFileRefusal` names the reason).
    McpWorkspaceConfigRefused,
    /// lane:mcprun: the `run` op's own refusals.
    McpRunTimeout,
    McpRunCallLimit,
    McpRunWriteRefused,
    McpRunScriptError,
    /// Runtime side: the host could not be started, or its reply broke the contract.
    McpHostFailed,
}

impl McpRefusalCode {
    /// The host provably never sent the request upstream: safe to settle a write refused.
    /// Anything else leaves a write's outcome unknown, so it is in doubt.
    pub(crate) const fn pre_send(self) -> bool {
        matches!(
            self,
            Self::McpServerUnknown
                | Self::McpServerDisabled
                | Self::McpAuthRequired
                | Self::McpAuthFailed
                | Self::McpScopeInsufficient
                | Self::McpToolUnknown
                | Self::McpToolNotGranted
                | Self::McpTextNeedsApproval
                | Self::McpCatalogDrift
                | Self::McpArgumentsInvalid
                | Self::McpWorkspaceUntrusted
                | Self::McpCallerUnnamed
                | Self::McpWorkspaceConfigRefused
        )
    }
}

/// A typed host refusal; `cause` is the host's text, which never carries a token (§8).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct HostRefusal {
    pub(crate) code: McpRefusalCode,
    pub(crate) stage: String,
    pub(crate) cause: String,
    #[serde(default)]
    pub(crate) retryable: bool,
}

impl std::fmt::Display for HostRefusal {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let code = serde_json::to_string(&self.code).unwrap_or_default();
        write!(formatter, "mcp_host_refused code={} stage={} cause={}", code.trim_matches('"'), self.stage, self.cause)
    }
}

impl std::error::Error for HostRefusal {}

impl HostRefusal {
    /// Older journals retained the host's Display representation.
    pub(crate) fn stored(detail: &str) -> Option<Self> {
        let (code, rest) = detail.strip_prefix("mcp_host_refused code=")?.split_once(" stage=")?;
        let (stage, cause) = rest.split_once(" cause=")?;
        let code: McpRefusalCode = serde_json::from_value(serde_json::Value::String(code.to_owned())).ok()?;
        code.pre_send().then(|| Self {
            code,
            stage: stage.to_owned(),
            cause: crate::effect_refusal::bounded_cause(cause),
            retryable: false,
        })
    }

    pub(crate) fn host_failed(stage: &str, cause: impl Into<String>) -> Self {
        Self { code: McpRefusalCode::McpHostFailed, stage: stage.to_owned(), cause: cause.into(), retryable: false }
    }
}

#[derive(Deserialize)]
struct Verdict {
    ok: bool,
}

/// How to start the host. Production: the provider Python with `-I -m synth_code.mcp_host`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct McpHost {
    program: OsString,
    prefix: Vec<OsString>,
}

impl McpHost {
    /// The shipped host on the provider interpreter (`SYNTH_CODE_PROVIDER_PYTHON`).
    pub(crate) fn provider() -> Result<Self, HostRefusal> {
        let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
            .ok_or_else(|| HostRefusal::host_failed("start", "provider_interpreter_required"))?;
        Ok(Self { program: python, prefix: ["-I", "-m", "synth_code.mcp_host"].map(OsString::from).to_vec() })
    }

    /// A host at an explicit program (tests use a fake host script).
    #[cfg(test)]
    pub(crate) fn program(program: impl Into<OsString>) -> Self {
        Self { program: program.into(), prefix: Vec::new() }
    }

    /// Run one op. `Ok(reply)` is the `ok: true` reply; a host refusal, a timeout, an
    /// oversized or malformed reply are typed `HostRefusal`s.
    pub(crate) fn run(
        &self,
        op: HostOp,
        caller: &Caller,
        request: &RawValue,
        timeout: Duration,
    ) -> Result<Box<RawValue>, HostRefusal> {
        self.run_with_receipt(op, caller, request, timeout, None)
    }

    pub(super) fn run_with_receipt(
        &self,
        op: HostOp,
        caller: &Caller,
        request: &RawValue,
        timeout: Duration,
        receipt: Option<&std::path::Path>,
    ) -> Result<Box<RawValue>, HostRefusal> {
        let failed = |stage: &str, error: &dyn std::fmt::Display| HostRefusal::host_failed(stage, format!("{error:#}"));
        let mut command = Command::new(&self.program);
        command.env_remove("SYNTH_MCP_WRITE_RECEIPT");
        if let Some(path) = receipt {
            command.env("SYNTH_MCP_WRITE_RECEIPT", path);
        }
        command
            .args(&self.prefix)
            .arg(op.as_str())
            .arg("--workspace")
            .arg(&caller.workspace)
            .args(["--role", &caller.role, "--run", &caller.run])
            .args(caller.turn.iter().flat_map(|turn| ["--turn", turn.as_str()]))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(unix)]
        command.process_group(0);
        let mut child = command.spawn().map_err(|error| failed("start", &error))?;
        let deadline = Instant::now() + timeout;
        let mut stdin = match child.stdin.take().context("mcp_host_stdin") {
            Ok(stdin) => stdin,
            Err(error) => {
                kill_child_tree(&mut child);
                return Err(failed("stdin", &error));
            }
        };
        let stdout = match child.stdout.take().context("mcp_host_stdout") {
            Ok(stdout) => stdout,
            Err(error) => {
                drop(stdin);
                kill_child_tree(&mut child);
                return Err(failed("stdout", &error));
            }
        };
        // Write stdin on a dedicated thread so requests larger than the OS pipe buffer (>16 KiB)
        // never deadlock ahead of `read_output` and timeout enforcement.
        let payload = request.get().as_bytes().to_vec();
        let writer = match std::thread::Builder::new()
            .name("mcp-host-stdin".into())
            .spawn(move || -> std::io::Result<()> {
                let result = stdin.write_all(&payload);
                drop(stdin);
                result
            }) {
            Ok(handle) => handle,
            Err(error) => {
                drop(stdout);
                kill_child_tree(&mut child);
                return Err(failed("stdin", &error));
            }
        };
        let reply = (|| -> Result<Vec<u8>, HostRefusal> {
            let bytes = match read_output(stdout, HOST_STDOUT_BYTES_MAX, deadline).map_err(|error| failed("stdout", &error))? {
                Output::Complete(bytes) => bytes,
                Output::Oversize => return Err(HostRefusal { code: McpRefusalCode::McpResultTooLarge, stage: "stdout".into(), cause: format!("reply over {HOST_STDOUT_BYTES_MAX} bytes"), retryable: false }),
                Output::DeadlinePassed => return Err(HostRefusal { code: McpRefusalCode::McpTimeout, stage: "stdout".into(), cause: "host reply deadline passed".into(), retryable: false }),
            };
            match wait_exit(&child, deadline).map_err(|error| failed("exit", &error))? {
                Exit::Exited => Ok(bytes),
                Exit::DeadlinePassed => Err(HostRefusal { code: McpRefusalCode::McpTimeout, stage: "exit".into(), cause: "host exit deadline passed".into(), retryable: false }),
            }
        })();
        let reply = match reply {
            Ok(bytes) => {
                let _ = child.wait();
                match writer.join() {
                    Ok(Ok(())) => bytes,
                    Ok(Err(error)) if error.kind() == std::io::ErrorKind::BrokenPipe && !bytes.is_empty() => bytes,
                    Ok(Err(error)) => return Err(failed("stdin", &error)),
                    Err(_) => return Err(HostRefusal::host_failed("stdin", "stdin_writer_panicked")),
                }
            }
            Err(refusal) => {
                // Kill the whole process group first so any blocked stdin writer wakes with EPIPE
                // before we join the writer thread, and no stdio MCP child is orphaned.
                kill_child_tree(&mut child);
                let _ = writer.join();
                return Err(refusal);
            }
        };
        parse_reply(&reply)
    }
}

/// Kill the host subprocess and its entire Unix process group (created by `process_group(0)`),
/// then reap the direct child so stdio MCP descendants are never orphaned on timeout or oversize.
fn kill_child_tree(child: &mut Child) {
    #[cfg(unix)]
    let pgid = i32::try_from(child.id()).ok().filter(|&id| id > 1);
    #[cfg(unix)]
    if let Some(pgid) = pgid {
        // SAFETY: `pgid > 1` is this host's isolated process group from `process_group(0)`.
        let _ = unsafe { libc::killpg(pgid, libc::SIGKILL) };
    }
    let _ = child.kill();
    let _ = child.wait();
    #[cfg(unix)]
    if let Some(pgid) = pgid {
        // Second pass closes any fork race right before the group leader exited.
        // SAFETY: `pgid > 1` belonged exclusively to this host invocation's process group.
        let _ = unsafe { libc::killpg(pgid, libc::SIGKILL) };
    }
}

pub(super) fn parse_reply(bytes: &[u8]) -> Result<Box<RawValue>, HostRefusal> {
    let raw: Box<RawValue> = serde_json::from_slice(bytes)
        .map_err(|error| HostRefusal::host_failed("reply", format!("reply_not_json: {error}")))?;
    let verdict: Verdict = serde_json::from_str(raw.get())
        .map_err(|error| HostRefusal::host_failed("reply", format!("reply_missing_ok: {error}")))?;
    if verdict.ok {
        return Ok(raw);
    }
    Err(serde_json::from_str::<HostRefusal>(raw.get())
        .unwrap_or_else(|error| HostRefusal::host_failed("reply", format!("refusal_untyped: {error}"))))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_paid_index_call_gets_the_longer_limit() {
        assert_eq!(write_timeout(INDEX_SERVER), INDEX_TIMEOUT);
        assert_eq!(write_timeout("linear"), HOST_TIMEOUT);
        assert!(INDEX_TIMEOUT > HOST_TIMEOUT);
    }

    #[test]
    fn replies_parse_typed_and_unknown_codes_are_host_failures() {
        assert!(parse_reply(br#"{"ok":true,"hits":[]}"#).is_ok());
        let refusal = parse_reply(br#"{"ok":false,"code":"mcp_auth_required","stage":"auth","cause":"sign in","retryable":false}"#);
        assert_eq!(refusal.map_err(|r| r.code).err(), Some(McpRefusalCode::McpAuthRequired));
        let unknown = parse_reply(br#"{"ok":false,"code":"mcp_new_thing","stage":"x","cause":"y"}"#);
        assert_eq!(unknown.map_err(|r| r.code).err(), Some(McpRefusalCode::McpHostFailed));
        assert_eq!(parse_reply(b"not json").map_err(|r| r.code).err(), Some(McpRefusalCode::McpHostFailed));
        assert!(McpRefusalCode::McpCatalogDrift.pre_send());
        let untrusted = parse_reply(br#"{"ok":false,"code":"mcp_workspace_untrusted","stage":"trust","cause":"enable first","retryable":false}"#);
        assert_eq!(untrusted.map_err(|r| r.code).err(), Some(McpRefusalCode::McpWorkspaceUntrusted));
        assert!(McpRefusalCode::McpWorkspaceUntrusted.pre_send());
        assert!(McpRefusalCode::McpCallerUnnamed.pre_send());
        assert!(!McpRefusalCode::McpTimeout.pre_send());
        assert!(!McpRefusalCode::McpCallInDoubt.pre_send());
    }

    #[cfg(unix)]
    #[test]
    fn large_stdin_does_not_deadlock_and_timeout_kills_process_group() -> Result<()> {
        use std::os::unix::fs::PermissionsExt;

        let dir = std::env::temp_dir().join(format!("mcp-host-pgroup-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir)?;

        let caller = Caller {
            run: "r1".into(),
            workspace: dir.clone(),
            role: "core".into(),
            turn: None,
        };
        // >128 KiB request exceeds macOS/Linux pipe buffers to exercise concurrent stdin writing.
        let large_json = format!(r#"{{"blob":"{}"}}"#, "x".repeat(140_000));
        let raw_req = RawValue::from_string(large_json)?;

        // 1. Responsive host reading large stdin succeeds without deadlocking.
        let ok_script = dir.join("ok_host.sh");
        std::fs::write(&ok_script, "#!/bin/sh\ncat >/dev/null\nprintf '{\"ok\":true}'\n")?;
        std::fs::set_permissions(&ok_script, std::fs::Permissions::from_mode(0o755))?;
        let ok_reply = McpHost::program(&ok_script)
            .run(HostOp::Catalog, &caller, &raw_req, Duration::from_secs(5))?;
        assert_eq!(ok_reply.get(), r#"{"ok":true}"#);

        // 2. Hung host that ignores >128 KiB stdin and spawns a grandchild times out promptly
        //    and its entire process group (including grandchild) is killed.
        let pid_file = dir.join("grandchild.pid");
        let hang_script = dir.join("hang_host.sh");
        std::fs::write(
            &hang_script,
            format!("#!/bin/sh\nsleep 30 &\necho $! > {}\nexec sleep 30\n", pid_file.display()),
        )?;
        std::fs::set_permissions(&hang_script, std::fs::Permissions::from_mode(0o755))?;

        let started = Instant::now();
        let err = match McpHost::program(&hang_script)
            .run(HostOp::Catalog, &caller, &raw_req, Duration::from_millis(300))
        {
            Ok(reply) => anyhow::bail!("hung host unexpectedly succeeded: {}", reply.get()),
            Err(err) => err,
        };
        assert_eq!(err.code, McpRefusalCode::McpTimeout);
        assert!(started.elapsed() < Duration::from_secs(5), "timeout must not hang on stdin write");

        if let Ok(pid_text) = std::fs::read_to_string(&pid_file)
            && let Ok(grandchild_pid) = pid_text.trim().parse::<i32>()
        {
            let deadline = Instant::now() + Duration::from_secs(2);
            let mut gone = false;
            while Instant::now() < deadline {
                // SAFETY: signal 0 checks whether the grandchild process still exists.
                let rc = unsafe { libc::kill(grandchild_pid, 0) };
                if rc == -1 && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH) {
                    gone = true;
                    break;
                }
                #[cfg(target_os = "linux")]
                if let Ok(status) = std::fs::read_to_string(format!("/proc/{grandchild_pid}/status"))
                    && status.lines().any(|line| line.starts_with("State:") && line.contains('Z'))
                {
                    gone = true;
                    break;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            assert!(gone, "grandchild pid {grandchild_pid} must be killed with process group");
        }

        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
