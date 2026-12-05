use super::{
    EntityId, EntityKind, LifecycleError, Timestamp, TransitionRefused, confirm_destination,
};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum AgentStatus {
    PendingInit,
    Running,
    Interrupted,
    Completed,
    Errored,
    Shutdown,
}

impl AgentStatus {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::PendingInit => "pending_init",
            Self::Running => "running",
            Self::Interrupted => "interrupted",
            Self::Completed => "completed",
            Self::Errored => "errored",
            Self::Shutdown => "shutdown",
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Node {
    Open { status: AgentStatus },
    Closed,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum NodeChange {
    UpdateStatus { status: AgentStatus },
    Close,
}

impl Node {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Open { .. } => "open",
            Self::Closed => "closed",
        }
    }

    pub fn advance(&self, change: &NodeChange) -> Result<Self, LifecycleError> {
        let (action, next) = match change {
            NodeChange::UpdateStatus { status } => {
                ("update_status", Self::Open { status: *status })
            }
            NodeChange::Close => ("close", Self::Closed),
        };
        confirm_destination(EntityKind::Node, self.phase(), action, next, Self::phase)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Wake {
    Scheduled { at: Timestamp },
    Fired,
    Blocked,
    Superseded,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum WakeChange {
    Fire { at: Timestamp },
    Block,
    Supersede,
    Reschedule { at: Timestamp },
}

impl Wake {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Scheduled { .. } => "scheduled",
            Self::Fired => "fired",
            Self::Blocked => "blocked",
            Self::Superseded => "superseded",
        }
    }

    pub fn advance(&self, change: &WakeChange) -> Result<Self, LifecycleError> {
        let from = self.phase();
        let (action, next) = match change {
            WakeChange::Fire { at } => {
                let Self::Scheduled { at: minimum } = self else {
                    return Err(TransitionRefused {
                        entity: EntityKind::Wake,
                        from,
                        action: "fire",
                    }
                    .into());
                };
                if at < minimum {
                    return Err(LifecycleError::BeforeDeadline {
                        at: *at,
                        minimum: *minimum,
                    });
                }
                ("fire", Self::Fired)
            }
            WakeChange::Block => ("block", Self::Blocked),
            WakeChange::Supersede => ("supersede", Self::Superseded),
            WakeChange::Reschedule { at } => ("reschedule", Self::Scheduled { at: *at }),
        };
        confirm_destination(EntityKind::Wake, from, action, next, Self::phase)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Job {
    Ready,
    Claimed,
    Running,
    Done,
    Paused,
    Failed,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum JobChange {
    Claim,
    Start,
    Complete,
    Pause,
    Fail,
    Cancel,
    Resume,
}

impl Job {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Ready => "ready",
            Self::Claimed => "claimed",
            Self::Running => "running",
            Self::Done => "done",
            Self::Paused => "paused",
            Self::Failed => "failed",
        }
    }

    pub fn advance(&self, change: &JobChange) -> Result<Self, LifecycleError> {
        let (action, next) = match change {
            JobChange::Claim => ("claim", Self::Claimed),
            JobChange::Start => ("start", Self::Running),
            JobChange::Complete => ("complete", Self::Done),
            JobChange::Pause => ("pause", Self::Paused),
            JobChange::Fail => ("fail", Self::Failed),
            JobChange::Cancel => ("cancel", Self::Failed),
            JobChange::Resume => ("resume", Self::Ready),
        };
        confirm_destination(EntityKind::Job, self.phase(), action, next, Self::phase)
    }
}

/// Maximum synchronous chain of reactions to a committed source fact.
pub const MAX_REACTION_DEPTH: u8 = 8;

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct ReactionDepth(u8);

impl ReactionDepth {
    pub const fn occupied(self) -> u8 {
        self.0
    }

    pub fn descend(self) -> Option<Self> {
        (self.0 < MAX_REACTION_DEPTH).then(|| Self(self.0 + 1))
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Composition {
    Active { step: EntityId },
    Blocked { step: EntityId },
    Returned,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum CompositionChange {
    Transition { step: EntityId },
    Block,
    Wake,
    Return,
}

impl Composition {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Active { .. } => "active",
            Self::Blocked { .. } => "blocked",
            Self::Returned => "returned",
        }
    }

    pub fn advance(&self, change: &CompositionChange) -> Result<Self, LifecycleError> {
        let from = self.phase();
        let (action, next) = match (self, change) {
            (_, CompositionChange::Transition { step }) => {
                ("transition", Self::Active { step: step.clone() })
            }
            (Self::Active { step }, CompositionChange::Block) => {
                ("block", Self::Blocked { step: step.clone() })
            }
            (Self::Blocked { step }, CompositionChange::Wake) => {
                ("wake", Self::Active { step: step.clone() })
            }
            (_, CompositionChange::Return) => ("return", Self::Returned),
            (_, CompositionChange::Block) => {
                return Err(TransitionRefused {
                    entity: EntityKind::Composition,
                    from,
                    action: "block",
                }
                .into());
            }
            (_, CompositionChange::Wake) => {
                return Err(TransitionRefused {
                    entity: EntityKind::Composition,
                    from,
                    action: "wake",
                }
                .into());
            }
        };
        confirm_destination(EntityKind::Composition, from, action, next, Self::phase)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Run {
    Active,
    Paused,
    Finished,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum RunChange {
    Pause,
    Resume,
    Finish,
}

impl Run {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Active => "active",
            Self::Paused => "paused",
            Self::Finished => "finished",
        }
    }

    pub fn advance(&self, change: &RunChange) -> Result<Self, LifecycleError> {
        let (action, next) = match change {
            RunChange::Pause => ("pause", Self::Paused),
            RunChange::Resume => ("resume", Self::Active),
            RunChange::Finish => ("finish", Self::Finished),
        };
        confirm_destination(EntityKind::Run, self.phase(), action, next, Self::phase)
    }
}
