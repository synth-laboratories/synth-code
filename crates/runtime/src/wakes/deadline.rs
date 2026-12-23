//! When the driver passes again. Its timer stands still while the computer sleeps and the wall
//! clock does not, so a deadline holds both, and the wall clock is read again every so often.
use std::time::Duration;

use tokio::time::{Instant, sleep_until};

use super::ticker::Observe;

/// How long after the computer wakes a time that passed meanwhile may go unnoticed.
pub(crate) const LOOK_AGAIN: Duration = Duration::from_secs(2);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Deadline {
    timer: Instant,
    due_ms: i64,
}

impl Deadline {
    /// At `due_ms` on the wall clock, which read `observed_ms` when this was decided.
    pub(crate) fn at(due_ms: i64, observed_ms: i64) -> Self {
        let wait = u64::try_from(due_ms.saturating_sub(observed_ms)).unwrap_or(0);
        Self { timer: Instant::now() + Duration::from_millis(wait), due_ms }
    }

    /// In `wait` from now, by whichever clock gets there first.
    pub(crate) fn after(wait: Duration, observer: &dyn Observe) -> Self {
        let wait_ms = i64::try_from(wait.as_millis()).unwrap_or(i64::MAX);
        Self { timer: Instant::now() + wait, due_ms: observer.observed_ms().saturating_add(wait_ms) }
    }

    /// The earlier of the two, by each clock. Passing early costs one pass; late loses a wake.
    pub(crate) fn sooner(self, other: Option<Self>) -> Self {
        other.map_or(self, |other| Self { timer: self.timer.min(other.timer), due_ms: self.due_ms.min(other.due_ms) })
    }

    pub(crate) async fn reached(self, observer: &dyn Observe, look_again: Duration) {
        loop {
            let now = Instant::now();
            if now >= self.timer || observer.observed_ms() >= self.due_ms {
                return;
            }
            sleep_until(self.timer.min(now + look_again)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicI64, Ordering};

    struct Clock(AtomicI64);

    impl Observe for Clock {
        fn observed_ms(&self) -> i64 {
            self.0.load(Ordering::Relaxed)
        }
    }

    const NIGHT_MS: i64 = 8 * 3_600_000;
    const LOOK: Duration = Duration::from_millis(5);

    #[tokio::test]
    async fn a_time_that_passed_while_the_computer_slept_is_noticed_at_once() {
        let clock = Clock(AtomicI64::new(0));
        let morning = Deadline::after(Duration::from_secs(8 * 3_600), &clock);
        assert!(tokio::time::timeout(Duration::from_millis(50), morning.reached(&clock, LOOK)).await.is_err());
        // Eight hours pass on the wall and none on the timer.
        clock.0.store(NIGHT_MS, Ordering::Relaxed);
        assert!(tokio::time::timeout(Duration::from_secs(10), morning.reached(&clock, LOOK)).await.is_ok());
    }

    #[tokio::test]
    async fn a_wall_clock_set_back_does_not_put_a_deadline_off() {
        let clock = Clock(AtomicI64::new(NIGHT_MS));
        let soon = Deadline::after(Duration::from_millis(20), &clock);
        clock.0.store(0, Ordering::Relaxed);
        assert!(tokio::time::timeout(Duration::from_secs(10), soon.reached(&clock, LOOK)).await.is_ok());
    }

    #[test]
    fn the_sooner_of_two_deadlines_is_the_sooner_by_each_clock() {
        let now = Instant::now();
        let first = Deadline { timer: now, due_ms: 9 };
        let second = Deadline { timer: now + LOOK, due_ms: 3 };
        assert_eq!(first.sooner(Some(second)), Deadline { timer: now, due_ms: 3 });
        assert_eq!(first.sooner(None), first);
    }
}
