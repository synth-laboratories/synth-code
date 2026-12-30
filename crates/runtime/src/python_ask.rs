//! One question to a Python module of Synth Code: JSON in, one JSON answer out, by a deadline.
//!
//! The module gets nothing on its command line. When the answer is late, too long or broken, the
//! module and all it started end, and what they did is not known.

use anyhow::{Context, Result};
use serde::{Serialize, de::DeserializeOwned};
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::child_deadline::{Exit, Output, read_output, wait_exit};
use crate::mcp_bridge::host::HOST_STDOUT_BYTES_MAX;

/// Python gave no answer, so what it did is not known.
#[derive(Debug)]
pub(crate) struct Unanswered {
    pub(crate) cause: String,
}

pub(crate) fn ask<Reply: DeserializeOwned>(module: &str, request: &impl Serialize, within: Duration) -> Result<Reply, Unanswered> {
    answer(module, request, within).map_err(|error| Unanswered { cause: format!("{error:#}") })
}

fn answer<Reply: DeserializeOwned>(module: &str, request: &impl Serialize, within: Duration) -> Result<Reply> {
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").context("provider_interpreter_required")?;
    let request = serde_json::to_vec(request)?;
    let mut child = Command::new(python)
        .args(["-I", "-m", module])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()
        .context("start")?;
    let deadline = Instant::now() + within;
    let read = (|| -> Result<Vec<u8>> {
        crate::child_deadline::write_input(
            child.stdin.take().context("stdin")?,
            &request,
            deadline,
        )
        .context("stdin")?;
        let stdout = child.stdout.take().context("stdout")?;
        let Output::Complete(bytes) = read_output(stdout, HOST_STDOUT_BYTES_MAX, deadline)? else {
            anyhow::bail!("reply_too_late_or_too_long");
        };
        anyhow::ensure!(matches!(wait_exit(&child, deadline)?, Exit::Exited), "exit_deadline_passed");
        Ok(bytes)
    })();
    if read.is_err()
        && let Ok(group) = i32::try_from(child.id())
    {
        // SAFETY: the child leads its own group (`process_group(0)`) and is not reaped yet, so the id is still its own.
        unsafe { libc::kill(-group, libc::SIGKILL) };
    }
    let _ = child.wait();
    serde_json::from_slice(&read?).context("reply")
}
