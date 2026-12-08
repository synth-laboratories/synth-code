//! Bounded in-flight provider calls per credential (SYN-6436).
//!
//! Core and its delegates share the foreground class. Side agents receive the
//! next grant after a bounded foreground burst. The permit protects only the
//! provider process, so a parent can wait for delegates without holding it.
//!
//! Per-role grants (SYN-6436): when the adapter reports on a step receipt that
//! the side lane presents its own credential ([`CredentialLane::Own`]),
//! later side steps of that program take a separate permit, so core never waits
//! behind a side step. Until then, and again after any side step reports the
//! shared credential or no lane, side and core share one permit (starve2's
//! foreground burst still orders them).
//!
//! Delegate lane (SYN-6436 credlanes): the run's delegated children share one
//! delegate grant. Once a receipt reports it as [`CredentialLane::Own`] (on the
//! sibling `delegate_lane` field), delegate steps take a permit of their own, so a
//! child never waits behind Core's call and Core never waits behind a child's.
//! Children still take turns with each other on that one permit.

use std::{
    collections::{HashMap, HashSet, VecDeque},
    fmt,
    sync::{Arc, LazyLock, Mutex, PoisonError},
    time::Duration,
};

use engine_core::limits::{
    PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS, PROVIDER_CREDENTIAL_FOREGROUND_BURST,
    PROVIDER_CREDENTIAL_WAIT_SECONDS,
};
use serde::{Deserialize, Serialize};
use tokio::sync::Notify;

use crate::step_loop::StepRole;

pub(crate) static STEP_CREDENTIALS: LazyLock<CredentialGate> =
    LazyLock::new(|| CredentialGate::new(Duration::from_secs(PROVIDER_CREDENTIAL_WAIT_SECONDS)));

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Priority {
    Foreground,
    Side,
}

pub(crate) struct CredentialGate {
    slots: Mutex<HashMap<String, Arc<Slot>>>,
    /// (program, lane) pairs whose last receipt reported that lane's own credential.
    split: Mutex<HashSet<(String, SplitLane)>>,
    wait: Duration,
}

/// Which credential a side step presented, as the adapter reports it on the receipt.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum CredentialLane {
    /// The side lane's own grant (its own Gateway reservation).
    Own,
    /// Core's grant: the side mint was refused and the adapter fell back.
    Shared,
}

/// `credential_lane` on a step receipt; `cause` names a fallback's typed refusal.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct CredentialLaneReport {
    pub(crate) lane: CredentialLane,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) cause: Option<String>,
}

/// A lane that may present its own grant instead of core's. Closed.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub(crate) enum SplitLane {
    /// Manager, Advisor and Visualizer steps (one side grant).
    Side,
    /// The run's delegated children (one delegate grant, shared by every child).
    Delegate,
}

impl SplitLane {
    /// Separates this lane's permit key from the program's shared key.
    const fn suffix(self) -> &'static str {
        match self {
            Self::Side => "\u{1f}side",
            Self::Delegate => "\u{1f}delegate",
        }
    }

    const fn of(role: StepRole) -> Option<Self> {
        match role {
            StepRole::Core => None,
            StepRole::Side => Some(Self::Side),
            StepRole::Delegate => Some(Self::Delegate),
        }
    }
}

#[derive(Debug)]
struct Queue {
    in_flight: usize,
    max_in_flight: usize,
    foreground: VecDeque<Arc<()>>,
    side: VecDeque<Arc<()>>,
    foreground_granted: u8,
    /// Permits released so far (budget402): a settle may free hold a refused carve needed.
    settles: u64,
    /// The upstream's own per-credential concurrency, learned from a single-flight hold
    /// refused while siblings were in flight (starve). `None` until one is seen.
    upstream_max: Option<usize>,
}

impl Queue {
    fn new(max_in_flight: usize) -> Self {
        Self {
            in_flight: 0,
            max_in_flight: max_in_flight.max(1),
            foreground: VecDeque::new(),
            side: VecDeque::new(),
            foreground_granted: 0,
            settles: 0,
            upstream_max: None,
        }
    }

    /// Calls this credential admits at once: the caller's limit, lowered to what the
    /// upstream has shown it admits.
    fn capacity(&self) -> usize {
        self.upstream_max.map_or(self.max_in_flight, |upstream| upstream.min(self.max_in_flight))
    }

    fn class(&mut self, priority: Priority) -> &mut VecDeque<Arc<()>> {
        match priority {
            Priority::Foreground => &mut self.foreground,
            Priority::Side => &mut self.side,
        }
    }

    fn next(&self) -> Priority {
        if !self.side.is_empty()
            && (self.foreground.is_empty()
                || self.foreground_granted >= PROVIDER_CREDENTIAL_FOREGROUND_BURST)
        {
            Priority::Side
        } else {
            Priority::Foreground
        }
    }

