//! A fired monitor's wake payload (SIDE_AGENTS_SPEC §2.1): `{monitor, snapshot, observed_at}`.
//!
//! Recorded under `trigger.monitor` in the `wake.fired` fact and the queued wake input.

use serde::{Deserialize, Serialize};

use crate::monitors::model::{Monitor, Observation};
use crate::monitors::tick::FiredMonitor;

/// What the owner role is woken with when its monitor fires.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct MonitorPayload {
    /// The monitor that fired, as stored (`id`, `owner_role`, then its spec fields).
    pub(crate) monitor: Monitor,
    /// The observation whose condition held.
    pub(crate) snapshot: Observation,
    /// When the ticker pass observed it, in milliseconds.
    pub(crate) observed_at: u64,
}

impl From<FiredMonitor> for MonitorPayload {
    fn from(fired: FiredMonitor) -> Self {
        Self { monitor: fired.monitor, snapshot: fired.snapshot, observed_at: fired.observed_at_ms }
    }
}

#[cfg(test)]
mod tests {
    use super::super::Trigger;

    const FIXTURE: &str = include_str!("monitor_wake_trigger.json");

    /// The pinned `trigger` decodes into the typed payload and re-encodes byte-for-byte, and the
    /// typed encoding equals the `{monitor, snapshot, observed_at}` object the ticker built by hand.
    #[test]
    fn fixture_round_trips() -> anyhow::Result<()> {
        let fixture = FIXTURE.trim_end();
        let trigger: Trigger = serde_json::from_str(fixture)?;
        let Trigger::Monitor(payload) = &trigger else {
            anyhow::bail!("fixture is not a monitor trigger: {trigger:?}");
        };
        assert_eq!((payload.monitor.id.as_str(), payload.observed_at), ("m", 50));
        assert_eq!(payload.snapshot.fields.get("score"), Some(&1.5));
        assert_eq!(serde_json::to_string(&trigger)?, fixture);
        let hand_built = serde_json::json!({"monitor": {
            "monitor": payload.monitor,
            "snapshot": payload.snapshot,
            "observed_at": payload.observed_at,
        }});
        assert_eq!(serde_json::json!(trigger), hand_built);
        Ok(())
    }

    /// The other trigger arms keep their wire shape.
    #[test]
    fn deadline_and_signal_round_trip() -> anyhow::Result<()> {
        for case in [r#"{"deadline":{"at_ms":1000}}"#, r#"{"signal":{"kind":"k","seq":3}}"#] {
            let trigger: Trigger = serde_json::from_str(case)?;
            assert_eq!(serde_json::to_string(&trigger)?, case);
        }
        Ok(())
    }
}
