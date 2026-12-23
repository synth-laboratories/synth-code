use super::{
    AdapterId, EntityId, EntityKind, LifecycleError, Timestamp, TransitionRefused,
    confirm_destination,
};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum CancelReason {
    User,
    RunCancel,
    Replaced,
    Budget,
    Deadline,
    DaemonRestart,
    /// The owner revoked a plugin whose read the turn was waiting for.
    PluginRevoked,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum TurnOutcome {
    Completed,
    Failed,
    Cancelled { reason: CancelReason },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Turn {
    Reserved {
        context: EntityId,
    },
    Running {
        adapter: AdapterId,
    },
    Stopping {
        adapter: AdapterId,
        deadline: Timestamp,
        reason: CancelReason,
    },
    Finished {
        outcome: TurnOutcome,
    },
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum TurnChange {
    Start {
        adapter: AdapterId,
    },
    Stop {
        deadline: Timestamp,
        reason: CancelReason,
    },
    Finish {
        outcome: TurnOutcome,
    },
    ForceCancel {
        at: Timestamp,
    },
}

impl Turn {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Reserved { .. } => "reserved",
            Self::Running { .. } => "running",
            Self::Stopping { .. } => "stopping",
            Self::Finished { .. } => "finished",
        }
    }

    pub fn advance(&self, change: &TurnChange) -> Result<Self, LifecycleError> {
        let from = self.phase();
        let action = change.name();
        let next = match (self, change) {
            (Self::Reserved { .. }, TurnChange::Start { adapter }) => Self::Running {
                adapter: adapter.clone(),
            },
            (Self::Running { adapter }, TurnChange::Stop { deadline, reason }) => Self::Stopping {
                adapter: adapter.clone(),
                deadline: *deadline,
                reason: *reason,
            },
            (Self::Running { .. } | Self::Stopping { .. }, TurnChange::Finish { outcome }) => {
                Self::Finished { outcome: *outcome }
            }
            (
                Self::Stopping {
                    deadline, reason, ..
                },
                TurnChange::ForceCancel { at },
            ) => {
                if at < deadline {
                    return Err(LifecycleError::BeforeDeadline {
                        at: *at,
                        minimum: *deadline,
                    });
                }
                Self::Finished {
                    outcome: TurnOutcome::Cancelled { reason: *reason },
                }
            }
            _ => {
                return Err(TransitionRefused {
                    entity: EntityKind::Turn,
                    from,
                    action,
                }
                .into());
            }
        };
        confirm_destination(EntityKind::Turn, from, action, next, Self::phase)
    }
}

impl TurnChange {
    pub const fn name(&self) -> &'static str {
        match self {
            Self::Start { .. } => "start",
            Self::Stop { .. } => "stop",
            Self::Finish { .. } => "finish",
            Self::ForceCancel { .. } => "force_cancel",
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum ToolOutcome {
    Succeeded,
    Failed { exit_code: Option<i32> },
    Aborted { after_ms: u64, inferred: bool },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Tool {
    Started {
        turn: EntityId,
    },
    Finished {
        turn: EntityId,
        outcome: ToolOutcome,
    },
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum ToolChange {
    Finish { outcome: ToolOutcome },
}

impl Tool {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Started { .. } => "started",
            Self::Finished { .. } => "finished",
        }
    }

    pub fn advance(&self, change: &ToolChange) -> Result<Self, LifecycleError> {
        let from = self.phase();
        let Self::Started { turn } = self else {
            return Err(TransitionRefused {
                entity: EntityKind::Tool,
                from,
                action: "finish",
            }
            .into());
        };
        let ToolChange::Finish { outcome } = change;
        let next = Self::Finished {
            turn: turn.clone(),
            outcome: *outcome,
        };
        confirm_destination(EntityKind::Tool, from, "finish", next, Self::phase)
    }
}
