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
    /// The observation whose condition held (or its latest valid evidence revision).
    pub(crate) snapshot: Observation,
    /// When the ticker pass observed it, in milliseconds.
    pub(crate) observed_at: u64,
    /// Stable occurrence identity binding the wake (and any queued evidence refresh) to one fire.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) occurrence_id: Option<String>,
    /// Journal sequence of the originating immutable `monitor.fired` fact.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) monitor_fact_seq: Option<i64>,
    /// Journal sequence of the `monitor.evidence.revised` fact when this wake carries a revision.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) revision_fact_seq: Option<i64>,
    /// 1-based evidence revision within `occurrence_id`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) evidence_revision: Option<u64>,
    /// Prior queued `wake.fired` sequence replaced by this revision for the same occurrence.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) supersedes_wake_seq: Option<i64>,
    /// Compact provenance locator (`source:<id>/state@<seq>` or probe URI).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) evidence_ref: Option<String>,
    /// Resetting operator edit cause sequence when an edit triggered this fire directly.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) edit_cause_seq: Option<i64>,
    /// Set when an `in_doubt` failure notice resolved to a confirmed `failed` disposition.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) disposition_resolved: Option<bool>,
}

impl From<FiredMonitor> for MonitorPayload {
    fn from(fired: FiredMonitor) -> Self {
        Self {
            monitor: fired.monitor,
            snapshot: fired.snapshot,
            observed_at: fired.observed_at_ms,
            occurrence_id: None,
            monitor_fact_seq: None,
            revision_fact_seq: None,
            evidence_revision: Some(1),
            supersedes_wake_seq: None,
            evidence_ref: fired.evidence_ref,
            edit_cause_seq: fired.edit_cause_seq,
            disposition_resolved: None,
        }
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
        for case in [r#"{"deadline":{"at_ms":1000}}"#, r#"{"deadline":{"at_ms":1000,"by":"owner"}}"#, r#"{"signal":{"kind":"k","seq":3}}"#] {
            let trigger: Trigger = serde_json::from_str(case)?;
            assert_eq!(serde_json::to_string(&trigger)?, case);
        }
        Ok(())
    }
}
