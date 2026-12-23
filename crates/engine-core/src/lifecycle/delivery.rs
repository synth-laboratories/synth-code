use super::{
    EntityId, EntityKind, LifecycleError, OperationId, Timestamp, TransitionRefused,
    confirm_destination,
};
use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum NonDelivery {
    TurnEnded,
    RunEnded,
    TargetUnavailable,
    Superseded,
    Deadline,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum UpstreamRefusal {
    Unauthorized,
    InvalidRequest,
    Unsupported,
    Rejected,
    DeliveryUnknown,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
pub enum Input {
    Received,
    Queued,
    Admitted { turn: EntityId },
    Steered { turn: EntityId },
    Withdrawn,
    NotDelivered { reason: NonDelivery },
    Quarantined { fault: UpstreamRefusal },
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum InputChange {
    Queue,
    Admit { turn: EntityId },
    Steer { turn: EntityId },
    Withdraw,
    NotDeliver { reason: NonDelivery },
    Quarantine { fault: UpstreamRefusal },
    /// The provider paused before the turn could answer: the input waits for a new turn.
    Requeue,
}

impl Input {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Received => "received",
            Self::Queued => "queued",
            Self::Admitted { .. } => "admitted",
            Self::Steered { .. } => "steered",
            Self::Withdrawn => "withdrawn",
            Self::NotDelivered { .. } => "not_delivered",
            Self::Quarantined { .. } => "quarantined",
        }
    }

    pub fn advance(&self, change: &InputChange) -> Result<Self, LifecycleError> {
        let (action, next) = match change {
            InputChange::Queue => ("queue", Self::Queued),
            InputChange::Admit { turn } => ("admit", Self::Admitted { turn: turn.clone() }),
            InputChange::Steer { turn } => ("steer", Self::Steered { turn: turn.clone() }),
            InputChange::Withdraw => ("withdraw", Self::Withdrawn),
            InputChange::NotDeliver { reason } => {
                ("not_deliver", Self::NotDelivered { reason: *reason })
            }
            InputChange::Quarantine { fault } => {
                ("quarantine", Self::Quarantined { fault: *fault })
            }
            InputChange::Requeue => ("requeue", Self::Queued),
        };
        confirm_destination(EntityKind::Input, self.phase(), action, next, Self::phase)
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Effect {
    Proposed,
    Approved,
    Denied,
    /// The owner answered Later: nothing changed, and it is no denial.
    Deferred,
    /// A newer proposal for the same target replaced it before any decision.
    Superseded,
    Claimed {
        lease_until: Timestamp,
    },
    Dispatching {
        operation: OperationId,
    },
    Succeeded {
        operation: OperationId,
    },
    Refused {
        operation: OperationId,
        fault: UpstreamRefusal,
    },
    InDoubt {
        operation: OperationId,
    },
}

#[derive(Clone, Copy, Eq, PartialEq)]
pub enum EffectPhase {
    Proposed,
    Approved,
    Denied,
    Deferred,
    Superseded,
    Claimed,
    Dispatching,
    Succeeded,
    Refused,
    InDoubt,
}

impl EffectPhase {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Proposed => "proposed",
            Self::Approved => "approved",
            Self::Denied => "denied",
            Self::Deferred => "deferred",
            Self::Superseded => "superseded",
            Self::Claimed => "claimed",
            Self::Dispatching => "dispatching",
            Self::Succeeded => "succeeded",
            Self::Refused => "refused",
            Self::InDoubt => "in_doubt",
        }
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum EffectChange {
    Approve,
    Deny,
    Defer,
    Supersede,
    Claim {
        at: Timestamp,
        lease_until: Timestamp,
    },
    Reclaim {
        at: Timestamp,
        lease_until: Timestamp,
    },
    Dispatch {
        at: Timestamp,
        lease_until: Timestamp,
        operation: OperationId,
    },
    Succeed {
        operation: OperationId,
    },
    Refuse {
        operation: OperationId,
        fault: UpstreamRefusal,
    },
    MarkInDoubt {
        operation: OperationId,
    },
    LookupSucceeded {
        operation: OperationId,
    },
    LookupRefused {
        operation: OperationId,
        fault: UpstreamRefusal,
    },
    LookupDefinitelyAbsent {
        operation: OperationId,
    },
}

impl Effect {
    pub const fn phase(&self) -> &'static str {
        self.phase_kind().as_str()
    }

    pub const fn phase_kind(&self) -> EffectPhase {
        match self {
            Self::Proposed => EffectPhase::Proposed,
            Self::Approved => EffectPhase::Approved,
            Self::Denied => EffectPhase::Denied,
            Self::Deferred => EffectPhase::Deferred,
            Self::Superseded => EffectPhase::Superseded,
            Self::Claimed { .. } => EffectPhase::Claimed,
            Self::Dispatching { .. } => EffectPhase::Dispatching,
            Self::Succeeded { .. } => EffectPhase::Succeeded,
            Self::Refused { .. } => EffectPhase::Refused,
            Self::InDoubt { .. } => EffectPhase::InDoubt,
        }
    }

    pub fn advance(&self, change: &EffectChange) -> Result<Self, LifecycleError> {
        let action = change.name();
        transition_for_change(self, action)?;
        let next = match change {
            EffectChange::Approve => Self::Approved,
            EffectChange::Deny => Self::Denied,
            EffectChange::Defer => Self::Deferred,
            EffectChange::Supersede => Self::Superseded,
            EffectChange::Claim { at, lease_until } => new_lease(*at, *lease_until)?,
            EffectChange::Reclaim { at, lease_until } => {
                let current = self.claimed_lease(action)?;
                if *at < current {
                    return Err(LifecycleError::BeforeDeadline {
                        at: *at,
                        minimum: current,
                    });
                }
                new_lease(*at, *lease_until)?
            }
            EffectChange::Dispatch {
                at,
                lease_until,
                operation,
            } => {
                let current = self.claimed_lease(action)?;
                if *lease_until != current {
                    return Err(LifecycleError::StaleLease {
                        expected: current,
                        actual: *lease_until,
                    });
                }
                if *at >= current {
                    return Err(LifecycleError::DeadlineElapsed {
                        at: *at,
                        deadline: current,
                    });
                }
                Self::Dispatching {
                    operation: operation.clone(),
                }
            }
            EffectChange::Succeed { operation } | EffectChange::LookupSucceeded { operation } => {
                self.check_operation(action, operation)?;
                Self::Succeeded {
                    operation: operation.clone(),
                }
            }
            EffectChange::Refuse { operation, fault }
            | EffectChange::LookupRefused { operation, fault } => {
                self.check_operation(action, operation)?;
                Self::Refused {
                    operation: operation.clone(),
                    fault: *fault,
                }
            }
            EffectChange::MarkInDoubt { operation } => {
                self.check_operation(action, operation)?;
                Self::InDoubt {
                    operation: operation.clone(),
                }
            }
            EffectChange::LookupDefinitelyAbsent { operation } => {
                self.check_operation(action, operation)?;
                Self::Approved
            }
        };
        confirm_destination(EntityKind::Effect, self.phase(), action, next, Self::phase)
    }

    fn claimed_lease(&self, action: &'static str) -> Result<Timestamp, LifecycleError> {
        match self {
            Self::Claimed { lease_until } => Ok(*lease_until),
            _ => Err(TransitionRefused {
                entity: EntityKind::Effect,
                from: self.phase(),
                action,
            }
            .into()),
        }
    }

    fn check_operation(
        &self,
        action: &'static str,
        actual: &OperationId,
    ) -> Result<(), LifecycleError> {
        let expected = match self {
            Self::Dispatching { operation } | Self::InDoubt { operation } => operation,
            _ => {
                return Err(TransitionRefused {
                    entity: EntityKind::Effect,
                    from: self.phase(),
                    action,
                }
                .into());
            }
        };
        if expected != actual {
            return Err(LifecycleError::StaleOperation {
                expected: expected.clone(),
                actual: actual.clone(),
            });
        }
        Ok(())
    }
}

fn transition_for_change(
    effect: &Effect,
    action: &'static str,
) -> Result<&'static str, LifecycleError> {
    Ok(super::transition(
        EntityKind::Effect,
        effect.phase(),
        action,
    )?)
}

fn new_lease(at: Timestamp, lease_until: Timestamp) -> Result<Effect, LifecycleError> {
    if lease_until <= at {
        return Err(LifecycleError::InvalidLease { at, lease_until });
    }
    Ok(Effect::Claimed { lease_until })
}

impl EffectChange {
    pub const fn name(&self) -> &'static str {
        match self {
            Self::Approve => "approve",
            Self::Deny => "deny",
            Self::Defer => "defer",
            Self::Supersede => "supersede",
            Self::Claim { .. } => "claim",
            Self::Reclaim { .. } => "reclaim",
            Self::Dispatch { .. } => "dispatch",
            Self::Succeed { .. } => "succeed",
            Self::Refuse { .. } => "refuse",
            Self::MarkInDoubt { .. } => "mark_in_doubt",
            Self::LookupSucceeded { .. } => "lookup_succeeded",
            Self::LookupRefused { .. } => "lookup_refused",
            Self::LookupDefinitelyAbsent { .. } => "lookup_definitely_absent",
        }
    }
}
