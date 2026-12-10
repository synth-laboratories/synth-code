use super::*;
use std::sync::Mutex as StdMutex;

/// Two concurrent calls on one credential are served one at a time, in arrival
/// order; the second starts only after the first's permit drops.
#[tokio::test]
async fn concurrent_calls_on_one_credential_are_served_in_order() -> anyhow::Result<()> {
    let gate = Arc::new(CredentialGate::new(Duration::from_secs(5)));
    let log = Arc::new(StdMutex::new(Vec::new()));
    let first = gate.admit("cred", Priority::Foreground).await?;
    let second = {
        let (gate, log) = (Arc::clone(&gate), Arc::clone(&log));
        tokio::spawn(async move {
            let _permit = gate.admit("cred", Priority::Foreground).await?;
            log.lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push("second");
            anyhow::Ok(())
        })
    };
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert!(
        log.lock()
            .unwrap_or_else(PoisonError::into_inner)
            .is_empty(),
        "second ran while first held the slot"
    );
    log.lock()
        .unwrap_or_else(PoisonError::into_inner)
        .push("first");
    drop(first);
    second.await??;
    assert_eq!(
        *log.lock().unwrap_or_else(PoisonError::into_inner),
        ["first", "second"]
    );
    Ok(())
}

/// Waiters are admitted FIFO, and another credential never waits on this one.
#[tokio::test]
async fn waiters_are_fifo_and_credentials_are_independent() -> anyhow::Result<()> {
    let gate = Arc::new(CredentialGate::new(Duration::from_secs(5)));
    let log = Arc::new(StdMutex::new(Vec::new()));
    let held = gate.admit("cred", Priority::Foreground).await?;
    let _other = tokio::time::timeout(
        Duration::from_millis(100),
        gate.admit("other", Priority::Side),
    )
    .await??;
    let mut waiters = Vec::new();
    for index in 0..3 {
        let (gate, log) = (Arc::clone(&gate), Arc::clone(&log));
        waiters.push(tokio::spawn(async move {
            let _permit = gate.admit("cred", Priority::Foreground).await?;
            log.lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push(index);
            tokio::time::sleep(Duration::from_millis(5)).await;
            anyhow::Ok(())
        }));
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    drop(held);
    for waiter in waiters {
        waiter.await??;
    }
    assert_eq!(
        *log.lock().unwrap_or_else(PoisonError::into_inner),
        [0, 1, 2]
    );
    Ok(())
}

/// A wait past the bound is a typed expiry naming the wait, not a hang.
#[tokio::test]
async fn a_wait_past_the_bound_expires_typed() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(30));
    let _held = gate.admit("cred", Priority::Foreground).await?;
    let Err(expired) = gate.admit("cred", Priority::Side).await else {
        anyhow::bail!("slot is held");
    };
    assert_eq!(expired.waited, Duration::from_millis(30));
    assert!(
        expired
            .to_string()
            .starts_with("credential_admission_wait:"),
        "{expired}"
    );
    Ok(())
}
// Poll once to register a waiter without relying on scheduler timing.
async fn queue<F: std::future::Future>(
    mut future: std::pin::Pin<&mut F>,
) -> anyhow::Result<()> {
    std::future::poll_fn(|cx| {
        std::task::Poll::Ready(match future.as_mut().poll(cx) {
            std::task::Poll::Pending => Ok(()),
            std::task::Poll::Ready(_) => Err(anyhow::anyhow!("credential already admitted")),
        })
    })
    .await
}

#[tokio::test]
async fn foreground_precedes_side_then_side_gets_its_fair_grant() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_secs(5));
    let holder = gate.admit("credential", Priority::Side).await?;
    let mut side = Box::pin(gate.admit("credential", Priority::Side));
    queue(side.as_mut()).await?;
    let mut foreground = Vec::new();
    for _ in 0..=PROVIDER_CREDENTIAL_FOREGROUND_BURST {
        let mut request = Box::pin(gate.admit("credential", Priority::Foreground));
        queue(request.as_mut()).await?;
        foreground.push(request);
    }
    drop(holder);
    let burst = usize::from(PROVIDER_CREDENTIAL_FOREGROUND_BURST);
    for request in &mut foreground[..burst] {
        queue(side.as_mut()).await?;
        drop(tokio::time::timeout(Duration::from_millis(200), request).await??);
    }
    let last = &mut foreground[burst];
    queue(last.as_mut()).await?;
    let permit = tokio::time::timeout(Duration::from_millis(200), side).await??;
    queue(last.as_mut()).await?;
    drop(permit);
    drop(tokio::time::timeout(Duration::from_millis(200), last).await??);
    Ok(())
}

