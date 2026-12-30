//! Deterministic input admission and delivery policy.
//!
//! The writer commits each decision with its input facts and dependent turn reservation.
//! Queue scans and wakeups are shell-owned. A reservation is never reconstructed from a
//! wakeup alone. See `docs/engine-v2/02-spec.md`, sections 4 through 6.

use crate::lifecycle::{
    EntityId, Input, InputChange, LifecycleError, NonDelivery, UpstreamRefusal,
};
use serde::{Deserialize, Serialize};

pub const PARTS_MAX: usize = 64;
pub const INLINE_BYTES_MAX: usize = 8_192;
pub const STEER_INLINE_BYTES_MAX: usize = crate::limits::INPUT_BYTES_MAX;
pub const BLOB_BYTES_MAX: u64 = 262_144;
pub const PENDING_PER_RUN_MAX: usize = 128;
const ID_BYTES_MAX: usize = 96;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Part {
    Text { text: String },
    Blob { sha256: String, bytes: u64 },
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Submission {
    pub id: EntityId,
    pub target: EntityId,
    pub parts: Vec<Part>,
    pub expected_turn_id: Option<EntityId>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cause_seq: Option<i64>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "phase", rename_all = "snake_case", deny_unknown_fields)]
pub enum Steering {
    Pending { turn: EntityId },
    Claimed { turn: EntityId },
}

#[derive(Clone, Copy, Eq, PartialEq)]
pub enum SteeringPhase {
    Pending,
    Claimed,
}

