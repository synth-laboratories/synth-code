use super::*;

fn dispatch_from(
    effect: &Effect,
    operation: &OperationId,
    at: u64,
    lease_until: u64,
) -> Result<Effect, crate::lifecycle::LifecycleError> {
    let at = Timestamp(at);
    let lease_until = Timestamp(lease_until);
    effect
        .advance(&claim_change(effect, at, lease_until))?
        .advance(&EffectChange::Dispatch {
            at,
            lease_until,
            operation: operation.clone(),
        })
}

#[test]
fn operation_id_binds_every_origin_and_intent_field() {
    let run = EntityId("run".to_owned());
    let effect = b"effect";
    let id = operation_id(&run, 12, 2, effect);
    assert_eq!(
        id.0,
        "3bf6f941be461572e4d34fd01330911d252d017266cba8268f4ea450e87a365c"
    );
    assert_eq!(id, operation_id(&run, 12, 2, effect));
    assert_ne!(
        id,
        operation_id(&EntityId("run2".to_owned()), 12, 2, effect)
    );
    assert_ne!(id, operation_id(&run, 13, 2, effect));
    assert_ne!(id, operation_id(&run, 12, 3, effect));
    assert_ne!(id, operation_id(&run, 12, 2, b"effect2"));
}

#[test]
fn lost_success_recovers_by_lookup_and_refuses_dispatch() -> Result<(), Box<dyn std::error::Error>>
{
    let operation = operation_id(&EntityId("run".to_owned()), 3, 0, b"write");
    let first = Attempt {
        operation: operation.clone(),
        dispatch_seq: 6,
    };
    let approved = Effect::Proposed.advance(&EffectChange::Approve)?;
    let dispatching = dispatch_from(&approved, &operation, 10, 20)?;
    for phase in [
        dispatching.clone(),
        dispatching.advance(&dispatch_result(
            &dispatching,
            &first,
            &first,
            DispatchOutcome::InDoubt,
        )?)?,
    ] {
        assert!(dispatch_from(&phase, &operation, 20, 30).is_err());
        let observed = LookupReceipt {
            attempt: first.clone(),
            outcome: LookupOutcome::Succeeded,
        };
        let change = lookup_result(&phase, &first, &observed)?;
        let succeeded = phase.advance(&change.ok_or("missing success change")?)?;
        assert_eq!(
            succeeded,
            Effect::Succeeded {
                operation: operation.clone()
            }
        );
        assert!(dispatch_from(&succeeded, &operation, 30, 40).is_err());
    }
    Ok(())
}

#[test]
fn only_fenced_definite_absence_permits_retry() -> Result<(), Box<dyn std::error::Error>> {
    let operation = operation_id(&EntityId("run".to_owned()), 4, 0, b"open");
    let first = Attempt {
        operation: operation.clone(),
        dispatch_seq: 7,
    };
    let dispatching = dispatch_from(&Effect::Approved, &operation, 10, 20)?;
    let pending = LookupReceipt {
        attempt: first.clone(),
        outcome: LookupOutcome::Pending,
    };
    let change = lookup_result(&dispatching, &first, &pending)?;
    let in_doubt = dispatching.advance(&change.ok_or("missing in-doubt change")?)?;
    assert!(lookup_result(&in_doubt, &first, &pending)?.is_none());
    assert!(dispatch_from(&in_doubt, &operation, 20, 30).is_err());

    let closed = LookupReceipt {
        attempt: first.clone(),
        outcome: LookupOutcome::DefinitelyAbsent,
    };
    let change = lookup_result(&in_doubt, &first, &closed)?;
    let approved = in_doubt.advance(&change.ok_or("missing absence change")?)?;
    let retry = dispatch_from(&approved, &operation, 20, 30)?;
    let second = Attempt {
        operation,
        dispatch_seq: 11,
    };
    assert!(matches!(
        lookup_result(&retry, &second, &closed),
        Err(ReceiptError::Stale { .. })
    ));
    assert!(matches!(
        dispatch_result(&retry, &second, &first, DispatchOutcome::Succeeded),
        Err(ReceiptError::Stale { .. })
    ));
    Ok(())
}

#[test]
fn cancellation_releases_a_claim_only_before_dispatch() -> Result<(), Box<dyn std::error::Error>> {
    let operation = operation_id(&EntityId("run".to_owned()), 5, 0, b"write");
    let approved = Effect::Proposed.advance(&EffectChange::Approve)?;
    let claim = approved.advance(&claim_change(&approved, Timestamp(10), Timestamp(20)))?;
    assert_eq!(approved.advance(&EffectChange::Deny)?, Effect::Denied);
    let denied = claim.advance(&EffectChange::Deny)?;
    let dispatch = EffectChange::Dispatch {
        at: Timestamp(11),
        lease_until: Timestamp(20),
        operation,
    };
    assert!(denied.advance(&dispatch).is_err());
    assert!(
        claim
            .advance(&dispatch)?
            .advance(&EffectChange::Deny)
            .is_err()
    );
    Ok(())
}

#[test]
fn only_an_undecided_effect_is_deferred_and_nothing_follows() -> Result<(), Box<dyn std::error::Error>> {
    let deferred = Effect::Proposed.advance(&EffectChange::Defer)?;
    assert_eq!((&deferred, deferred.phase()), (&Effect::Deferred, "deferred"));
    let claim = EffectChange::Claim { at: Timestamp(10), lease_until: Timestamp(20) };
    for change in [EffectChange::Approve, EffectChange::Deny, EffectChange::Defer, EffectChange::Supersede, claim] {
        assert!(deferred.advance(&change).is_err(), "{change:?} left the terminal phase");
    }
    assert!(Effect::Approved.advance(&EffectChange::Defer).is_err(), "an approval was put off");
    Ok(())
}

#[test]
fn only_an_undecided_effect_is_superseded_and_nothing_follows() -> Result<(), Box<dyn std::error::Error>> {
    let superseded = Effect::Proposed.advance(&EffectChange::Supersede)?;
    assert_eq!((&superseded, superseded.phase()), (&Effect::Superseded, "superseded"));
    let claim = EffectChange::Claim { at: Timestamp(10), lease_until: Timestamp(20) };
    for change in [EffectChange::Approve, EffectChange::Deny, EffectChange::Supersede, claim] {
        assert!(superseded.advance(&change).is_err(), "{change:?} left the terminal phase");
    }
    assert!(Effect::Approved.advance(&EffectChange::Supersede).is_err(), "an approval was replaced");
    Ok(())
}
