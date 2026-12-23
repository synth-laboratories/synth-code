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
    process::{Command, Stdio},
    time::{Duration, Instant},
};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::child_deadline::{Exit, Output, read_output, wait_exit};

/// Upper bound on one host reply (`limits.toml`; mirrors `mcp_host_stdout_bytes_max`, §8).
pub(crate) const HOST_STDOUT_BYTES_MAX: usize = engine_core::limits::MCP_BRIDGE_HOST_REPLY_BYTES_MAX;
/// Upper bound on one host operation, connect included (`limits.toml`).
pub(crate) const HOST_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::MCP_BRIDGE_HOST_TIMEOUT_SECONDS);
/// The same for a paid call to the bundled Index server, whose searches take longer (`limits.toml`).
const INDEX_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::MCP_BRIDGE_INDEX_TIMEOUT_SECONDS);
/// The server id of `mcp_host/bundled.py`; no registered server can take it.
const INDEX_SERVER: &str = "synth-index";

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
}

/// The host operations of the v1 contract.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum HostOp {
    Catalog,
    Search,
    Describe,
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
        let failed = |stage: &str, error: &dyn std::fmt::Display| HostRefusal::host_failed(stage, format!("{error:#}"));
        let mut child = Command::new(&self.program)
            .args(&self.prefix)
            .arg(op.as_str())
            .arg("--workspace")
            .arg(&caller.workspace)
            .args(["--role", &caller.role, "--run", &caller.run])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|error| failed("start", &error))?;
        let deadline = Instant::now() + timeout;
        let reply = (|| -> Result<Vec<u8>, HostRefusal> {
            let mut stdin = child.stdin.take().context("mcp_host_stdin").map_err(|error| failed("stdin", &error))?;
            stdin.write_all(request.get().as_bytes()).map_err(|error| failed("stdin", &error))?;
            drop(stdin);
            let stdout = child.stdout.take().context("mcp_host_stdout").map_err(|error| failed("stdout", &error))?;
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
                bytes
            }
            Err(refusal) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(refusal);
            }
        };
        parse_reply(&reply)
    }
}

fn parse_reply(bytes: &[u8]) -> Result<Box<RawValue>, HostRefusal> {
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
}
