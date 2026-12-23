//! Typed states and the executable transition table specified in `specs/*.ioa.toml`.

mod delivery;
mod layout;
mod plugin;
mod scheduling;
mod turn;

pub use delivery::{
    Effect, EffectChange, EffectPhase, Input, InputChange, NonDelivery, UpstreamRefusal,
};
pub use layout::{ViewRevision, ViewRevisionChange, ViewRevisionError};
pub use plugin::{Plugin, PluginChange};
pub use scheduling::{
    AgentStatus, Composition, CompositionChange, Job, JobChange, MAX_REACTION_DEPTH, Node,
    NodeChange, ReactionDepth, Run, RunChange, Wake, WakeChange,
};
pub use turn::{CancelReason, Tool, ToolChange, ToolOutcome, Turn, TurnChange, TurnOutcome};

use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(transparent)]
pub struct EntityId(pub String);

#[derive(Clone, Debug, Deserialize, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(transparent)]
pub struct AdapterId(pub String);

#[derive(Clone, Debug, Deserialize, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(transparent)]
pub struct OperationId(pub String);

/// Milliseconds in the clock domain supplied by the shell.
#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(transparent)]
pub struct Timestamp(pub u64);

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub enum EntityKind {
    Turn,
    Tool,
    Input,
    Effect,
    Node,
    Wake,
    Job,
    Composition,
    Run,
    Plugin,
    ViewState,
}

macro_rules! transition_table {
    (
        $( $kind:ident => $name:literal { $( $from:literal, $action:literal => $to:literal; )+ } )+
    ) => {
        impl EntityKind {
            pub const fn name(self) -> &'static str {
                match self {
                    $( Self::$kind => $name, )+
                }
            }
        }

        pub const TRANSITIONS: &[Transition] = &[
            $(
                $( Transition { entity: $name, from: $from, action: $action, to: $to }, )+
            )+
        ];

        pub fn transition(
            entity: EntityKind,
            from: &'static str,
            action: &'static str,
        ) -> Result<&'static str, TransitionRefused> {
            let destination = match entity {
                $(
                    EntityKind::$kind => match (from, action) {
                        $( ($from, $action) => Some($to), )+
                        _ => None,
                    },
                )+
            };
            destination.ok_or(TransitionRefused { entity, from, action })
        }
    };
}

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub struct Transition {
    pub entity: &'static str,
    pub from: &'static str,
    pub action: &'static str,
    pub to: &'static str,
}

