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
    time::{Duration, Instant},
};

use engine_core::limits::{
    PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS, PROVIDER_CREDENTIAL_FOREGROUND_BURST,
    PROVIDER_CREDENTIAL_RECOVERY_BACKOFF_MAX_SHIFT, PROVIDER_CREDENTIAL_RECOVERY_SECONDS,
    PROVIDER_CREDENTIAL_RECOVERY_SETTLES, PROVIDER_CREDENTIAL_WAIT_SECONDS,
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

#[derive(Clone, Copy, Debug)]
struct RecoveryPolicy {
    cooldown: Duration,
    settles: u64,
    backoff_max_shift: u32,
}

impl Default for RecoveryPolicy {
    fn default() -> Self {
        Self {
            cooldown: Duration::from_secs(PROVIDER_CREDENTIAL_RECOVERY_SECONDS),
            settles: PROVIDER_CREDENTIAL_RECOVERY_SETTLES,
            backoff_max_shift: PROVIDER_CREDENTIAL_RECOVERY_BACKOFF_MAX_SHIFT,
        }
    }
}

pub(crate) struct CredentialGate {
    slots: Mutex<HashMap<String, Arc<Slot>>>,
    /// (program, lane) pairs whose last receipt reported that lane's own credential.
    split: Mutex<HashSet<(String, SplitLane)>>,
    /// Per-(program, provider) route credential states recorded independently so a missing
    /// side-route credential refuses only side roles while an authenticated Core continues.
    wait: Duration,
    recovery: RecoveryPolicy,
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
    last_grant: Option<tokio::time::Instant>,
    /// The upstream's own per-credential concurrency, learned from a single-flight hold
    /// refused while siblings were in flight (starve). `None` until one is seen or once
    /// additive recovery probes back to `max_in_flight` (SYN-6598).
    upstream_max: Option<usize>,
    /// When `upstream_max` was last lowered or stepped up by a recovery probe.
    lowered_at: Option<Instant>,
    /// Clean settled permits since the last lowering or recovery probe.
    clean_settles_since_lower: u64,
    /// Binary exponential cooldown shift applied when a recovery probe collides again.
    recovery_backoff_step: u32,
    /// Whether the current capacity came from a recovery probe not yet confirmed clean.
    probing: bool,
    recovery: RecoveryPolicy,
}

impl Queue {
    fn new(max_in_flight: usize, recovery: RecoveryPolicy) -> Self {
        Self {
            in_flight: 0,
            max_in_flight: max_in_flight.max(1),
            foreground: VecDeque::new(),
            side: VecDeque::new(),
            foreground_granted: 0,
            settles: 0,
            last_grant: None,
            upstream_max: None,
            lowered_at: None,
            clean_settles_since_lower: 0,
            recovery_backoff_step: 0,
            probing: false,
            recovery,
        }
    }

    fn effective_cooldown(&self) -> Duration {
        let shift = self.recovery_backoff_step.min(self.recovery.backoff_max_shift);
        let factor = 1u32.checked_shl(shift).unwrap_or(u32::MAX);
        self.recovery.cooldown.saturating_mul(factor)
    }

    /// Account for one clean settled call (SYN-6598). After both the clean-settle threshold
    /// and the exponential cooldown elapse, probes capacity upward by +1 toward
    /// `max_in_flight`. Returns `(from_capacity, to_capacity, max_in_flight)` on step-up.
    fn record_clean_settle(&mut self, now: Instant) -> Option<(usize, usize, usize)> {
        let required = self.recovery.settles.max(1);
        if let Some(cap) = self.upstream_max {
            if cap >= self.max_in_flight {
                self.upstream_max = None;
                self.lowered_at = None;
                self.clean_settles_since_lower = 0;
                self.probing = false;
                return None;
            }
            self.clean_settles_since_lower = self.clean_settles_since_lower.saturating_add(1);
            let elapsed_ok = self
                .lowered_at
                .is_some_and(|at| now.saturating_duration_since(at) >= self.effective_cooldown());
            if self.clean_settles_since_lower >= required && elapsed_ok {
                let next = cap.saturating_add(1).min(self.max_in_flight);
                self.upstream_max = if next >= self.max_in_flight { None } else { Some(next) };
                self.lowered_at = Some(now);
                self.clean_settles_since_lower = 0;
                self.probing = true;
                return Some((cap, next, self.max_in_flight));
            }
        } else if self.probing || self.recovery_backoff_step > 0 {
            self.clean_settles_since_lower = self.clean_settles_since_lower.saturating_add(1);
            if self.clean_settles_since_lower >= required {
                self.probing = false;
                self.recovery_backoff_step = 0;
                self.lowered_at = None;
                self.clean_settles_since_lower = 0;
            }
        }
        None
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
        self.last_grant = Some(tokio::time::Instant::now());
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
    fn new(max_in_flight: usize, recovery: RecoveryPolicy) -> Self {
        Self {
            queue: Mutex::new(Queue::new(max_in_flight, recovery)),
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
        let recovered = if self.settles {
            queue.settles = queue.settles.saturating_add(1);
            queue.record_clean_settle(Instant::now())
        } else {
            None
        };
        drop(queue);
        if let Some((from, to, max)) = recovered {
            eprintln!("credential_gate_concurrency_recovered from={from} to={to} max={max}");
        }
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

    /// Whether at least one sibling call is currently holding a permit on this credential lane.
    pub(crate) fn has_siblings(&self) -> bool {
        self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner).in_flight > 1
    }

    /// Current admitted concurrency ceiling on this credential lane.
    pub(crate) fn current_capacity(&self) -> usize {
        self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner).capacity()
    }

    /// The upstream refused this call a single-flight hold (starve, F5). With sibling calls
    /// still in flight on the credential, the hold is theirs: the upstream admits no more
    /// than those siblings at once, so the credential's capacity is lowered to that count,
    /// and the step re-sends through the gate queue once a sibling releases instead of
    /// polling the upstream. Returns whether siblings were in flight; with none, the hold
    /// is not ours to wait out and stays final.
    ///
    /// If the collision happens while probing an increased concurrency limit (SYN-6598),
    /// the recovery cooldown backs off exponentially up to `backoff_max_shift`.
    pub(crate) fn lower_to_siblings(&self) -> bool {
        let mut queue = self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner);
        // This permit is still held, so it counts itself once.
        let siblings = queue.in_flight.saturating_sub(1);
        if siblings == 0 {
            return false;
        }
        if queue.probing {
            queue.recovery_backoff_step = queue
                .recovery_backoff_step
                .saturating_add(1)
                .min(queue.recovery.backoff_max_shift);
        }
        queue.probing = false;
        queue.upstream_max = Some(queue.upstream_max.map_or(siblings, |known| known.min(siblings)));
        queue.lowered_at = Some(Instant::now());
        queue.clean_settles_since_lower = 0;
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

    async fn acquire(
        &self,
        began: tokio::time::Instant,
        deadline: tokio::time::Instant,
        stall: Duration,
    ) -> Option<CredentialPermit> {
        loop {
            let changed = self.slot.changed.notified();
            tokio::pin!(changed);
            // Register before observing the queue so a concurrent release cannot be lost.
            changed.as_mut().enable();
            let (granted, wake_more, expires) = {
                let mut queue = self.slot.queue.lock().unwrap_or_else(PoisonError::into_inner);
                let progress = queue.last_grant.map_or(began, |grant| began.max(grant));
                let expires = deadline.min(progress + stall);
                if tokio::time::Instant::now() >= expires {
                    return None;
                }
                let granted = queue.grant(self.priority, &self.token);
                let wake_more = granted
                    && queue.in_flight < queue.capacity()
                    && (!queue.foreground.is_empty() || !queue.side.is_empty());
                (granted, wake_more, expires)
            };
            if granted {
                if wake_more {
                    self.slot.changed.notify_waiters();
                }
                return Some(CredentialPermit { slot: Arc::clone(&self.slot), settles: true });
            }
            tokio::select! {
                () = changed => {}
                () = tokio::time::sleep_until(expires) => {}
            }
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
            recovery: RecoveryPolicy::default(),
        }
    }

    #[cfg(test)]
    pub(crate) fn with_recovery(mut self, cooldown: Duration, settles: u64, backoff_max_shift: u32) -> Self {
        self.recovery = RecoveryPolicy { cooldown, settles, backoff_max_shift };
        self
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
    #[cfg(test)]

    pub(crate) async fn admit_with_limit(
        &self,
        credential: &str,
        priority: Priority,
        max_in_flight: usize,
    ) -> Result<CredentialPermit, CredentialWaitExpired> {
        self.admit_before(credential, priority, max_in_flight, None).await
    }

    /// A retry may change lanes, but keeps the original Inkling admission deadline.
    pub(crate) async fn admit_before(
        &self,
        credential: &str,
        priority: Priority,
        max_in_flight: usize,
        inkling_deadline: Option<tokio::time::Instant>,
    ) -> Result<CredentialPermit, CredentialWaitExpired> {
        let limit = max_in_flight.max(1);
        let (slot, raised) = {
            let mut slots = self.slots.lock().unwrap_or_else(PoisonError::into_inner);
            let recovery = self.recovery;
            let slot = Arc::clone(
                slots
                    .entry(credential.to_owned())
                    .or_insert_with(|| Arc::new(Slot::new(limit, recovery))),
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
        let began = tokio::time::Instant::now();
        let total = self.wait.saturating_mul(u32::from(attempts));
        let (deadline, stall) = match inkling_deadline {
            Some(deadline) => (deadline, Duration::from_secs(engine_core::limits::PROVIDER_CREDENTIAL_INKLING_STALL_SECONDS)),
            None => (began + total, total),
        };
        Waiter::new(slot, priority).acquire(began, deadline, stall).await.ok_or_else(|| CredentialWaitExpired {
            waited: inkling_deadline.map_or(total, |_| began.elapsed()),
            attempts: if inkling_deadline.is_some() { 1 } else { attempts },
        })
    }
}

#[cfg(test)]
#[path = "credential_gate_tests.rs"]
mod tests;
