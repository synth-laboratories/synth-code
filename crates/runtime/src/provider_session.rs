//! Process and thread custody across native provider turns.

use std::{
    path::Path,
    process::Stdio,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use engine_core::limits::ACCOUNT_ANSWER_BYTES_MAX;
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStderr, ChildStdin, ChildStdout, Command},
    task::JoinHandle,
    time,
};

use crate::{accounts::Standing, fault::FaultCode, pidfile::Group, turn_actor::Turn};

const STDERR_BYTES_MAX: usize = 16 * 1024;
const RELEASE_TIMEOUT: Duration = Duration::from_secs(2);
const ASK_STANDING: &[u8] = b"{\"version\":3,\"kind\":\"accounts\"}\n";

/// The adapter's answer to [`ASK_STANDING`].
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StandingFrame {
    version: u64,
    kind: String,
    standing: Standing,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialOrd, Ord, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct SourceGrant {
    pub source: String,
    pub plugin: String,
    pub name: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SessionBinding {
    pub role: String,
    pub model: Option<String>,
    pub thread: Option<String>,
    workspace_write: bool,
    delegated_write: bool,
    agent_tools: bool,
    active_sources: Vec<SourceGrant>,
}

impl SessionBinding {
    pub(crate) fn new(
        role: String,
        model: Option<String>,
        thread: Option<String>,
        workspace_write: bool,
        delegated_write: bool,
        agent_tools: bool,
        active_sources: Vec<SourceGrant>,
    ) -> Self {
        Self {
            role,
            model,
            thread,
            workspace_write,
            delegated_write,
            agent_tools,
            active_sources,
        }
    }

}

pub struct ProviderSession {
    // The custody marker outlives every turn (including slots with no active
    // journal row). Its drop kills descendants before dropping the child.
    group: Group,
    pub child: Child,
    pub input: ChildStdin,
    pub output: BufReader<ChildStdout>,
    pub custody_fd: i32,
    pub pid: u32,
    pub stderr_log: String,
    logger: JoinHandle<Result<()>>,
}

impl ProviderSession {
    pub fn spawn(turn: &Turn<'_>, directory: &Path) -> Result<Self> {
        let python = std::env::var("SYNTH_CODE_PROVIDER_PYTHON")
            .map_err(|error| turn.fault(FaultCode::AdapterStart, error.to_string()))?;
        let mut command = Command::new(python);
        command
            .args(["-I", "-B", "-m", "synth_code.provider"])
            .process_group(0)
            .kill_on_drop(true)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let (mut child, group, custody_fd) = Group::spawn(directory, &mut command)
            .map_err(|error| turn.fault(FaultCode::AdapterStart, format!("{error:#}")))?;
        let pid = child.id().context("missing_provider_pid")?;
        let input = child.stdin.take().context("adapter_input")?;
        let output = BufReader::new(child.stdout.take().context("adapter_output")?);
        let stderr_log = format!(
            "adapters/{}-{}-{pid}-{}.stderr",
            turn.run,
            turn.id,
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos(),
        );
        let path = directory
            .parent()
            .context("missing_state_directory")?
            .join(&stderr_log);
        let stderr = child.stderr.take().context("adapter_stderr")?;
        let logger = tokio::spawn(async move { capture_stderr(stderr, &path).await });
        Ok(Self {
            group,
            child,
            input,
            output,
            custody_fd,
            pid,
            stderr_log,
            logger,
        })
    }

    /// The session of one step on a started adapter. `stderr_log` is relative to the
    /// parent of `directory`.
    pub(crate) fn of_step(process: StepProcess, directory: &Path, stderr_log: String) -> Result<Self> {
        let path = directory
            .parent()
            .context("missing_state_directory")?
            .join(&stderr_log);
        let StepProcess { group, child, input, output, stderr, custody_fd, pid } = process;
        let logger = tokio::spawn(async move { capture_stderr(stderr, &path).await });
        Ok(Self {
            group,
            child,
            input,
            output,
            custody_fd,
            pid,
            stderr_log,
            logger,
        })
    }

    pub async fn close(&mut self) -> Result<()> {
        self.group.release().context("adapter_group_release")?;
        time::timeout(RELEASE_TIMEOUT, self.child.wait())
            .await
            .context("adapter_exit_timeout")??;
        match time::timeout(RELEASE_TIMEOUT, &mut self.logger).await {
            Ok(result) => result.context("adapter_log_task")?,
            Err(error) => {
                self.logger.abort();
                Err(error).context("adapter_log_drain_timeout")
            }
        }
    }
}

/// One started step-protocol adapter (`python -I -m synth_code.provider`), with the same process-group
/// custody and pipes as every provider process. It waits for its request line.
pub(crate) struct StepProcess {
    // First, so that a dropped process group ends before its child handle goes.
    group: Group,
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    stderr: ChildStderr,
    custody_fd: i32,
    pid: u32,
}

/// What a process does before its step comes.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Ahead {
    /// It loads its modules.
    Modules,
    /// It also opens the connection to Shoal, because the step before it went there.
    Connection,
}

impl Ahead {
    /// What the process after this step should do: the next step mostly goes where this one goes.
    pub(crate) fn after(request: &serde_json::value::RawValue) -> Self {
        #[derive(serde::Deserialize)]
        struct Route<'a> {
            #[serde(borrow)]
            provider: Option<std::borrow::Cow<'a, str>>,
        }
        match serde_json::from_str::<Route<'_>>(request.get()) {
            Ok(Route { provider: Some(provider) }) if provider == "inkling-2-mini" => Self::Connection,
            _ => Self::Modules,
        }
    }
}

