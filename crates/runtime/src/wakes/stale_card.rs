//! lane:followups. The approval card a delayed signal (`approval.pending>N`) armed on.
//!
//! A delayed signal arms on the first card still waiting after its start, waits out the
//! delay, and fires only if that card is still waiting then. A card answered before the
//! threshold settles the wake as `wake.skipped {reason: card_answered}` with no wake input,
//! and the wake goes back to watching from that card, so a later card is never missed.
//! After a firing, re-arm resumes from the fired card for the same reason ([`super::rearm`]).
use anyhow::{Context, Result, bail};
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::json;

use crate::journal::append_explicit;
use crate::provider_approval::ApprovalPhase;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_steps::{CALL_AWAITING_APPROVAL, TOOL_APPROVAL_PENDING};

use super::Trigger;

/// The journaled kind of a delayed wake settled without waking its role.
pub(crate) const WAKE_SKIPPED: &str = "wake.skipped";

/// A provider approval card's journal kind (`provider_approval.rs`).
const PROVIDER_APPROVAL_REQUESTED: &str = "approval.requested";

/// Whether a card still waits for its owner.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CardState {
    Pending,
    Answered,
}

/// Why a wake settled without firing. Closed.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SkipReason {
    /// The card the wake armed on was answered before the threshold passed.
    CardAnswered,
    /// A Visualizer's terminal panels had no new evidence since the previous cadence.
    IdleTerminalPanels,
    /// All streams ended successfully and the previous review left no panel to watch.
    IdleEndedStreams,
    /// The target role left the active agent roster while wake delivery was queued or in flight.
    RoleRemoved,
    /// Autonomous wake chain reached `MAX_REACTION_DEPTH` without intervening owner input.
    ReactionDepthExceeded,
}

/// The journal kind of the event at `seq`, when there is one: a fired trigger names the
/// kind that matched, not the source's primary kind.
pub(crate) fn kind_at(tx: &Transaction<'_>, run: &str, seq: i64) -> Result<Option<String>> {
    Ok(tx
        .query_row("SELECT kind FROM events WHERE run=? AND seq=?", params![run, seq], |r| r.get(0))
        .optional()?)
}

/// The state of the card journaled at `seq`: a provider `approval.requested` or a stepped
/// `tool.approval_pending`. Any other event there is `wake_card_kind_unknown`.
pub(crate) fn card_state(tx: &Transaction<'_>, run: &str, seq: i64) -> Result<CardState> {
    let (kind, turn, step, call_id): (String, Option<String>, Option<i64>, Option<String>) = tx
        .query_row(
            "SELECT e.kind,m.turn,json_extract(e.payload,'$.step'),json_extract(e.payload,'$.call_id')
             FROM events e LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
             WHERE e.run=? AND e.seq=?",
            params![run, seq],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .with_context(|| format!("wake_card_missing: run={run} seq={seq}"))?;
    let pending = match kind.as_str() {
        PROVIDER_APPROVAL_REQUESTED => tx
            .query_row(
                "SELECT phase FROM provider_approvals WHERE run=? AND seq=?",
                params![run, seq],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .is_some_and(|phase| phase == ApprovalPhase::Pending.as_str()),
        TOOL_APPROVAL_PENDING => tx
            .query_row(
                "SELECT state FROM turn_step_calls WHERE run=? AND turn=? AND step=? AND call_id=?",
                params![run, turn, step, call_id],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .is_some_and(|state| state == CALL_AWAITING_APPROVAL),
        other => bail!("wake_card_kind_unknown: run={run} seq={seq} kind={other}"),
    };
    Ok(if pending { CardState::Pending } else { CardState::Answered })
}

/// Journal `wake.skipped {key, role, trigger, reason, observed_at}`: the wake settles with no
/// input to its role.
pub(crate) fn journal_skip(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    trigger: &Trigger,
    reason: SkipReason,
    observed_ms: i64,
) -> Result<i64> {
    let cause = super::latest_seq(tx, run)?;
    append_explicit(
        tx,
        run,
        WAKE_SKIPPED,
        cause,
        json!({
            "key": key,
            "role": role,
            "trigger": trigger,
            "reason": reason,
            "observed_at": observed_ms,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake"),
            subject: SubjectId::Wake(key),
            turn: None,
            kind_version: 1,
        },
    )
}
