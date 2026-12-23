//! Why a subagent's node closed, and every word said about it.
//!
//! The journal keeps the typed cause (`settlement_cause`), and the turn's `turn.finished`
//! fact keeps the typed fault. A parent agent and the owner read words, never a code: a code
//! in the report was repeated to the owner, and said nothing about who stopped the subagent.

use engine_core::lifecycle::CancelReason;
use serde::{Deserialize, Serialize};

use crate::fault::FaultCode;

/// Typed terminal settlement cause projected from a node's linked `turn.finished` receipt so
/// deadline expirations stay distinct from user cancellations while preserving `AgentStatus`.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SettlementCause {
    Completed,
    Failed,
    TimedOut,
    Cancelled,
    RunCancelled,
    Replaced,
    BudgetExceeded,
    DaemonRestarted,
    PluginRevoked,
    Unknown,
}

impl SettlementCause {
    /// The state word both clients show.
    pub(crate) const fn label(self) -> &'static str {
        match self {
            Self::Completed => "Done",
            Self::Failed => "Failed",
            Self::TimedOut => "Timed out",
            Self::Cancelled => "Cancelled",
            Self::RunCancelled => "Run closed",
            Self::Replaced => "Superseded",
            Self::BudgetExceeded => "Budget exceeded",
            Self::DaemonRestarted => "Restarted",
            Self::PluginRevoked => "Plugin revoked",
            Self::Unknown => "Unknown",
        }
    }

    pub(crate) const fn from_cancel_reason(reason: CancelReason) -> Self {
        match reason {
            CancelReason::Deadline => Self::TimedOut,
            CancelReason::User => Self::Cancelled,
            CancelReason::RunCancel => Self::RunCancelled,
            CancelReason::Replaced => Self::Replaced,
            CancelReason::Budget => Self::BudgetExceeded,
            CancelReason::DaemonRestart => Self::DaemonRestarted,
            CancelReason::PluginRevoked => Self::PluginRevoked,
        }
    }

    /// Why the work is not finished, as its parent reads it. `Failed` is said by [`failure`].
    const fn unfinished(self) -> &'static str {
        match self {
            Self::Cancelled => {
                "the owner stopped it. Its work is not finished. Say so, and leave that work undone \
                 unless the owner asks for it"
            }
            Self::TimedOut => "it ran out of time",
            Self::BudgetExceeded => "it reached its output limit",
            Self::RunCancelled => "the run was closed",
            Self::Replaced => "a newer turn took its place",
            Self::DaemonRestarted => "Synth Code restarted while it ran",
            Self::PluginRevoked => "the owner withdrew access to a plugin it was using",
            Self::Failed => "it failed",
            Self::Completed | Self::Unknown => "how it ended is not known",
        }
    }
}

/// The fault that says more than the cause does. A turn that the provider broke off settles as
/// `cancelled` too, and nobody may read that as the owner's stop.
fn telling(cause: SettlementCause, fault: Option<FaultCode>) -> Option<FaultCode> {
    fault.filter(|fault| {
        cause == SettlementCause::Failed
            || (cause == SettlementCause::Cancelled && *fault == FaultCode::Interrupted)
    })
}

/// A failure in words: `fault.rs` says what went wrong, and a refusal is not a breakdown.
fn failure(fault: FaultCode) -> String {
    let verb = if fault.is_refusal() { "was refused" } else { "failed" };
    format!("it {verb} ({})", fault.label())
}

/// What a settled subagent leaves behind.
#[derive(Clone, Copy)]
pub(crate) enum Left<'a> {
    /// Its final answer.
    Answer(&'a str),
    /// It ended before an answer: the text it had written, and the fault that ended its turn.
    /// A node that was closed without a turn has no fault.
    Unfinished { said: &'a str, fault: Option<FaultCode> },
}

impl<'a> Left<'a> {
    /// A completed turn's answer; a tool-only turn has none, which is an empty answer.
    pub(crate) fn answer(text: Option<&'a str>) -> Self {
        Self::Answer(text.unwrap_or_default())
    }

    /// The closed node's own text. Its state word stands beside it, so only a failure adds words.
    pub(crate) fn closing(self, cause: SettlementCause) -> String {
        match self {
            Self::Answer(text) => text.to_owned(),
            Self::Unfinished { said, fault } => match telling(cause, fault) {
                Some(fault) => format!("{}\n{}", said.trim(), fault.label()).trim().to_owned(),
                None => said.trim().to_owned(),
            },
        }
    }

    /// The report that the parent agent reads about subagent `node`.
    pub(crate) fn report(self, node: &str, cause: SettlementCause) -> String {
        let (said, fault) = match self {
            Self::Answer(text) => return format!("Subagent {node} completed: {text}"),
            Self::Unfinished { said, fault } => (said.trim(), fault),
        };
        let why = telling(cause, fault).map_or_else(|| cause.unfinished().to_owned(), failure);
        let mut report = format!("Subagent {node} did not finish: {why}.");
        if !said.is_empty() {
            report.push_str(&format!(" What it had written: {said}"));
        }
        report
    }
}

#[cfg(test)]
#[path = "settlement_cause_tests.rs"]
mod tests;