/// SYN-6430: Core grants made while no side agent waited are not jumps over it.
/// After a Core streak, a Manager wake queued behind a held call must still
/// yield to the Core step queued after it (the live seq 45..58 starvation).
#[tokio::test]
async fn core_grants_without_a_waiting_side_do_not_spend_the_burst() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_secs(5));
    for _ in 0..PROVIDER_CREDENTIAL_FOREGROUND_BURST {
        drop(gate.admit("credential", Priority::Foreground).await?);
    }
    let holder = gate.admit("credential", Priority::Foreground).await?;
    let mut side = Box::pin(gate.admit("credential", Priority::Side));
    queue(side.as_mut()).await?;
    let mut core = Box::pin(gate.admit("credential", Priority::Foreground));
    queue(core.as_mut()).await?;
    drop(holder);
    let permit = tokio::time::timeout(Duration::from_millis(200), core)
        .await
        .map_err(|_| anyhow::anyhow!("core waited behind a side call it should precede"))??;
    queue(side.as_mut()).await?;
    drop(permit);
    drop(tokio::time::timeout(Duration::from_millis(200), side).await??);
    Ok(())
}

#[tokio::test]
async fn delegate_can_acquire_after_the_parent_step_returns() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_secs(5));
    let parent_step = gate.admit("credential", Priority::Foreground).await?;
    let mut side = Box::pin(gate.admit("credential", Priority::Side));
    let mut delegate = Box::pin(gate.admit("credential", Priority::Foreground));
    queue(side.as_mut()).await?;
    queue(delegate.as_mut()).await?;
    // The parent's provider permit is released before dispatching a wait.
    drop(parent_step);
    let child = tokio::time::timeout(Duration::from_millis(200), delegate).await??;
    queue(side.as_mut()).await?;
    drop(child);
    drop(tokio::time::timeout(Duration::from_millis(200), side).await??);
    Ok(())
}

#[tokio::test]
async fn foreground_retries_are_bounded_and_release_the_ticket() -> anyhow::Result<()> {
    let wait = Duration::from_millis(10);
    let gate = CredentialGate::new(wait);
    let held = gate.admit("credential", Priority::Side).await?;
    let Err(expired) = tokio::time::timeout(
        Duration::from_secs(1),
        gate.admit("credential", Priority::Foreground),
    )
    .await?
    else {
        anyhow::bail!("held credential admitted foreground");
    };
    assert_eq!(expired.attempts, PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS);
    assert_eq!(expired.waited, wait * u32::from(expired.attempts));
    drop(held);
    drop(
        tokio::time::timeout(
            Duration::from_millis(200),
            gate.admit("credential", Priority::Side),
        )
        .await??,
    );
    Ok(())
}

fn report(lane: CredentialLane) -> CredentialLaneReport {
    CredentialLaneReport { lane, cause: None }
}

/// SYN-6436: once a side receipt reports its own grant, a side step takes its own
/// permit while core holds the program's; core and side no longer serialize.
#[tokio::test]
async fn a_side_lane_with_its_own_grant_does_not_wait_behind_core() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(50));
    // Core's own first receipt reports the side lane: no side step has to confirm it first.
    gate.record_lane("adapter", SplitLane::Side, Some(&report(CredentialLane::Own)));
    let core = gate.admit(&gate.lane_key("adapter", StepRole::Core), Priority::Foreground).await?;
    let side = gate
        .admit(&gate.lane_key("adapter", StepRole::Side), Priority::Side)
        .await
        .map_err(|expired| anyhow::anyhow!("side waited behind core: {expired}"))?;
    // Without a delegate report, delegates stay on core's grant and core's permit.
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Delegate), Priority::Foreground).await.is_err());
    drop((core, side));
    Ok(())
}

