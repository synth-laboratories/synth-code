//! Deadline-bounded blocking waits on child processes, for effect workers.
//!
//! A helper thread blocks in `waitid(WNOWAIT)`, which observes the exit without reaping,
//! so the caller still owns a live, killable process handle when the deadline passes.

use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::process::{Child, ChildStdin, ChildStdout};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::Instant;

/// Deliver one request without parking the worker on a pipe that nobody is reading.
/// The caller retains custody of the child and kills and reaps it on any error.
pub(crate) fn write_input(
    mut input: ChildStdin,
    mut bytes: &[u8],
    deadline: Instant,
) -> io::Result<()> {
    let fd = input.as_raw_fd();
    // SAFETY: input owns the open descriptor throughout both fcntl calls.
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    // SAFETY: F_SETFL takes integer flags on the same live descriptor.
    if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    while !bytes.is_empty() {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        match input.write(bytes) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => bytes = &bytes[n..],
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                let mut pipe = libc::pollfd {
                    fd,
                    events: libc::POLLOUT,
                    revents: 0,
                };
                let left = deadline.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return Err(io::ErrorKind::TimedOut.into());
                }
                let millis = i32::try_from(left.as_millis()).unwrap_or(i32::MAX).max(1);
                // SAFETY: pipe is writable and describes one descriptor owned by input.
                if unsafe { libc::poll(&mut pipe, 1, millis) } < 0 {
                    let error = io::Error::last_os_error();
                    if error.kind() != io::ErrorKind::Interrupted {
                        return Err(error);
                    }
                }
            }
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

/// Whether the child exited before the deadline. The child is never reaped here.
pub(crate) enum Exit {
    Exited,
    DeadlinePassed,
}

/// Blocks until `child` exits or `deadline` passes. On `DeadlinePassed` the helper
/// thread stays parked in `waitid` until the caller kills and reaps the child.
pub(crate) fn wait_exit(child: &Child, deadline: Instant) -> io::Result<Exit> {
    let pid = libc::id_t::from(child.id());
    let (sender, exited) = mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("child-exit-wait".into())
        .spawn(move || {
            // The receiver is gone once the caller timed out; nothing to report.
            let _ = sender.send(wait_unreaped(pid));
        })?;
    match exited.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(result) => result.map(|()| Exit::Exited),
        Err(RecvTimeoutError::Timeout) => Ok(Exit::DeadlinePassed),
        Err(RecvTimeoutError::Disconnected) => {
            Err(io::Error::other("child_exit_waiter_disconnected"))
        }
    }
}

fn wait_unreaped(pid: libc::id_t) -> io::Result<()> {
    loop {
        // SAFETY: siginfo_t is plain data that waitid fills; zeroed is a valid initial value.
        let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
        // SAFETY: info is a live, writable siginfo_t for the duration of the call.
        let result = unsafe {
            libc::waitid(
                libc::P_PID,
                pid,
                &mut info,
                libc::WEXITED | libc::WNOWAIT,
            )
        };
        if result == 0 {
            return Ok(());
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

/// Output read to EOF by a helper thread, bounded to `limit` bytes.
pub(crate) enum Output {
    Complete(Vec<u8>),
    Oversize,
    DeadlinePassed,
}

/// Reads `stdout` to EOF on a helper thread and waits for it until `deadline`. On
/// `DeadlinePassed` the reader ends once the caller kills the child and the pipe closes.
pub(crate) fn read_output(
    stdout: ChildStdout,
    limit: usize,
    deadline: Instant,
) -> io::Result<Output> {
    let (sender, received) = mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("child-output-read".into())
        .spawn(move || {
            let mut bytes = Vec::new();
            let read = stdout
                .take(u64::try_from(limit).unwrap_or(u64::MAX).saturating_add(1))
                .read_to_end(&mut bytes)
                .map(|_| bytes);
            // The receiver is gone once the caller timed out; nothing to report.
            let _ = sender.send(read);
        })?;
    match received.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Ok(bytes)) if bytes.len() > limit => Ok(Output::Oversize),
        Ok(Ok(bytes)) => Ok(Output::Complete(bytes)),
        Ok(Err(error)) => Err(error),
        Err(RecvTimeoutError::Timeout) => Ok(Output::DeadlinePassed),
        Err(RecvTimeoutError::Disconnected) => {
            Err(io::Error::other("child_output_reader_disconnected"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{Exit, Output, read_output, wait_exit};
    use anyhow::{Context, Result, ensure};
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    #[test]
    fn expired_input_is_closed_and_the_child_can_be_reaped() -> Result<()> {
        let mut child = Command::new("/bin/cat")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let stdin = child.stdin.take().context("stdin")?;
        let result = super::write_input(stdin, b"request", Instant::now());
        let output = child.wait_with_output()?;
        assert!(result.is_err_and(|error| error.kind() == std::io::ErrorKind::TimedOut));
        assert!(output.status.success() && output.stdout.is_empty());
        Ok(())
    }

    #[test]
    fn full_stdin_respects_the_callers_deadline() -> Result<()> {
        let mut child = Command::new("/bin/sleep")
            .arg("5")
            .stdin(Stdio::piped())
            .spawn()?;
        let stdin = child.stdin.take().context("stdin")?;
        let payload = vec![0_u8; 2 * 1024 * 1024];
        let started = Instant::now();
        let result = super::write_input(stdin, &payload, started + Duration::from_millis(100));
        let _ = child.kill();
        child.wait()?;
        assert!(result.is_err_and(|error| error.kind() == std::io::ErrorKind::TimedOut));
        assert!(started.elapsed() < Duration::from_secs(2));
        Ok(())
    }

    #[test]
    fn exited_child_is_observed_unreaped() -> Result<()> {
        let mut child = Command::new("/usr/bin/true").spawn()?;
        let exit = wait_exit(&child, Instant::now() + Duration::from_secs(5))?;
        ensure!(matches!(exit, Exit::Exited), "true did not exit");
        ensure!(child.wait()?.success(), "unreaped status lost");
        Ok(())
    }

    #[test]
    fn deadline_leaves_child_killable() -> Result<()> {
        let mut child = Command::new("/bin/sleep").arg("5").spawn()?;
        let started = Instant::now();
        let exit = wait_exit(&child, started + Duration::from_millis(100))?;
        ensure!(matches!(exit, Exit::DeadlinePassed), "sleep exited early");
        ensure!(started.elapsed() < Duration::from_secs(2), "wait overran deadline");
        child.kill()?;
        ensure!(!child.wait()?.success(), "killed child reported success");
        Ok(())
    }

    #[test]
    fn output_is_read_to_eof_and_bounded() -> Result<()> {
        let mut child = Command::new("/bin/echo")
            .arg("hello")
            .stdout(Stdio::piped())
            .spawn()?;
        let stdout = child.stdout.take().context("stdout")?;
        let deadline = Instant::now() + Duration::from_secs(5);
        let output = read_output(stdout, 64, deadline)?;
        ensure!(
            matches!(output, Output::Complete(ref bytes) if bytes == b"hello\n"),
            "echo output"
        );
        child.wait()?;
        let mut child = Command::new("/bin/echo")
            .arg("hello")
            .stdout(Stdio::piped())
            .spawn()?;
        let stdout = child.stdout.take().context("stdout")?;
        ensure!(
            matches!(read_output(stdout, 3, deadline)?, Output::Oversize),
            "oversize output accepted"
        );
        child.wait()?;
        Ok(())
    }
}
