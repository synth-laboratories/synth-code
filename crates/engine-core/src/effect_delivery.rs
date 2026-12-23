//! Decisions for one delivery attempt, independent of durable storage and external I/O.

use crate::lifecycle::{Effect, EffectChange, EntityId, OperationId, Timestamp, UpstreamRefusal};
use crate::ports::Seq;
use sha2::{Digest, Sha256};

/// Hash a length-delimited tuple. The sequence belongs to the originating fact and
/// the canonical effect encoding includes its immutable intent. Neither changes on retry.
pub fn operation_id(run: &EntityId, seq: Seq, index: u32, canonical_effect: &[u8]) -> OperationId {
    let mut hash = Sha256::new();
    hash.update(b"synth-code/effect-operation/v1\0");
    hash.update((run.0.len() as u64).to_be_bytes());
    hash.update(run.0.as_bytes());
    hash.update(seq.to_be_bytes());
    hash.update(index.to_be_bytes());
    hash.update((canonical_effect.len() as u64).to_be_bytes());
    hash.update(canonical_effect);
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let encoded = hash
        .finalize()
        .into_iter()
        .flat_map(|byte| {
            [
                char::from(HEX[usize::from(byte >> 4)]),
                char::from(HEX[usize::from(byte & 0x0f)]),
            ]
        })
        .collect();
    OperationId(encoded)
}

/// The committed dispatch record is the attempt fence. A retry retains the operation
/// identity and receives a new record, so a stale receipt cannot settle the new attempt.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Attempt {
    pub operation: OperationId,
    pub dispatch_seq: Seq,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum DispatchOutcome {
    Succeeded,
    Refused(UpstreamRefusal),
    InDoubt,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum LookupOutcome {
    Succeeded,
    Refused(UpstreamRefusal),
    Pending,
    DefinitelyAbsent,
}

/// A definitive negative is an adapter assertion that this exact attempt has
/// never applied and is permanently barred from applying. Missing state, timeout,
/// elapsed lease, and a closed client connection are all insufficient.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct LookupReceipt {
    pub attempt: Attempt,
    pub outcome: LookupOutcome,
}

#[derive(Clone, Debug, Eq, PartialEq, thiserror::Error)]
pub enum ReceiptError {
    #[error("expected receipt for {expected:?}; received {actual:?}")]
    Stale { expected: Attempt, actual: Attempt },
    #[error("cannot settle dispatch {attempt:?} while effect is {phase}")]
    InvalidPhase {
        attempt: Attempt,
        phase: &'static str,
    },
    #[error("dispatch {attempt:?} does not match current operation {operation:?}")]
    OperationMismatch {
        attempt: Attempt,
        operation: OperationId,
    },
}

pub fn claim_change(state: &Effect, at: Timestamp, lease_until: Timestamp) -> EffectChange {
    match state {
        Effect::Claimed { .. } => EffectChange::Reclaim { at, lease_until },
        _ => EffectChange::Claim { at, lease_until },
    }
}

pub fn dispatch_result(
    state: &Effect,
    current: &Attempt,
    observed: &Attempt,
    outcome: DispatchOutcome,
) -> Result<EffectChange, ReceiptError> {
    check_attempt(current, observed)?;
    let Effect::Dispatching { operation } = state else {
        return Err(invalid_phase(state, current));
    };
    check_operation(current, operation)?;
    let operation = operation.clone();
    Ok(match outcome {
        DispatchOutcome::Succeeded => EffectChange::Succeed { operation },
        DispatchOutcome::Refused(fault) => EffectChange::Refuse { operation, fault },
        DispatchOutcome::InDoubt => EffectChange::MarkInDoubt { operation },
    })
}

pub fn lookup_result(
    state: &Effect,
    current: &Attempt,
    receipt: &LookupReceipt,
) -> Result<Option<EffectChange>, ReceiptError> {
    check_attempt(current, &receipt.attempt)?;
    let (Effect::Dispatching { operation } | Effect::InDoubt { operation }) = state else {
        return Err(invalid_phase(state, current));
    };
    check_operation(current, operation)?;
    let operation = operation.clone();
    Ok(match receipt.outcome {
        LookupOutcome::Succeeded => Some(EffectChange::LookupSucceeded { operation }),
        LookupOutcome::Refused(fault) => Some(EffectChange::LookupRefused { operation, fault }),
        LookupOutcome::DefinitelyAbsent => Some(EffectChange::LookupDefinitelyAbsent { operation }),
        LookupOutcome::Pending if matches!(state, Effect::Dispatching { .. }) => {
            Some(EffectChange::MarkInDoubt { operation })
        }
        LookupOutcome::Pending => None,
    })
}

fn check_attempt(current: &Attempt, observed: &Attempt) -> Result<(), ReceiptError> {
    if current != observed {
        return Err(ReceiptError::Stale {
            expected: current.clone(),
            actual: observed.clone(),
        });
    }
    Ok(())
}

fn check_operation(attempt: &Attempt, operation: &OperationId) -> Result<(), ReceiptError> {
    if &attempt.operation != operation {
        return Err(ReceiptError::OperationMismatch {
            attempt: attempt.clone(),
            operation: operation.clone(),
        });
    }
    Ok(())
}

fn invalid_phase(state: &Effect, attempt: &Attempt) -> ReceiptError {
    ReceiptError::InvalidPhase {
        attempt: attempt.clone(),
        phase: state.phase(),
    }
}

#[cfg(test)]
mod tests;
