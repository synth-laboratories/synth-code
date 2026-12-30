//! How Core hears of a swarm that says nothing any more. The ticker's pass over the launches (`super::notify_ended`)
//! asks here for each one without an end. A process that is gone, or that runs past its longest time, is closed by
//! `swarm_adapter.py`, workers first; the next pass reads the end it wrote down. The journal waits for none of that.

use std::{
    collections::BTreeSet,
    path::Path,
    sync::{Mutex, PoisonError},
};

use serde_json::json;

use crate::command_custody::{Lease, lease};

const OVERDUE_MS: i64 = engine_core::limits::CORE_SWARM_OVERDUE_MS;
const SILENT_MS: i64 = engine_core::limits::CORE_SWARM_SILENT_MS;

/// What a pass does about a swarm whose record has no end.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Look {
    /// Its process runs and has time left.
    Works,
    /// Its process is gone: its workers and its record have to be closed.
    Lost,
    /// Its process still runs after its longest time.
    Overdue,
    /// Nobody closed it in time either. Core is told now.
    Silent,
}

/// FOLDER is the swarm's own; its process holds `run.lock` there until it ends, however it ends.
pub(super) fn look(folder: &Path, ends_by_ms: i64, observed_ms: i64) -> Look {
    if observed_ms >= ends_by_ms.saturating_add(SILENT_MS) {
        return Look::Silent;
    }
    if observed_ms >= ends_by_ms.saturating_add(OVERDUE_MS) {
        return Look::Overdue;
    }
    match lease(&folder.join("run.lock")) {
        Ok(Lease::Free | Lease::Absent) => Look::Lost,
        Ok(Lease::Held) => Look::Works,
        Err(error) => {
            eprintln!("swarm_lock_unreadable error={error:#}");
            Look::Works
        }
    }
}

/// Closes a swarm: its name, and whether it is overdue. The tests hand in a stand-in.
pub(super) type Close<'a> = &'a dyn Fn(&str, bool);

/// Close SWARM beside the ticker, once at a time. What failed is tried again by a later pass.
pub(super) fn close(swarm: &str, overdue: bool) {
    static CLOSING: Mutex<BTreeSet<String>> = Mutex::new(BTreeSet::new());
    if !CLOSING.lock().unwrap_or_else(PoisonError::into_inner).insert(swarm.to_owned()) {
        return;
    }
    let name = swarm.to_owned();
    let started = std::thread::Builder::new().name("swarm-close".into()).spawn(move || {
        let request = json!({"do": "end", "swarm": name, "overdue": overdue});
        let ended = super::adapter::ask(&request).and_then(|answer| super::adapter::part(answer, "ended"));
        if let Err(
            crate::effect_delivery::file_authority::ApplyFailure::Refused(error)
            | crate::effect_delivery::file_authority::ApplyFailure::InDoubt(error),
        ) = ended
        {
            eprintln!("swarm_close_failed swarm={name} error={error:#}");
        }
        CLOSING.lock().unwrap_or_else(PoisonError::into_inner).remove(&name);
    });
    if let Err(error) = started {
        CLOSING.lock().unwrap_or_else(PoisonError::into_inner).remove(swarm);
        eprintln!("swarm_close_failed swarm={swarm} error={error}");
    }
}