    fn grant(&mut self, priority: Priority, token: &Arc<()>) -> bool {
        if self.in_flight >= self.capacity() || self.next() != priority {
            return false;
        }
        let class = self.class(priority);
        if !class.front().is_some_and(|front| Arc::ptr_eq(front, token)) {
            return false;
        }
        class.pop_front();
        self.in_flight += 1;
        if priority == Priority::Foreground {
            // Only a grant that passes a waiting side agent spends the burst; a Core
            // streak with no side waiter must not pre-spend it (SYN-6430).
            self.foreground_granted = if self.side.is_empty() {
                0
            } else {
                self.foreground_granted
                    .saturating_add(1)
                    .min(PROVIDER_CREDENTIAL_FOREGROUND_BURST)
            };
        } else {
            self.foreground_granted = 0;
        }
        true
    }
}

#[derive(Debug)]
struct Slot {
    queue: Mutex<Queue>,
    changed: Notify,
}

impl Slot {
    fn new(max_in_flight: usize) -> Self {
        Self {
            queue: Mutex::new(Queue::new(max_in_flight)),
            changed: Notify::new(),
        }
    }
}

#[derive(Debug)]
pub(crate) struct CredentialPermit {
    slot: Arc<Slot>,
    /// Whether the release may have freed budget hold (budget402). A call whose budget
    /// carve was refused held none, so its release never wakes a settle waiter.
    settles: bool,
}

impl Drop for CredentialPermit {
    fn drop(&mut self) {
        let mut queue = self
            .slot
            .queue
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        debug_assert!(queue.in_flight > 0);
        queue.in_flight = queue.in_flight.saturating_sub(1);
        if self.settles {
            queue.settles = queue.settles.saturating_add(1);
        }
        drop(queue);
        self.slot.changed.notify_waiters();
    }
}

impl CredentialPermit {
    /// Watch this credential's sibling calls settle. Taken while the permit is held; the
    /// step re-sends only after a refused carve, whose release never counts as a settle.
    pub(crate) fn settle_watch(&self) -> SettleWatch {
        let settles = self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner).settles;
        SettleWatch { slot: Arc::clone(&self.slot), seen: settles }
    }

    /// Release a call whose budget carve was refused: it held no budget, so no settle.
    pub(crate) fn release_unsettled(mut self) {
        self.settles = false;
    }

    /// Release a call that may have held budget: one settle.
    pub(crate) fn release_settled(self) {}

    /// The upstream refused this call a single-flight hold (starve, F5). With sibling calls
    /// still in flight on the credential, the hold is theirs: the upstream admits no more
    /// than those siblings at once, so the credential's capacity is lowered to that count,
    /// and the step re-sends through the gate queue once a sibling releases instead of
    /// polling the upstream. Returns whether siblings were in flight; with none, the hold
    /// is not ours to wait out and stays final.
    pub(crate) fn lower_to_siblings(&self) -> bool {
        let mut queue = self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner);
        // This permit is still held, so it counts itself once.
        let siblings = queue.in_flight.saturating_sub(1);
        if siblings == 0 {
            return false;
        }
        queue.upstream_max = Some(queue.upstream_max.map_or(siblings, |known| known.min(siblings)));
        true
    }
}

/// The adapter's report of an upstream single-flight hold: the Gateway refused the call
/// before dispatch because another call on the same credential is in flight
/// (`provider_fault.py` `_RETRYABLE`: `rate_limit_exceeded`, retryable, cause the base code).
/// Shoal's `session_turn_in_flight` is not one: it holds one turn per conversation, not per
/// credential, so it says nothing about the credential's concurrency.
pub(crate) fn single_flight_hold(fault: &crate::fault::ProviderFault) -> bool {
    const HOLDS: [&str; 2] = ["prior_call_in_flight", "rate_hold"];
    fault.code == crate::fault::FaultCode::RateLimitExceeded
        && fault.retryable
        && HOLDS.contains(&fault.cause.as_str())
}

/// The settles of one credential's calls, as seen by one step whose own permit was
/// released (budget402). Lets a step refused its budget carve wait for a sibling's hold.
#[derive(Debug)]
pub(crate) struct SettleWatch {
    slot: Arc<Slot>,
    /// Settles already accounted for.
    seen: u64,
}

impl SettleWatch {
    /// Calls still in flight on the credential (the step's own permit is already released).
    pub(crate) fn siblings_in_flight(&self) -> usize {
        self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner).in_flight
    }

    /// Consume one sibling settle observed since the last one, if any.
    pub(crate) fn take_settle(&mut self) -> bool {
        let settles = self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner).settles;
        if settles <= self.seen {
            return false;
        }
        self.seen = self.seen.saturating_add(1);
        true
    }

    /// Wait for the next sibling settle and consume it. Unbounded: the caller bounds it.
    pub(crate) async fn next_settle(&mut self) {
        let slot = Arc::clone(&self.slot);
        loop {
            let changed = slot.changed.notified();
            tokio::pin!(changed);
            // Register before observing the count so a concurrent release cannot be lost.
            changed.as_mut().enable();
            if self.take_settle() {
                return;
            }
            changed.await;
        }
    }
}

struct Waiter {
    slot: Arc<Slot>,
    priority: Priority,
    token: Arc<()>,
}