impl StepProcess {
    pub(crate) fn start(program: &std::ffi::OsStr, directory: &Path, ahead: Ahead) -> Result<Self> {
        let mut command = Command::new(program);
        command
            .args(["-I", "-B", "-m", "synth_code.provider"])
            .args((ahead == Ahead::Connection).then_some("--connect"))
            .process_group(0)
            .kill_on_drop(true)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let (mut child, group, custody_fd) =
            Group::spawn(directory, &mut command).context("adapter_start")?;
        let pid = child.id().context("missing_provider_pid")?;
        let input = child.stdin.take().context("adapter_input")?;
        let output = BufReader::new(child.stdout.take().context("adapter_output")?);
        let stderr = child.stderr.take().context("adapter_stderr")?;
        Ok(Self { group, child, input, output, stderr, custody_fd, pid })
    }

    /// Ask who is signed in. The process reads its next request afterwards.
    pub(crate) async fn ask_standing(&mut self) -> Result<Standing> {
        self.input.write_all(ASK_STANDING).await.context("account_question")?;
        let mut line = Vec::new();
        let bound = u64::try_from(ACCOUNT_ANSWER_BYTES_MAX)?;
        (&mut self.output).take(bound).read_until(b'\n', &mut line).await.context("account_answer")?;
        let frame: StandingFrame = serde_json::from_slice(&line).context("account_answer_frame")?;
        anyhow::ensure!(frame.kind == "accounts" && frame.version == 2, "account_answer_kind");
        Ok(frame.standing)
    }

    /// Whether the process still runs, which before its request means that it waits for one.
    pub(crate) fn waits(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
}

async fn capture_stderr(mut stderr: ChildStderr, path: &Path) -> Result<()> {
    let mut log = tokio::fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(path)
        .await?;
    let mut remaining = STDERR_BYTES_MAX;
    let mut buffer = [0; 4096];
    loop {
        let bytes = stderr.read(&mut buffer).await?;
        if bytes == 0 {
            log.flush().await?;
            return Ok(());
        }
        let retained = bytes.min(remaining);
        log.write_all(&buffer[..retained]).await?;
        remaining -= retained;
    }
}
