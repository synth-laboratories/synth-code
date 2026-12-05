//! Read-only remnants of the retired native agent tools (`agent.tool`).
//!
//! Journals written before the retirement carry the receipt and monitor
//! tables and `monitor.status` facts; the schema stays so they still open and
//! the monitor state stays so their history still reads.

use serde::{Deserialize, Serialize};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS agent_tool_receipts(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    operation TEXT NOT NULL,
    request TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY(run,turn,operation),
    FOREIGN KEY(run,turn) REFERENCES turns(run,id)
);
CREATE TABLE IF NOT EXISTS agent_monitor(
    run TEXT PRIMARY KEY REFERENCES runs,
    seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    awake INTEGER NOT NULL CHECK(awake IN (0,1))
);";

/// A recorded monitor's state, as old `monitor.status` facts spell it.
#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MonitorState {
    Running,
    Waiting,
    Done,
    Blocked,
}

impl MonitorState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Waiting => "waiting",
            Self::Done => "done",
            Self::Blocked => "blocked",
        }
    }
}