/// Without a confirmed side grant (no report yet, or a fallback to the shared
/// credential), side and core share one permit.
#[tokio::test]
async fn a_shared_or_unreported_side_lane_keeps_one_permit() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(30));
    let core = gate.admit(&gate.lane_key("adapter", StepRole::Core), Priority::Foreground).await?;
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Side), Priority::Side).await.is_err());
    gate.record_lane("adapter", SplitLane::Side, Some(&report(CredentialLane::Own)));
    let fallback = CredentialLaneReport {
        lane: CredentialLane::Shared,
        cause: Some("staging_session_mint_failed:mint_shoal_session".to_owned()),
    };
    gate.record_lane("adapter", SplitLane::Side, Some(&fallback));
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Side), Priority::Side).await.is_err());
    gate.record_lane("adapter", SplitLane::Side, Some(&report(CredentialLane::Own)));
    gate.record_lane("adapter", SplitLane::Side, None);
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Side), Priority::Side).await.is_err());
    drop(core);
    Ok(())
}

/// SYN-6436 credlanes: once a receipt reports the delegate lane's own grant, a child
/// takes the delegate permit while core holds its own. Children share that one permit,
/// and the side lane is untouched by a delegate report.
#[tokio::test]
async fn a_delegate_lane_with_its_own_grant_does_not_wait_behind_core() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(50));
    gate.record_lane("adapter", SplitLane::Delegate, Some(&report(CredentialLane::Own)));
    let core = gate.admit(&gate.lane_key("adapter", StepRole::Core), Priority::Foreground).await?;
    let child = gate
        .admit(&gate.lane_key("adapter", StepRole::Delegate), Priority::Foreground)
        .await
        .map_err(|expired| anyhow::anyhow!("delegate waited behind core: {expired}"))?;
    // A second child waits on the one delegate permit; the side lane still shares core's.
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Delegate), Priority::Foreground).await.is_err());
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Side), Priority::Side).await.is_err());
    drop((core, child));
    Ok(())
}

/// A delegate fallback to core's grant (`shared`, with its typed cause) or no report
/// joins the children back onto core's permit.
#[tokio::test]
async fn a_shared_or_unreported_delegate_lane_keeps_one_permit() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(30));
    let core = gate.admit(&gate.lane_key("adapter", StepRole::Core), Priority::Foreground).await?;
    gate.record_lane("adapter", SplitLane::Delegate, Some(&report(CredentialLane::Own)));
    let fallback = CredentialLaneReport {
        lane: CredentialLane::Shared,
        cause: Some("staging_session_mint_failed:mint_shoal_session:http_402:insufficient_credits".to_owned()),
    };
    gate.record_lane("adapter", SplitLane::Delegate, Some(&fallback));
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Delegate), Priority::Foreground).await.is_err());
    gate.record_lane("adapter", SplitLane::Delegate, Some(&report(CredentialLane::Own)));
    gate.record_lane("adapter", SplitLane::Delegate, None);
    assert!(gate.admit(&gate.lane_key("adapter", StepRole::Delegate), Priority::Foreground).await.is_err());
    drop(core);
    Ok(())
}

/// Multi-slot credentials admit up to `max_in_flight` concurrent calls and preserve
/// foreground-burst / side-yield fairness once saturated.
#[tokio::test]
async fn multi_slot_credential_admits_concurrent_calls_and_preserves_fairness() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(50));
    let mut held = Vec::new();
    for _ in 0..4 {
        held.push(gate.admit_with_limit("codex", Priority::Foreground, 4).await?);
    }
    // Fifth concurrent call blocks while all 4 slots are held.
    let mut side = Box::pin(gate.admit_with_limit("codex", Priority::Side, 4));
    queue(side.as_mut()).await?;
    let mut foreground = Box::pin(gate.admit_with_limit("codex", Priority::Foreground, 4));
    queue(foreground.as_mut()).await?;
    // Releasing one slot admits foreground before side.
    drop(held.pop());
    let fg_permit = tokio::time::timeout(Duration::from_millis(200), foreground).await??;
    queue(side.as_mut()).await?;
    // Releasing another slot admits the waiting side caller.
    drop(held.pop());
    let side_permit = tokio::time::timeout(Duration::from_millis(200), side).await??;
    drop((fg_permit, side_permit, held));
    Ok(())
}

