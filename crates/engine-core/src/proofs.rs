//! Kani checks the production transition and append arithmetic over bounded inputs.

use crate::lifecycle::{EntityId, Input, InputChange, NonDelivery, UpstreamRefusal};
use crate::ports::{BATCH_LIMIT, SEQUENCE_LIMIT, StoreError, validate_append};

#[kani::proof]
// Direct Input dispatch and the result comparison use keys no longer than
// "not_delivered" (13 bytes), plus the terminating comparison check.
#[kani::unwind(16)]
fn input_transition_reaches_one_terminal_state() {
    let phase: u8 = kani::any();
    let action: u8 = kani::any();
    kani::assume(phase <= 6);
    kani::assume(action <= 6);
    let turn = EntityId(String::new());
    let current = match phase {
        0 => Input::Received,
        1 => Input::Queued,
        2 => Input::Admitted { turn: turn.clone() },
        3 => Input::Steered { turn: turn.clone() },
        4 => Input::Withdrawn,
        5 => Input::NotDelivered {
            reason: NonDelivery::RunEnded,
        },
        _ => Input::Quarantined {
            fault: UpstreamRefusal::Rejected,
        },
    };
    let change = match action {
        0 => InputChange::Queue,
        1 => InputChange::Admit { turn: turn.clone() },
        2 => InputChange::Steer { turn },
        3 => InputChange::Withdraw,
        4 => InputChange::NotDeliver {
            reason: NonDelivery::Deadline,
        },
        5 => InputChange::Quarantine {
            fault: UpstreamRefusal::InvalidRequest,
        },
        _ => InputChange::Requeue,
    };

    let result = current.advance(&change);
    let expected_phase = match (phase, action) {
        (0, 0) => Some("queued"),
        (1, 1) => Some("admitted"),
        (1, 2) => Some("steered"),
        (1, 3) => Some("withdrawn"),
        (1, 4) => Some("not_delivered"),
        (1, 5) => Some("quarantined"),
        (2, 6) => Some("queued"),
        _ => None,
    };
    assert_eq!(result.as_ref().ok().map(Input::phase), expected_phase);

    // An admitted input leaves its turn only when the provider paused before the answer.
    if phase >= 3 {
        assert!(result.is_err());
    }
}

#[kani::proof]
fn append_range_is_contiguous_and_bounded() {
    let head: u64 = kani::any();
    let count: usize = kani::any();
    let result = validate_append(head, count);

    if !(1..=BATCH_LIMIT).contains(&count) {
        assert!(
            matches!(result, Err(StoreError::BatchLimit { actual, maximum: BATCH_LIMIT }) if actual == count)
        );
        return;
    }
    if head > SEQUENCE_LIMIT - count as u64 {
        assert!(matches!(
            result,
            Err(StoreError::SequenceLimit {
                maximum: SEQUENCE_LIMIT,
                ..
            })
        ));
        return;
    }
    match result {
        Ok(receipt) => {
            assert_eq!(receipt.first, head + 1);
            assert_eq!(receipt.last - receipt.first + 1, count as u64);
            assert!(receipt.last <= SEQUENCE_LIMIT);
        }
        Err(_) => unreachable!("a positive bounded append fits in the sequence range"),
    }
}
