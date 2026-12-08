//! Nudge the node's claim loop after a step commits tool calls (SYN-6299).
//!
//! The run supervisor's ticker pass, which claims ready module jobs, runs on owner
//! commands, turn completions and due deadlines. A step's `delegate_subagents` call
//! commits inside a turn that keeps stepping, so without this nudge the delegated
//! children wait, unclaimed, until the parent's turn ends. A live Core that keeps
//! reading files then starves its own children (Dec 7 QA: `pending_init` until the
//! session window closed, and zero child-to-Core deliveries).
//!
//! The nudge is a hint and idempotent: the pass re-reads the committed journal.

use std::sync::OnceLock;

/// Wakes the node's claim loop (`RunSupervisors::wake_advice`).
pub(crate) type Nudge = Box<dyn Fn() + Send + Sync>;

static NUDGE: OnceLock<Nudge> = OnceLock::new();

/// Typed refusal: a second nudge install.
#[derive(Debug)]
pub(crate) struct ClaimNudgeAlreadyInstalled;

impl std::fmt::Display for ClaimNudgeAlreadyInstalled {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("claim_nudge_already_installed: the claim loop nudge is process-wide")
    }
}

impl std::error::Error for ClaimNudgeAlreadyInstalled {}

/// Install the process-wide nudge once, at node start.
pub(crate) fn install(nudge: Nudge) -> anyhow::Result<()> {
    NUDGE.set(nudge).map_err(|_| ClaimNudgeAlreadyInstalled.into())
}

/// Wake the claim loop after a commit. Before install (tests, tools) there is no
/// claim loop to wake.
pub(crate) fn nudge() {
    if let Some(nudge) = NUDGE.get() {
        nudge();
    }
}