impl SteeringPhase {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Claimed => "claimed",
        }
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    submission: Submission,
    outcome: Input,
    steering: Option<Steering>,
    rejected_steer_turn: Option<EntityId>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Delivery<'a> {
    /// The owner gives a waiting input to the running `turn`. It keeps its place in the queue until `turn` takes it.
    Give { turn: &'a EntityId },
    Admit { turn: &'a EntityId },
    ClaimSteer { turn: &'a EntityId },
    SteerAcknowledged { turn: &'a EntityId, accepted: bool },
    TurnFinished { turn: &'a EntityId },
    /// The owner stopped the bound turn: an unclaimed steer is withdrawn,
    /// never re-queued into a fresh turn after "Turn stopped".
    TurnCancelled { turn: &'a EntityId },
    /// The provider paused before `turn` could answer this input: it waits for a new turn.
    ProviderPaused { turn: &'a EntityId },
    Withdraw,
    RunFinished,
    TargetUnavailable,
    Superseded,
}

#[derive(Debug, thiserror::Error)]
pub enum QueueError {
    #[error("input_identity_conflict: input {id:?} was submitted with different fields")]
    IdentityConflict { id: EntityId },
    #[error("invalid_input_id: {field} must contain 1 to {max_bytes} identifier bytes")]
    InvalidId {
        field: &'static str,
        max_bytes: usize,
    },
    #[error("input_parts_limit: {actual} parts, expected 1 to {maximum}")]
    PartsLimit { actual: usize, maximum: usize },
    #[error("input_inline_limit: {actual} bytes, maximum {maximum}")]
    InlineLimit { actual: usize, maximum: usize },
    #[error("input_empty_part: text part {index} is blank")]
    EmptyPart { index: usize },
    #[error("input_blob_digest: part {index} requires a lowercase SHA-256 digest")]
    BlobDigest { index: usize },
    #[error("input_blob_limit: {actual} bytes, expected 1 to {maximum}")]
    BlobLimit { actual: u64, maximum: u64 },
    #[error("input_queue_limit: {actual} pending inputs, maximum {maximum}")]
    QueueLimit { actual: usize, maximum: usize },
    #[error("input_delivery_conflict: input {id:?} cannot {action} from {status}")]
    DeliveryConflict {
        id: EntityId,
        action: &'static str,
        status: &'static str,
    },
    #[error("input_transition: {0}")]
    Lifecycle(#[from] LifecycleError),
}

impl Submission {
    pub fn validate(&self) -> Result<(), QueueError> {
        validate_id(&self.id, "id")?;
        validate_id(&self.target, "target")?;
        if let Some(turn) = &self.expected_turn_id {
            validate_id(turn, "expected_turn_id")?;
        }
        if !(1..=PARTS_MAX).contains(&self.parts.len()) {
            return Err(QueueError::PartsLimit {
                actual: self.parts.len(),
                maximum: PARTS_MAX,
            });
        }
        let mut inline_bytes = 0usize;
        let mut blob_bytes = 0u64;
        for (index, part) in self.parts.iter().enumerate() {
            match part {
                Part::Text { text } => {
                    if text.trim().is_empty() {
                        return Err(QueueError::EmptyPart { index });
                    }
                    inline_bytes = inline_bytes.saturating_add(text.len());
                }
                Part::Blob { sha256, bytes } => {
                    if sha256.len() != 64
                        || !sha256
                            .bytes()
                            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                    {
                        return Err(QueueError::BlobDigest { index });
                    }
                    if *bytes == 0 {
                        return Err(QueueError::BlobLimit {
                            actual: 0,
                            maximum: BLOB_BYTES_MAX,
                        });
                    }
                    blob_bytes = blob_bytes.saturating_add(*bytes);
                }
            }
        }
        if inline_bytes > INLINE_BYTES_MAX {
            return Err(QueueError::InlineLimit {
                actual: inline_bytes,
                maximum: INLINE_BYTES_MAX,
            });
        }
        if blob_bytes > BLOB_BYTES_MAX {
            return Err(QueueError::BlobLimit {
                actual: blob_bytes,
                maximum: BLOB_BYTES_MAX,
            });
        }
        Ok(())
    }

    fn fits_steer(&self) -> bool {
        let bytes = self.parts.iter().try_fold(0, |total, part| match part {
            Part::Text { text } => Some(total + text.len()),
            Part::Blob { .. } => None,
        });
        bytes.is_some_and(|total| total + self.parts.len() - 1 <= STEER_INLINE_BYTES_MAX)
    }
}

impl Entry {
    /// Returns a new queued entry or the current entry for a byte-equivalent retry.
    /// Matching a live steerable turn binds the first delivery attempt to that turn only.
    pub fn submit(
        request: Submission,
        existing: Option<&Self>,
        pending_count: usize,
        steerable_turn: Option<&EntityId>,
    ) -> Result<Self, QueueError> {
        if let Some(prior) = existing {
            return if prior.submission == request {
                Ok(prior.clone())
            } else {
                Err(QueueError::IdentityConflict { id: request.id })
            };
        }
        request.validate()?;
        if pending_count >= PENDING_PER_RUN_MAX {
            return Err(QueueError::QueueLimit {
                actual: pending_count,
                maximum: PENDING_PER_RUN_MAX,
            });
        }
        let steering = steerable_turn
            .filter(|turn| request.expected_turn_id.as_ref() == Some(*turn))
            .filter(|_| request.fits_steer())
            .map(|turn| Steering::Pending { turn: turn.clone() });
        Ok(Self {
            submission: request,
            outcome: Input::Received.advance(&InputChange::Queue)?,
            steering,
            rejected_steer_turn: None,
        })
    }

    /// Only a waiting input can go before the older ones.
    pub fn may_go_first(&self) -> Result<(), QueueError> {
        if !self.ready() {
            return Err(QueueError::DeliveryConflict {
                id: self.submission.id.clone(),
                action: "go_first",
                status: self.outcome.phase(),
            });
        }
        Ok(())
    }

    /// Whether this input waited before the owner gave it to the turn that it is bound to.
    pub fn waited(&self) -> bool {
        match &self.steering {
            Some(Steering::Pending { turn } | Steering::Claimed { turn }) => {
                self.submission.expected_turn_id.as_ref() != Some(turn)
            }
            None => false,
        }
    }

    pub fn submission(&self) -> &Submission {
        &self.submission
    }

    pub fn outcome(&self) -> &Input {
        &self.outcome
    }

    pub fn steering(&self) -> Option<&Steering> {
        self.steering.as_ref()
    }

    pub fn ready(&self) -> bool {
        delivery_ready(&self.outcome, self.steering.as_ref())
    }

    pub fn evidence(&self, event: Delivery<'_>) -> Result<Self, QueueError> {
        let next = DeliveryState {
            outcome: self.outcome.clone(),
            steering: self.steering.clone(),
            rejected_steer_turn: self.rejected_steer_turn.clone(),
        }
        .evidence(&self.submission.id, event)?;
        Ok(Self {
            submission: self.submission.clone(),
            outcome: next.outcome,
            steering: next.steering,
            rejected_steer_turn: next.rejected_steer_turn,
        })
    }
}

fn delivery_ready(outcome: &Input, steering: Option<&Steering>) -> bool {
    *outcome == Input::Queued && steering.is_none()
}

/// Delivery decisions depend on routing and acknowledgement, independently of
/// the submitted payload. Apply the new state before copying the payload on success.
struct DeliveryState {
    outcome: Input,
    steering: Option<Steering>,
    rejected_steer_turn: Option<EntityId>,
}

impl DeliveryState {
    fn ready(&self) -> bool {
        delivery_ready(&self.outcome, self.steering.as_ref())
    }

    fn evidence(mut self, id: &EntityId, event: Delivery<'_>) -> Result<Self, QueueError> {
        let change = match event {
            Delivery::Admit { turn } if self.ready() => InputChange::Admit { turn: turn.clone() },
            Delivery::Give { turn } if self.ready() => {
                self.steering = Some(Steering::Pending { turn: turn.clone() });
                return Ok(self);
            }
            Delivery::ClaimSteer { turn } if matches!(&self.steering, Some(Steering::Pending { turn: bound }) if bound == turn) =>
            {
                self.steering = Some(Steering::Claimed { turn: turn.clone() });
                return Ok(self);
            }
            Delivery::SteerAcknowledged { turn, accepted } if matches!(&self.steering, Some(Steering::Claimed { turn: bound }) if bound == turn) =>
            {
                if !accepted {
                    self.steering = None;
                    self.rejected_steer_turn = Some(turn.clone());
                    return Ok(self);
                }
                InputChange::Steer { turn: turn.clone() }
            }
            Delivery::SteerAcknowledged {
                turn,
                accepted: false,
            } if self.rejected_steer_turn.as_ref() == Some(turn) => return Ok(self),
            Delivery::SteerAcknowledged {
                turn,
                accepted: true,
            } if matches!(&self.outcome, Input::Steered { turn: admitted } if admitted == turn) => {
                return Ok(self);
            }
            Delivery::TurnFinished { turn } => match &self.steering {
                Some(Steering::Pending { turn: bound }) if bound == turn => {
                    self.steering = None;
                    return Ok(self);
                }
                Some(Steering::Claimed { turn: bound }) if bound == turn => {
                    InputChange::Quarantine {
                        fault: UpstreamRefusal::DeliveryUnknown,
                    }
                }
                _ => return Ok(self),
            },
            Delivery::TurnCancelled { turn } => match &self.steering {
                Some(Steering::Pending { turn: bound }) if bound == turn => InputChange::Withdraw,
                Some(Steering::Claimed { turn: bound }) if bound == turn => {
                    InputChange::Quarantine {
                        fault: UpstreamRefusal::DeliveryUnknown,
                    }
                }
                _ => return Ok(self),
            },
            Delivery::ProviderPaused { turn }
                if matches!(&self.outcome, Input::Admitted { turn: bound } if bound == turn) =>
            {
                InputChange::Requeue
            }
            Delivery::Withdraw if self.outcome == Input::Withdrawn => return Ok(self),
            Delivery::Withdraw if !matches!(self.steering, Some(Steering::Claimed { .. })) => {
                InputChange::Withdraw
            }
            Delivery::TargetUnavailable if self.ready() => InputChange::NotDeliver {
                reason: NonDelivery::TargetUnavailable,
            },
            Delivery::Superseded if self.ready() => InputChange::NotDeliver {
                reason: NonDelivery::Superseded,
            },
            Delivery::RunFinished if self.outcome != Input::Queued => return Ok(self),
            Delivery::RunFinished if matches!(self.steering, Some(Steering::Claimed { .. })) => {
                InputChange::Quarantine {
                    fault: UpstreamRefusal::DeliveryUnknown,
                }
            }
            Delivery::RunFinished => InputChange::NotDeliver {
                reason: NonDelivery::RunEnded,
            },
            _ => {
                return Err(QueueError::DeliveryConflict {
                    id: id.clone(),
                    action: event.action(),
                    status: self.outcome.phase(),
                });
            }
        };
        self.outcome = self.outcome.advance(&change)?;
        self.steering = None;
        Ok(self)
    }
}

impl Delivery<'_> {
    const fn action(&self) -> &'static str {
        match self {
            Self::Admit { .. } => "admit",
            Self::Give { .. } => "give",
            Self::ClaimSteer { .. } => "claim_steer",
            Self::SteerAcknowledged { .. } => "acknowledge_steer",
            Self::TurnFinished { .. } => "finish_turn",
            Self::TurnCancelled { .. } => "cancel_turn",
            Self::ProviderPaused { .. } => "wait_out_pause",
            Self::Withdraw => "withdraw",
            Self::RunFinished => "finish_run",
            Self::TargetUnavailable => "target_unavailable",
            Self::Superseded => "superseded",
        }
    }
}

fn validate_id(id: &EntityId, field: &'static str) -> Result<(), QueueError> {
    if id.0.is_empty()
        || id.0.len() > ID_BYTES_MAX
        || !id
            .0
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_-".contains(&byte))
    {
        return Err(QueueError::InvalidId {
            field,
            max_bytes: ID_BYTES_MAX,
        });
    }
    Ok(())
}

#[cfg(test)]
mod tests;

#[cfg(kani)]
mod proofs {
    use super::*;

    #[derive(Clone, Copy, Eq, PartialEq, kani::Arbitrary)]
    enum SteeringHistory {
        Pending,
        Claimed,
        Acknowledged,
        Rejected,
    }

    #[kani::proof]
    // The production decision reads only delivery state and one-byte fixture identities.
    // Input dispatch and destination checks compare keys no longer than the
    // 13 bytes in "not_delivered". Sixteen allows the byte comparisons to
    // terminate; Kani checks every unwind bound.
    #[kani::unwind(16)]
    fn turn_finish_preserves_acknowledged_delivery_and_recovers_pending_work() {
        let history: SteeringHistory = kani::any();
        let turn = EntityId("t".into());
        let id = EntityId("i".into());
        let mut input = DeliveryState {
            outcome: Input::Queued,
            steering: Some(Steering::Pending { turn: turn.clone() }),
            rejected_steer_turn: None,
        };
        if history != SteeringHistory::Pending {
            let Ok(claimed) = input.evidence(&id, Delivery::ClaimSteer { turn: &turn }) else {
                panic!("claiming the bound turn must succeed");
            };
            input = claimed;
        }
        if matches!(
            history,
            SteeringHistory::Acknowledged | SteeringHistory::Rejected
        ) {
            let Ok(acknowledged) = input.evidence(
                &id,
                Delivery::SteerAcknowledged {
                    turn: &turn,
                    accepted: history == SteeringHistory::Acknowledged,
                },
            ) else {
                panic!("acknowledging the claimed turn must succeed");
            };
            input = acknowledged;
        }

        let Ok(finished) = input.evidence(&id, Delivery::TurnFinished { turn: &turn }) else {
            panic!("finishing the bound turn must succeed");
        };
        let ready_after_turn = finished.ready();
        let Ok(after_run) = finished.evidence(&id, Delivery::RunFinished) else {
            panic!("finishing the run must succeed");
        };
        kani::cover!(history == SteeringHistory::Pending, "unclaimed steer");
        kani::cover!(history == SteeringHistory::Claimed, "in-flight steer");
        kani::cover!(history == SteeringHistory::Acknowledged, "accepted steer");
        kani::cover!(history == SteeringHistory::Rejected, "rejected steer");

        assert_eq!(
            ready_after_turn,
            matches!(
                history,
                SteeringHistory::Pending | SteeringHistory::Rejected
            )
        );
        assert_eq!(
            matches!(&after_run.outcome, Input::Steered { turn: delivered } if delivered == &turn),
            history == SteeringHistory::Acknowledged
        );
        assert_eq!(
            matches!(
                &after_run.outcome,
                Input::Quarantined {
                    fault: UpstreamRefusal::DeliveryUnknown
                }
            ),
            history == SteeringHistory::Claimed
        );
        assert!(after_run.steering.is_none());
        assert!(
            after_run.rejected_steer_turn.as_ref()
                == (history == SteeringHistory::Rejected).then_some(&turn)
        );
        assert!(matches!(
            after_run.evidence(&id, Delivery::Admit { turn: &turn }),
            Err(QueueError::DeliveryConflict {
                id: refused_id,
                action: "admit",
                ..
            }) if refused_id == id
        ));
    }
}