transition_table! {
    Turn => "turn" {
        "reserved", "start" => "running";
        "running", "stop" => "stopping";
        "running", "finish" => "finished";
        "stopping", "finish" => "finished";
        "stopping", "force_cancel" => "finished";
    }
    Tool => "tool" {
        "started", "finish" => "finished";
    }
    Input => "input" {
        "received", "queue" => "queued";
        "queued", "admit" => "admitted";
        "queued", "steer" => "steered";
        "queued", "withdraw" => "withdrawn";
        "queued", "not_deliver" => "not_delivered";
        "queued", "quarantine" => "quarantined";
        "admitted", "requeue" => "queued";
    }
    Effect => "effect" {
        "proposed", "approve" => "approved";
        "proposed", "deny" => "denied";
        "approved", "deny" => "denied";
        "claimed", "deny" => "denied";
        "proposed", "defer" => "deferred";
        "proposed", "supersede" => "superseded";
        "approved", "claim" => "claimed";
        "claimed", "reclaim" => "claimed";
        "claimed", "dispatch" => "dispatching";
        "dispatching", "succeed" => "succeeded";
        "dispatching", "refuse" => "refused";
        "dispatching", "mark_in_doubt" => "in_doubt";
        "dispatching", "lookup_succeeded" => "succeeded";
        "in_doubt", "lookup_succeeded" => "succeeded";
        "dispatching", "lookup_refused" => "refused";
        "in_doubt", "lookup_refused" => "refused";
        "dispatching", "lookup_definitely_absent" => "approved";
        "in_doubt", "lookup_definitely_absent" => "approved";
    }
    Node => "node" {
        "open", "update_status" => "open";
        "open", "close" => "closed";
    }
    Wake => "wake" {
        "scheduled", "fire" => "fired";
        "scheduled", "block" => "blocked";
        "scheduled", "supersede" => "superseded";
        "blocked", "supersede" => "superseded";
        "blocked", "reschedule" => "scheduled";
    }
    Job => "job" {
        "ready", "claim" => "claimed";
        "claimed", "start" => "running";
        "running", "complete" => "done";
        "ready", "pause" => "paused";
        "claimed", "pause" => "paused";
        "running", "pause" => "paused";
        "claimed", "fail" => "failed";
        "running", "fail" => "failed";
        "paused", "resume" => "ready";
        "ready", "cancel" => "failed";
        "paused", "cancel" => "failed";
    }
    Composition => "composition" {
        "active", "transition" => "active";
        "active", "block" => "blocked";
        "blocked", "wake" => "active";
        "active", "return" => "returned";
    }
    Plugin => "plugin" {
        "discovered", "validate" => "validated";
        "validated", "mount" => "mounted";
        "unmounted", "mount" => "mounted";
        "mounted", "activate" => "active";
        "active", "degrade" => "degraded";
        "degraded", "recover" => "active";
        "validated", "unmount" => "unmounted";
        "mounted", "unmount" => "unmounted";
        "active", "unmount" => "unmounted";
        "degraded", "unmount" => "unmounted";
        "unmounted", "unmount" => "unmounted";
    }
    ViewState => "view_state" {
        "committed", "observe" => "committed";
        "committed", "preview" => "preview";
        "preview", "discard_preview" => "committed";
        "committed", "stage_write" => "writing";
        "writing", "commit_write" => "committed";
        "committed", "stage_undo" => "undoing";
        "undoing", "commit_undo" => "committed";
    }
    Run => "run" {
        "active", "pause" => "paused";
        "paused", "resume" => "active";
        "active", "finish" => "finished";
        "paused", "finish" => "finished";
    }
}

#[derive(Clone, Debug, Eq, PartialEq, thiserror::Error)]
#[error("{entity:?} refuses {action} from {from}")]
pub struct TransitionRefused {
    pub entity: EntityKind,
    pub from: &'static str,
    pub action: &'static str,
}

#[derive(Clone, Debug, Eq, PartialEq, thiserror::Error)]
pub enum LifecycleError {
    #[error(transparent)]
    Transition(#[from] TransitionRefused),
    #[error(
        "{entity:?} transition {action} from {from} has inconsistent destination {actual}, expected {expected}"
    )]
    InconsistentTable {
        entity: EntityKind,
        from: &'static str,
        action: &'static str,
        expected: &'static str,
        actual: &'static str,
    },
    #[error("action at {at:?} is before {minimum:?}")]
    BeforeDeadline { at: Timestamp, minimum: Timestamp },
    #[error("action at {at:?} is at or after {deadline:?}")]
    DeadlineElapsed { at: Timestamp, deadline: Timestamp },
    #[error("lease ends at {lease_until:?}; it must end after {at:?}")]
    InvalidLease {
        at: Timestamp,
        lease_until: Timestamp,
    },
    #[error("effect operation mismatch: expected {expected:?}, got {actual:?}")]
    StaleOperation {
        expected: OperationId,
        actual: OperationId,
    },
    #[error("lease mismatch: expected {expected:?}, got {actual:?}")]
    StaleLease {
        expected: Timestamp,
        actual: Timestamp,
    },
}

fn confirm_destination<T>(
    entity: EntityKind,
    from: &'static str,
    action: &'static str,
    next: T,
    phase: impl FnOnce(&T) -> &'static str,
) -> Result<T, LifecycleError> {
    let expected = transition(entity, from, action)?;
    let actual = phase(&next);
    if expected != actual {
        return Err(LifecycleError::InconsistentTable {
            entity,
            from,
            action,
            expected,
            actual,
        });
    }
    Ok(next)
}
