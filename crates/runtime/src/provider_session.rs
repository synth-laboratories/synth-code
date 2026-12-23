//! Process and thread custody across native provider turns.

use std::{
    path::Path,
    process::Stdio,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStderr, ChildStdin, ChildStdout, Command},
    task::JoinHandle,
    time,
};

use crate::{fault::FaultCode, pidfile::Group, turn_actor::Turn};

const STDERR_BYTES_MAX: usize = 16 * 1024;
const RELEASE_TIMEOUT: Duration = Duration::from_secs(2);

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
            .args(["-I", "-m", "synth_code.provider"])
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

    /// Spawn one step-protocol adapter (`python -I -m synth_code.provider`)
    /// with the same process-group custody, pipes and stderr capture as
    /// [`Self::spawn`], without a provider `Turn`. `stderr_log` is relative to the
    /// parent of `directory`.
    #[cfg_attr(not(test), allow(dead_code, reason = "wired by the L1 turn_actor lane"))]
    pub(crate) fn spawn_step(
        program: &std::ffi::OsStr,
        directory: &Path,
        stderr_log: String,
    ) -> Result<Self> {
        let mut command = Command::new(program);
        command
            .args(["-I", "-m", "synth_code.provider"])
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
