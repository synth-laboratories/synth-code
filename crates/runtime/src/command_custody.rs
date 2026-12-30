//! Whether anything can still act for a `command_run` job.
//!
//! The launcher locks `worker.lease` and hands it to the supervisor, which locks `command.lease`
//! and hands it to the command (python/synth_code/command_custody.py). The kernel drops a lock when
//! its last holder dies, so a free lease proves the holder is gone. A process id would not: it may
//! name another process later. The command is asked for separately because it can outlive a killed
//! supervisor and still write.
use std::{fs::TryLockError, io::ErrorKind, path::Path};

use anyhow::{Context, Result};

pub(crate) const WORKER_LEASE: &str = "worker.lease";
pub(crate) const COMMAND_LEASE: &str = "command.lease";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Custody {
    /// The supervisor or its command is alive.
    Held,
    /// Neither is, and neither can come back.
    Released,
    /// An earlier launcher took no lease, so nothing here tells a dead worker from a live one.
    NotRecorded,
}

pub(crate) enum Lease {
    Held,
    Free,
    Absent,
}

pub(crate) fn of(root: &Path) -> Result<Custody> {
    Ok(match lease(&root.join(WORKER_LEASE))? {
        Lease::Held => Custody::Held,
        Lease::Absent => Custody::NotRecorded,
        Lease::Free => match lease(&root.join(COMMAND_LEASE))? {
            Lease::Held => Custody::Held,
            // The supervisor takes this lease before it starts the command: absent, none started.
            Lease::Free | Lease::Absent => Custody::Released,
        },
    })
}

pub(crate) fn lease(path: &Path) -> Result<Lease> {
    let unreadable = || format!("command_lease_unreadable: {}", path.display());
    let file = match crate::script_result::open_regular(path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(Lease::Absent),
        Err(error) => return Err(error).with_context(unreadable),
    };
    match file.try_lock_shared() {
        Ok(()) => Ok(Lease::Free),
        Err(TryLockError::WouldBlock) => Ok(Lease::Held),
        Err(TryLockError::Error(error)) => Err(error).with_context(unreadable),
    }
}