/// SYN-6598: a credential lowered by a single-flight hold steps back up by +1 after both
/// the clean-settle threshold and recovery cooldown elapse, instead of staying pinned at 1
/// until runtime restart.
#[tokio::test]
async fn lowered_concurrency_recovers_after_clean_settles_and_cooldown() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(50))
        .with_recovery(Duration::from_millis(25), 2, 3);
    let first = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    let second = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    assert!(second.has_siblings());
    assert!(second.lower_to_siblings());
    assert_eq!(first.current_capacity(), 1);
    second.release_unsettled();
    first.release_settled(); // clean settle 1 (before cooldown)

    // Still lowered before both threshold and cooldown complete (negative control).
    let p1 = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    assert_eq!(p1.current_capacity(), 1);
    assert!(gate.admit_with_limit("inkling", Priority::Foreground, 3).await.is_err());
    tokio::time::sleep(Duration::from_millis(30)).await;
    p1.release_settled(); // clean settle 2 after cooldown -> probes 1 -> 2

    let a = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    let b = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    assert_eq!(a.current_capacity(), 2);
    // Third call still blocked while capacity is 2 (additive +1 recovery, not jumping to 3).
    assert!(gate.admit_with_limit("inkling", Priority::Foreground, 3).await.is_err());
    tokio::time::sleep(Duration::from_millis(30)).await;
    a.release_settled();
    b.release_settled(); // 2 clean settles after cooldown -> probes 2 -> 3 (full capacity)

    let c1 = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    let c2 = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    let c3 = gate.admit_with_limit("inkling", Priority::Foreground, 3).await?;
    assert_eq!(c1.current_capacity(), 3);
    drop((c1, c2, c3));
    Ok(())
}

/// SYN-6598 negative control: unsettled releases never advance concurrency recovery, and a
/// collision during a recovery probe lowers again and doubles the cooldown exponentially.
#[tokio::test]
async fn unsettled_releases_do_not_recover_and_probe_collision_backs_off() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(30))
        .with_recovery(Duration::from_millis(30), 2, 2);
    let first = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    let second = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    assert!(second.lower_to_siblings());
    second.release_unsettled();
    first.release_unsettled(); // unsettled!

    tokio::time::sleep(Duration::from_millis(35)).await;
    for _ in 0..4 {
        let p = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
        assert_eq!(p.current_capacity(), 1);
        p.release_unsettled();
    }
    // Two clean settles now step 1 -> 2 (entering probe state).
    gate.admit_with_limit("inkling", Priority::Foreground, 2).await?.release_settled();
    gate.admit_with_limit("inkling", Priority::Foreground, 2).await?.release_settled();

    let p1 = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    let p2 = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    assert_eq!(p1.current_capacity(), 2);
    // Probe collides -> lowers back to 1 and doubles cooldown from 30ms to 60ms.
    assert!(p2.lower_to_siblings());
    p2.release_unsettled();
    p1.release_settled();

    tokio::time::sleep(Duration::from_millis(35)).await;
    // After 35ms (< 60ms doubled cooldown), two more clean settles must NOT raise yet.
    gate.admit_with_limit("inkling", Priority::Foreground, 2).await?.release_settled();
    let still_low = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    assert_eq!(still_low.current_capacity(), 1);
    tokio::time::sleep(Duration::from_millis(35)).await;
    still_low.release_settled(); // now >= 70ms >= 60ms and >= 2 clean settles -> recovers to 2
    let recovered = gate.admit_with_limit("inkling", Priority::Foreground, 2).await?;
    assert_eq!(recovered.current_capacity(), 2);
    drop(recovered);
    Ok(())
}

/// Negative control: `lower_to_siblings` returns false when no sibling holds the credential.
#[tokio::test]
async fn lower_to_siblings_without_sibling_is_noop() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_millis(30));
    let solo = gate.admit_with_limit("inkling", Priority::Foreground, 4).await?;
    assert!(!solo.has_siblings());
    assert!(!solo.lower_to_siblings());
    assert_eq!(solo.current_capacity(), 4);
    drop(solo);
    Ok(())
}

#[tokio::test]
async fn inkling_admission_keeps_the_deadline_when_a_retry_changes_lanes() -> anyhow::Result<()> {
    let gate = CredentialGate::new(Duration::from_secs(1));
    let now = tokio::time::Instant::now();
    let deadline = now + Duration::from_millis(30);
    let first = gate.admit_before("original", Priority::Foreground, 1, Some(deadline)).await?;
    drop(first);
    tokio::time::sleep_until(deadline).await;
    assert!(gate.admit_before("split", Priority::Foreground, 1, Some(deadline)).await.is_err());
    assert!(gate.admit_with_limit("split", Priority::Foreground, 1).await.is_ok());
    Ok(())
}
