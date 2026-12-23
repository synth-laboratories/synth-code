//! Resolve the native stale monitor attached to one exact mounted panel.

use crate::monitors::model::{Badge, Condition, Source};
use crate::monitors::store::{self, MonitorControlIdentity, MonitorRefusal};
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(super) struct PanelPin {
    pub(super) id: String,
    pub(super) source: String,
    pub(super) view: String,
    pub(super) registration_sha256: String,
}

#[derive(Clone, Deserialize, Serialize)]
pub(super) struct PanelBinding {
    pub(super) pin: PanelPin,
    pub(super) stale_monitor: MonitorControlIdentity,
}

impl PanelBinding {
    pub(super) fn resolve(db: &Connection, run: &str, pin: &PanelPin) -> Result<Option<Self>> {
        let registration = db.query_row(
            "SELECT p.owner_role,s.registration
             FROM side_panels_v1 p JOIN surface_sources s ON s.run=p.run AND s.source=p.source
             WHERE p.run=?1 AND p.panel_id=?2 AND p.source=?3
               AND json_extract(p.view_spec,'$.view')=?4",
            params![run, pin.id, pin.source, pin.view],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        ).optional()?;
        let Some((owner, raw)) = registration else {
            return Ok(None);
        };
        let raw: Box<RawValue> = serde_json::from_str(&raw)?;
        let canonical = crate::provider_receipt::canonical(&raw)?;
        let digest = format!("{:x}", Sha256::digest(canonical.get().as_bytes()));
        if digest != pin.registration_sha256 {
            return Ok(None);
        }
        let mounted = crate::surface::view::load(db, run)?.layout.mounts.into_iter().any(|mount| {
            mount.id.as_str() == pin.id
                && mount.source_id.as_str() == pin.source
                && mount.view_id.as_str() == pin.view
        });
        if !mounted {
            return Ok(None);
        }
        let [stale, _shape] = crate::agent_tools::panel::monitor_ids(&pin.id);
        let Some(stored) = store::load(db, run, &stale)? else {
            return Ok(None);
        };
        let spec = &stored.monitor.spec;
        if stored.monitor.owner_role != owner
            || !matches!(&spec.source, Source::Panel { id } if id == &pin.source)
            || !matches!(&spec.condition, Condition::Stale { .. })
            || !matches!(&spec.on_fire.badge, Badge::Panel { id } if id == &pin.id)
        {
            return Ok(None);
        }
        let Some(stale_monitor) = store::control_identity(db, run, &stale)? else {
            return Ok(None);
        };
        Ok(Some(Self { pin: pin.clone(), stale_monitor }))
    }

    pub(super) fn still_matches(&self, db: &Connection, run: &str) -> Result<bool> {
        Ok(Self::resolve(db, run, &self.pin)?
            .is_some_and(|current| current.stale_monitor == self.stale_monitor))
    }

    /// End the monitors tied to this panel's automation (the stale monitor and an unclaimed
    /// shape monitor) with owner `monitor.removed` facts; the panel itself stays mounted.
    /// Returns the last fact's seq.
    pub(super) fn end_monitors(
        &self, tx: &Transaction, run: &str, now_ms: u64,
    ) -> Result<Result<Option<i64>, MonitorRefusal>> {
        let [_, shape] = crate::agent_tools::panel::monitor_ids(&self.pin.id);
        let mut targets = vec![self.stale_monitor.clone()];
        if !super::monitor_claimed(tx, run, &shape, None)?
            && let Some(identity) = store::control_identity(tx, run, &shape)?
            && identity.owner_role == self.stale_monitor.owner_role
        {
            targets.push(identity);
        }
        let mut last = None;
        for identity in &targets {
            match store::remove_controlled(tx, run, identity, now_ms)? {
                Ok(receipt) => last = receipt.seq.or(last),
                Err(MonitorRefusal::NotFound) => {}
                Err(refusal) => return Ok(Err(refusal)),
            }
        }
        Ok(Ok(last))
    }
}
