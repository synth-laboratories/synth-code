//! Flock custody is inherited by the adapter and its app-server on exec.
use anyhow::{Context, Result, ensure};
use std::{
    fs::{self, File},
    io::{self, Read},
    os::fd::AsRawFd,
    path::{Path, PathBuf},
    sync::{
        PoisonError, RwLock,
        atomic::{AtomicU64, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use tokio::process::{Child, Command};

const GROUP_RELEASE_TIMEOUT: Duration = Duration::from_secs(2);
const CUSTODY_RECHECK_INTERVAL: Duration = Duration::from_millis(5);

static NEXT_RECORD: AtomicU64 = AtomicU64::new(1);

// A shutdown scan must see complete custody records and exclude new processes
// until exit. Normal spawns and releases can still proceed concurrently.
static CUSTODY: RwLock<()> = RwLock::new(());

pub(crate) fn shutdown(state: &Path, status: i32) -> ! {
    let _exclusive = CUSTODY.write().unwrap_or_else(PoisonError::into_inner);
    if let Err(error) = recover(state) {
        eprintln!("adapter_shutdown_failed: {error:#}");
        std::process::exit(1);
    }
    std::process::exit(status)
}

pub struct Group {
    pgid: i32,
    path: PathBuf,
    released: bool,
}

impl Group {
    pub fn spawn(directory: &Path, command: &mut Command) -> Result<(Child, Self, i32)> {
        let _shared = CUSTODY.read().unwrap_or_else(PoisonError::into_inner);
        let nonce = NEXT_RECORD.fetch_add(1, Ordering::Relaxed);
        let pending = directory.join(format!("{}-{nonce}.pending", std::process::id()));
        let custody = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&pending)?;
        custody.try_lock().context("adapter_custody_lock")?;
        let fd = custody.as_raw_fd();
        // SAFETY: pwrite, getpid and fcntl are async-signal-safe. The parent
        // keeps the custody descriptor open until spawn returns. The PGID
        // is recorded before the child can execute any provider code.
        unsafe {
            command.pre_exec(move || {
                let leader = libc::getpid().to_ne_bytes();
                let written = libc::pwrite(fd, leader.as_ptr().cast(), leader.len(), 0);
                if written < 0 {
                    return Err(io::Error::last_os_error());
                }
                if written as usize != leader.len() {
                    return Err(io::ErrorKind::WriteZero.into());
                }
                if libc::fcntl(fd, libc::F_SETFD, 0) == -1 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = match command.spawn() {
            Ok(child) => child,
            Err(error) => {
                fs::remove_file(&pending).context("remove_unspawned_adapter_custody")?;
                return Err(error.into());
            }
        };
        let pgid = i32::try_from(child.id().context("missing_provider_pid")?)?;
        ensure!(pgid > 1, "invalid_adapter_pgid");
        let path = directory.join(format!("{pgid}-{nonce}.pgid"));
        fs::rename(pending, &path)?;
        File::open(directory)?.sync_all()?;
        // Keep the lock held only by the adapter and its app-server. Until the
        // caller writes stdin, adapter EOF aborts startup without running work.
        drop(custody);
        let group = Self {
            pgid,
            path,
            released: false,
        };
        Ok((child, group, fd))
    }

    pub fn release(&mut self) -> Result<()> {
        let _shared = CUSTODY.read().unwrap_or_else(PoisonError::into_inner);
        if !self.released {
            recover_group(&self.path, Some(self.pgid))?;
            self.released = true;
        }
        Ok(())
    }
}

impl Drop for Group {
    fn drop(&mut self) {
        if let Err(error) = self.release() {
            eprintln!("adapter_group_cleanup pgid={} error={error:#}", self.pgid);
        }
    }
}

fn recover_group(path: &Path, expected: Option<i32>) -> Result<()> {
    let mut custody = fs::OpenOptions::new().read(true).write(true).open(path)?;
    match custody.try_lock() {
        Ok(()) => (), // The last owner exited; the number may name another group.
        Err(std::fs::TryLockError::WouldBlock) => {
            let mut marker = [0; size_of::<i32>()];
            custody
                .read_exact(&mut marker)
                .context("adapter_custody_pgid")?;
            let pgid = i32::from_ne_bytes(marker);
            ensure!(
                pgid > 1 && expected.is_none_or(|expected| pgid == expected),
                "invalid_adapter_pgid"
            );
            // SAFETY: the inherited lock and matching PGID fence stale records.
            let signal = unsafe { libc::kill(-pgid, libc::SIGKILL) };
            if signal == -1 {
                let error = io::Error::last_os_error();
                match error.raw_os_error() {
                    // The group can exit between the lock check and the signal.
                    Some(libc::ESRCH) => wait_for_release(&custody)?,
                    // Hosted macOS can report EPERM in that window. Require the
                    // lock to become available before accepting cleanup.
                    Some(libc::EPERM) => wait_for_release(&custody)
                        .with_context(|| format!("adapter_group_signal: {error}"))?,
                    _ => return Err(error).context("adapter_group_signal"),
                }
            } else {
                wait_for_release(&custody)?;
            }
        }
        Err(error) => return Err(error).context("adapter_custody_read"),
    }
    fs::remove_file(path)?;
    Ok(())
}

fn wait_for_release(custody: &File) -> Result<()> {
    let deadline = Instant::now() + GROUP_RELEASE_TIMEOUT;
    loop {
        match custody.try_lock() {
            Ok(()) => return Ok(()),
            Err(std::fs::TryLockError::WouldBlock) => {
                ensure!(Instant::now() < deadline, "adapter_group_release_timeout");
                thread::sleep(CUSTODY_RECHECK_INTERVAL);
            }
            Err(error) => return Err(error).context("adapter_custody_release_check"),
        }
    }
}

pub fn recover(state: &Path) -> Result<PathBuf> {
    let directory = state.join("adapters");
    fs::create_dir_all(&directory)?;
    for entry in fs::read_dir(&directory)? {
        let path = entry?.path();
        match path.extension().and_then(|s| s.to_str()) {
            Some("pgid") => {
                let (pgid, _) = path
                    .file_stem()
                    .and_then(|s| s.to_str())
                    .and_then(|name| name.split_once('-'))
                    .context("invalid_pgid_filename")?;
                recover_group(
                    &path,
                    Some(pgid.parse::<i32>().context("invalid_pgid_filename")?),
                )?;
            }
            // An interrupted spawn can leave the recorded child under its
            // pending name. The pre-exec marker still fences the group.
            Some("pending") => recover_group(&path, None)?,
            _ => (),
        }
    }
    Ok(directory)
}
