use super::*;

fn request(id: &str, expected_turn_id: Option<EntityId>) -> Submission {
    Submission {
        id: EntityId(id.into()),
        target: EntityId("core".into()),
        parts: vec![Part::Text {
            text: "question".into(),
        }],
        expected_turn_id,
        cause_seq: None,
    }
}

#[test]
fn submission_retry_keeps_original_route_and_status() -> Result<(), QueueError> {
    let turn = EntityId("old".into());
    let new_turn = EntityId("new".into());
    let request = request("input", Some(turn.clone()));
    let queued = Entry::submit(request.clone(), None, 0, Some(&turn))?;
    let claimed = queued.evidence(Delivery::ClaimSteer { turn: &turn })?;
    let delivered = claimed.evidence(Delivery::SteerAcknowledged {
        turn: &turn,
        accepted: true,
    })?;
    let retry = Entry::submit(
        request.clone(),
        Some(&delivered),
        PENDING_PER_RUN_MAX,
        Some(&new_turn),
    )?;
    assert_eq!(retry, delivered);

    let mut conflicting = request;
    conflicting.parts = vec![Part::Text {
        text: "different".into(),
    }];
    assert!(matches!(
        Entry::submit(conflicting, Some(&delivered), 0, Some(&turn)),
        Err(QueueError::IdentityConflict { .. })
    ));
    Ok(())
}

#[test]
fn finish_racing_steer_requeues_only_proven_undelivered_input() -> Result<(), QueueError> {
    let old = EntityId("old".into());
    let next = EntityId("next".into());
    let queued = Entry::submit(request("input", Some(old.clone())), None, 0, Some(&old))?;
    let claimed = queued.evidence(Delivery::ClaimSteer { turn: &old })?;
    let refused = claimed.evidence(Delivery::SteerAcknowledged {
        turn: &old,
        accepted: false,
    })?;
    assert_eq!(
        refused.evidence(Delivery::SteerAcknowledged {
            turn: &old,
            accepted: false,
        })?,
        refused,
    );
    for input in [queued, refused] {
        let requeued = input.evidence(Delivery::TurnFinished { turn: &old })?;
        assert!(requeued.ready());
        assert!(
            requeued
                .evidence(Delivery::SteerAcknowledged {
                    turn: &old,
                    accepted: true
                })
                .is_err()
        );
        let admitted = requeued.evidence(Delivery::Admit { turn: &next })?;
        assert_eq!(admitted.outcome(), &Input::Admitted { turn: next.clone() });
    }
    let unresolved = claimed.evidence(Delivery::TurnFinished { turn: &old })?;
    assert_eq!(
        unresolved.outcome(),
        &Input::Quarantined {
            fault: UpstreamRefusal::DeliveryUnknown
        }
    );
    assert!(!unresolved.ready());
    assert!(
        unresolved
            .evidence(Delivery::Admit { turn: &next })
            .is_err()
    );
    Ok(())
}

#[test]
fn stale_turn_identity_has_no_steer_route_and_queue_is_bounded() -> Result<(), QueueError> {
    let expected = EntityId("old".into());
    let actual = EntityId("new".into());
    let request = request("input", Some(expected));
    let queued = Entry::submit(
        request.clone(),
        None,
        PENDING_PER_RUN_MAX - 1,
        Some(&actual),
    )?;
    assert!(queued.ready());
    assert!(matches!(
        Entry::submit(request, None, PENDING_PER_RUN_MAX, Some(&actual)),
        Err(QueueError::QueueLimit { .. })
    ));
    let withdrawn = queued.evidence(Delivery::Withdraw)?;
    assert_eq!(withdrawn.outcome(), &Input::Withdrawn);
    assert_eq!(withdrawn.evidence(Delivery::Withdraw)?, withdrawn);
    assert!(
        withdrawn
            .evidence(Delivery::Admit { turn: &actual })
            .is_err()
    );
    Ok(())
}