impl Waiter {
    fn new(slot: Arc<Slot>, priority: Priority) -> Self {
        let token = Arc::new(());
        slot.queue
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .class(priority)
            .push_back(Arc::clone(&token));
        Self {
            slot,
            priority,
            token,
        }
    }

    async fn acquire(&self) -> CredentialPermit {
        loop {
            let changed = self.slot.changed.notified();
            tokio::pin!(changed);
            // Register before observing the queue so a concurrent release cannot be lost.
            changed.as_mut().enable();
            let (granted, wake_more) = {
                let mut queue = self
                    .slot
                    .queue
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner);
                let granted = queue.grant(self.priority, &self.token);
                let wake_more = granted
                    && queue.in_flight < queue.capacity()
                    && (!queue.foreground.is_empty() || !queue.side.is_empty());
                (granted, wake_more)
            };
            if granted {
                if wake_more {
                    self.slot.changed.notify_waiters();
                }
                return CredentialPermit { slot: Arc::clone(&self.slot), settles: true };
            }
            changed.await;
        }
    }
}

impl Drop for Waiter {
    fn drop(&mut self) {
        let mut queue = self
            .slot
            .queue
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        let class = queue.class(self.priority);
        let len_before = class.len();
        class.retain(|token| !Arc::ptr_eq(token, &self.token));
        let removed = class.len() != len_before;
        drop(queue);
        if removed {
            self.slot.changed.notify_waiters();
        }
    }
}

/// The wait expired before an adapter was spawned. No provider request was sent.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct CredentialWaitExpired {
    pub(crate) waited: Duration,
    pub(crate) attempts: u8,
}

impl fmt::Display for CredentialWaitExpired {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "credential_admission_wait: the credential stayed busy for {}ms across {} attempts; nothing was sent",
            self.waited.as_millis(),
            self.attempts,
        )
    }
}

impl std::error::Error for CredentialWaitExpired {}

impl CredentialGate {
    pub(crate) fn new(wait: Duration) -> Self {
        Self {
            slots: Mutex::new(HashMap::new()),
            split: Mutex::new(HashSet::new()),
            wait,
        }
    }

    /// The permit key a step of `program` in `role` waits on: a side or delegate
    /// lane's own key only once the adapter has confirmed that lane presents its own
    /// credential; core's key otherwise.
    pub(crate) fn lane_key(&self, program: &str, role: StepRole) -> String {
        let split = self.split.lock().unwrap_or_else(PoisonError::into_inner);
        match SplitLane::of(role) {
            Some(lane) if split.contains(&(program.to_owned(), lane)) => {
                format!("{program}{}", lane.suffix())
            }
            Some(_) | None => program.to_owned(),
        }
    }

    /// Record the state of `lane` a receipt reported (every role's receipt reports
    /// both lanes, so core's first step can split them before any side or delegate
    /// step waits). `Own` splits the program's lane; `Shared` or no report joins it back.
    pub(crate) fn record_lane(&self, program: &str, lane: SplitLane, report: Option<&CredentialLaneReport>) {
        let mut split = self.split.lock().unwrap_or_else(PoisonError::into_inner);
        let key = (program.to_owned(), lane);
        match report.map(|report| report.lane) {
            Some(CredentialLane::Own) => {
                split.insert(key);
            }
            Some(CredentialLane::Shared) | None => {
                split.remove(&key);
            }
        }
    }

    /// Only this pre-send wait is retried. A waiter stays in order across attempts.
    #[cfg(test)]
    pub(crate) async fn admit(
        &self,
        credential: &str,
        priority: Priority,
    ) -> Result<CredentialPermit, CredentialWaitExpired> {
        self.admit_with_limit(credential, priority, 1).await
    }

    /// Admit up to `max_in_flight` concurrent calls on `credential`, preserving fair
    /// foreground-burst and side-yield ordering once saturated.
    pub(crate) async fn admit_with_limit(
        &self,
        credential: &str,
        priority: Priority,
        max_in_flight: usize,
    ) -> Result<CredentialPermit, CredentialWaitExpired> {
        let limit = max_in_flight.max(1);
        let (slot, raised) = {
            let mut slots = self.slots.lock().unwrap_or_else(PoisonError::into_inner);
            let slot = Arc::clone(
                slots
                    .entry(credential.to_owned())
                    .or_insert_with(|| Arc::new(Slot::new(limit))),
            );
            let mut queue = slot.queue.lock().unwrap_or_else(PoisonError::into_inner);
            let raised = limit > queue.max_in_flight;
            if queue.max_in_flight != limit {
                queue.max_in_flight = limit;
            }
            drop(queue);
            (slot, raised)
        };
        if raised {
            slot.changed.notify_waiters();
        }
        let attempts = match priority {
            Priority::Foreground => PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS,
            Priority::Side => 1,
        };
        let waiter = Waiter::new(slot, priority);
        for _ in 0..attempts {
            if let Ok(permit) = tokio::time::timeout(self.wait, waiter.acquire()).await {
                return Ok(permit);
            }
        }
        Err(CredentialWaitExpired {
            waited: self.wait.saturating_mul(u32::from(attempts)),
            attempts,
        })
    }
}

#[cfg(test)]
mod tests {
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
}