#[test]
fn bounded_race_simulation_settles_each_accepted_input_once() -> Result<(), QueueError> {
    let turn = EntityId("active".into());
    let following = EntityId("following".into());
    let orderings = [
        [0, 1, 2],
        [0, 2, 1],
        [1, 0, 2],
        [1, 2, 0],
        [2, 0, 1],
        [2, 1, 0],
    ];
    let mut recovered_steer = false;
    let mut accepted_steer = false;
    for order in orderings {
        for accepted in [true, false] {
            for withdraw in [true, false] {
                let mut state =
                    Entry::submit(request("input", Some(turn.clone())), None, 0, Some(&turn))?;
                for action in order {
                    let event = match action {
                        0 => Delivery::ClaimSteer { turn: &turn },
                        1 => Delivery::SteerAcknowledged {
                            turn: &turn,
                            accepted,
                        },
                        _ if withdraw => Delivery::Withdraw,
                        _ => Delivery::TurnFinished { turn: &turn },
                    };
                    if let Ok(next) = state.evidence(event) {
                        state = next;
                    }
                }
                state = state.evidence(Delivery::TurnFinished { turn: &turn })?;
                if state.ready() {
                    recovered_steer = true;
                    state = state.evidence(Delivery::Admit { turn: &following })?;
                }
                accepted_steer |= matches!(state.outcome(), Input::Steered { .. });
                assert!(!matches!(state.outcome(), Input::Received | Input::Queued));
                assert_eq!(state.evidence(Delivery::RunFinished)?, state);
                assert!(
                    state
                        .evidence(Delivery::Admit { turn: &following })
                        .is_err()
                );
            }
        }
    }
    assert!(recovered_steer);
    assert!(accepted_steer);
    Ok(())
}

#[test]
fn text_blob_and_oversized_steering_use_next_turn() -> Result<(), QueueError> {
    let active = EntityId("active".into());
    let mut long = request("long", Some(active.clone()));
    long.parts = vec![Part::Text {
        text: "a".repeat(STEER_INLINE_BYTES_MAX + 1),
    }];
    assert!(Entry::submit(long, None, 0, Some(&active))?.ready());
    let mut blob = request("blob", Some(active.clone()));
    blob.parts = vec![Part::Blob {
        sha256: "a".repeat(64),
        bytes: BLOB_BYTES_MAX,
    }];
    assert!(Entry::submit(blob, None, 0, Some(&active))?.ready());
    Ok(())
}

#[test]
fn cancelled_turn_withdraws_pending_steer_instead_of_requeueing() -> Result<(), QueueError> {
    let turn = EntityId("stopped".into());
    let next = EntityId("next".into());
    let pending = Entry::submit(request("input", Some(turn.clone())), None, 0, Some(&turn))?;
    let withdrawn = pending.evidence(Delivery::TurnCancelled { turn: &turn })?;
    assert_eq!(withdrawn.outcome(), &Input::Withdrawn);
    assert!(!withdrawn.ready());
    assert!(withdrawn.evidence(Delivery::Admit { turn: &next }).is_err());

    let claimed = pending.evidence(Delivery::ClaimSteer { turn: &turn })?;
    let unresolved = claimed.evidence(Delivery::TurnCancelled { turn: &turn })?;
    assert_eq!(
        unresolved.outcome(),
        &Input::Quarantined {
            fault: UpstreamRefusal::DeliveryUnknown
        }
    );

    let other = EntityId("other".into());
    let unbound = pending.evidence(Delivery::TurnCancelled { turn: &other })?;
    assert_eq!(unbound, pending);
    Ok(())
}

#[test]
fn only_the_paused_turn_puts_its_input_back() -> Result<(), QueueError> {
    let turn = EntityId("paused".into());
    let other = EntityId("other".into());
    let queued = Entry::submit(request("input", None), None, 0, None)?;
    assert!(queued.evidence(Delivery::ProviderPaused { turn: &turn }).is_err());
    let admitted = queued.evidence(Delivery::Admit { turn: &turn })?;
    assert!(admitted.evidence(Delivery::ProviderPaused { turn: &other }).is_err());

    let waiting = admitted.evidence(Delivery::ProviderPaused { turn: &turn })?;
    assert!(waiting.ready());
    assert_eq!(waiting.submission(), queued.submission());
    let again = waiting.evidence(Delivery::Admit { turn: &other })?;
    assert_eq!(again.outcome(), &Input::Admitted { turn: other });
    // The turn that met the pause has no hold on the input any more.
    assert!(again.evidence(Delivery::ProviderPaused { turn: &turn }).is_err());
    assert_eq!(waiting.evidence(Delivery::Withdraw)?.outcome(), &Input::Withdrawn);
    Ok(())
}
