//! Profile configuration, capability grants, self-trigger rollback, and authoritative attention policy.
use crate::domain_refusal::DomainRefusalCode;
use crate::turn_actor::JobPhase;
use std::collections::HashSet;

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::advice::facts::{ConfigField, ConfigScope, config_changed, rule_paused};
use crate::models::Provider;

pub const DEFAULT_ATTENTION_MIN_DELTA: f64 = 0.0;
pub const DEFAULT_ATTENTION_NOTIFY: bool = false;
pub const DEFAULT_ATTENTION_LIMIT: u8 = 8;
pub const MAX_ATTENTION_LIMIT: u8 = 32;

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct AttentionConfig {
    pub min_delta: f64,
    pub notify: bool,
    pub limit: u8,
}

impl Default for AttentionConfig {
    fn default() -> Self {
        Self {
            min_delta: DEFAULT_ATTENTION_MIN_DELTA,
            notify: DEFAULT_ATTENTION_NOTIFY,
            limit: DEFAULT_ATTENTION_LIMIT,
        }
    }
}

impl AttentionConfig {
    pub fn validate(&self, run: &str) -> Result<()> {
        use crate::fault::CheckValue;
        let code = DomainRefusalCode::InvalidAttentionRule;
        ensure!(
            self.min_delta.is_finite(),
            code.required(Some(run), "attention_min_delta_finite")
        );
        ensure!(
            self.min_delta >= 0.0,
            code.check(
                Some(run),
                "attention_min_delta_gte",
                CheckValue::Decimal(0.0),
                CheckValue::Decimal(self.min_delta)
            )
        );
        ensure!(
            self.limit <= MAX_ATTENTION_LIMIT,
            code.limit(
                Some(run),
                "attention_limit_lte",
                MAX_ATTENTION_LIMIT.into(),
                self.limit.into()
            )
        );
        Ok(())
    }
}

#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum WorkspacePermissions {
    Manual,
    Yolo,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub protocol: u8,
    pub(crate) core: Provider,
    pub(crate) side: Provider,
    pub wake: String,
    /// Retained for compatibility with saved configuration revisions.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub turn_limit: Option<u8>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attention: Option<AttentionConfig>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub advisor: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub machines: Option<Vec<crate::composition::Machine>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plugins: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hillclimb_wake: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub permissions: Option<WorkspacePermissions>,
}

impl Profile {
    pub fn effective_attention(&self) -> AttentionConfig {
        self.attention.clone().unwrap_or_default()
    }

    /// Refuse the multi-agent and research surfaces the compiled edition does not offer.
    fn admit_edition(&self, run: &str) -> anyhow::Result<()> {
        use crate::edition::{EditionFeature, require};
        if self.advisor == Some(true) {
            require(Some(run), EditionFeature::Advisor)?;
        }
        if self
            .machines
            .as_ref()
            .is_some_and(|machines| !machines.is_empty())
        {
            require(Some(run), EditionFeature::Machines)?;
        }
        for pack in self.plugins.iter().flatten() {
            crate::edition::require_bundled_pack(run, pack)?;
        }
        if self.hillclimb_wake == Some(true) {
            require(Some(run), EditionFeature::Hillclimb)?;
        }
        Ok(())
    }

    pub fn advisor_enabled(&self) -> bool {
        self.advisor == Some(true)
    }

    pub fn plugin_enabled(&self, plugin: &str) -> bool {
        if crate::edition::EDITION == crate::edition::Edition::Public
            && !crate::edition::PUBLIC_BUNDLED_PACKS.contains(&plugin)
        {
            return false;
        }
        if crate::edition::PUBLIC_BUNDLED_PACKS.contains(&plugin) {
            self.plugins
                .as_ref()
                .is_some_and(|plugins| plugins.iter().any(|name| name == plugin))
        } else {
            self.plugins
                .as_ref()
                .is_none_or(|plugins| plugins.iter().any(|name| name == plugin))
        }
    }
}

pub fn load_active(db: &Connection, run: &str) -> Result<(String, Profile)> {
    let (rev, config): (String, String) = db
        .query_row(
            "SELECT rev,config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::ActiveProfileRequired.required(Some(run), "active_profile_exists")
        })?;
    let profile: Profile =
        crate::role_migration::profile(&config).context("invalid_stored_profile")?;
    Ok((rev, profile))
}

pub fn load_revision(db: &Connection, run: &str, rev: &str) -> Result<Profile> {
    let config: String = db
        .query_row(
            "SELECT config FROM profiles WHERE run=? AND rev=? LIMIT 1",
            params![run, rev],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::ProfileRevisionRequired
                .required(Some(run), "profile_revision_exists")
        })?;
    crate::role_migration::profile(&config).context("invalid_stored_profile")
}

pub fn enabled(db: &Connection, run: &str, plugin: &str) -> Result<bool> {
    let raw: Option<String> = db
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = raw else {
        return Ok(
            crate::edition::offers(crate::edition::EditionFeature::Plugins)
                && !crate::edition::PUBLIC_BUNDLED_PACKS.contains(&plugin),
        );
    };
    let profile: Profile =
        crate::role_migration::profile(&raw).context("invalid_stored_profile")?;
    Ok(profile.plugin_enabled(plugin))
}

#[derive(Serialize)]
pub(crate) struct ConfigureReceipt {
    revision: String,
    active: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    seq: Option<i64>,
}

pub fn configure(
    db: &mut Connection,
    run: &str,
    profile: Profile,
    expected_revision: Option<&str>,
) -> Result<ConfigureReceipt> {
    ensure!(
        profile.protocol == 1,
        DomainRefusalCode::InvalidProfile.limit(
            Some(run),
            "profile_protocol_eq",
            1,
            profile.protocol.into()
        )
    );
    // Every write needs an approval, so no core may hold a standing grant.
    ensure!(
        profile.permissions != Some(WorkspacePermissions::Yolo),
        DomainRefusalCode::WorkspaceWriteUnsupported
            .required(Some(run), "workspace_write_grant_supported")
    );
    ensure!(
        !profile.core.is_retired() && !profile.side.is_retired(),
        DomainRefusalCode::ProviderRetired.required(Some(run), "profile_provider_dispatchable")
    );
    if let Some(rule) = &profile.attention {
        rule.validate(run)?;
    }
    profile.admit_edition(run)?;
    let hillclimb_wake = profile.hillclimb_wake == Some(true);
    if hillclimb_wake {
        ensure!(
            profile.plugins.as_ref().is_some_and(|plugins| {
                plugins.iter().any(|name| name == crate::hillclimb::PLUGIN)
            }) && profile.advisor == Some(true)
                && matches!(profile.wake.as_str(), "observation" | "decision"),
            DomainRefusalCode::InvalidHillclimbWakeGrant
                .required(Some(run), "hillclimb_wake_granted")
        );
    }
    if let Some(plugins) = &profile.plugins {
        let mut seen = HashSet::new();
        ensure!(
            plugins.iter().all(|name| {
                let supported = crate::edition::PUBLIC_BUNDLED_PACKS.contains(&name.as_str())
                    || matches!(name.as_str(), "research" | "memory" | "skills" | "swarms");
                supported && seen.insert(name.as_str())
            }),
            DomainRefusalCode::InvalidPluginComposition
                .required(Some(run), "supported_unique_plugins")
        );
        ensure!(
            profile.wake == "manual" || seen.contains("research") || hillclimb_wake,
            DomainRefusalCode::ResearchCapabilityRequired
                .required(Some(run), "wake_capability_granted")
        );
    }
    crate::composition::validate(
        run,
        profile.machines.as_deref().unwrap_or_default(),
        profile.plugins.as_deref(),
    )?;
    let config = serde_json::to_string(&profile)?;
    let revision = format!("{:x}", Sha256::digest(config.as_bytes()));
    let tx = db.transaction()?;
    let prev = tx
        .query_row(
            "SELECT rev FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get::<_, String>(0),
        )
        .optional()?;
    if let Some(expected) = expected_revision {
        ensure!(
            prev.as_deref() == Some(expected),
            DomainRefusalCode::StaleProfileRevision.required(Some(run), "active_revision_matches")
        );
    }
    #[derive(Serialize)]
    struct ProfileSelection<'a> {
        revision: &'a str,
        config: &'a Profile,
    }
    let scope = ConfigScope::Run { run };
    let old_profile = prev
        .as_deref()
        .map(|rev| load_revision(&tx, run, rev))
        .transpose()?;
    let previous = prev
        .as_deref()
        .zip(old_profile.as_ref())
        .map(|(revision, config)| ProfileSelection { revision, config });
    let candidate = ProfileSelection {
        revision: &revision,
        config: &profile,
    };
    let seq = if profile.wake == "panel.changed" {
        let prev = prev.as_deref().ok_or_else(|| {
            DomainRefusalCode::RollbackRequiresPreviousProfile
                .required(Some(run), "previous_profile_exists")
        })?;
        let restored: Option<i64> = tx
            .query_row(
                "SELECT r.seq FROM events r JOIN events p ON p.run=r.run AND p.seq=r.cause \
                 WHERE r.run=? \
                 AND r.kind='config.changed' AND json_extract(r.payload,'$.field')='profile' \
                 AND json_extract(r.payload,'$.to.revision')=? \
                 AND p.kind='advice.paused'  \
                 AND json_extract(p.payload,'$.revision')=? \
                 AND r.seq>(SELECT max(seq) FROM profiles WHERE run=?) \
                 ORDER BY r.seq DESC LIMIT 1",
                params![run, prev, revision, run],
                |row| row.get(0),
            )
            .optional()?;
        if let Some(seq) = restored {
            return Ok(ConfigureReceipt {
                revision,
                active: false,
                seq: Some(seq),
            });
        }
        let source = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
            r.get(0)
        })?;
        let cursor = rule_paused(
            &tx,
            run,
            source,
            "panel.changed",
            "self_trigger",
            json!({"revision": revision, "cause": "self_trigger", "rule": "panel.changed"}),
        )?;
        config_changed(
            &tx,
            run,
            Some(cursor),
            scope,
            ConfigField::Profile,
            Some(candidate),
            previous,
        )?
    } else {
        ensure!(
            matches!(profile.wake.as_str(), "observation" | "manual" | "decision"),
            DomainRefusalCode::InvalidWake.required(Some(run), "supported_wake_rule")
        );
        if prev.as_deref() == Some(&revision) {
            return Ok(ConfigureReceipt {
                revision,
                active: true,
                seq: None,
            });
        }
        let active: u64 = tx.query_row(
            "SELECT count(*) FROM jobs WHERE run=?1 AND phase IN (?2,?3)",
            params![run, JobPhase::Running.as_str(), JobPhase::Stopping.as_str()],
            |row| row.get(0),
        )?;
        ensure!(
            active == 0,
            DomainRefusalCode::ProfileBoundaryBusy.limit(Some(run), "active_jobs_eq", 0, active)
        );
        let seq = config_changed(
            &tx,
            run,
            None,
            scope,
            ConfigField::Profile,
            previous,
            Some(candidate),
        )?;
        crate::composition::install(
            &tx,
            run,
            &revision,
            seq,
            profile.machines.as_deref().unwrap_or_default(),
        )?;
        tx.execute(
            "INSERT INTO profiles VALUES(?,?,?,?)",
            params![run, seq, revision, config],
        )?;
        seq
    };
    tx.commit()?;
    Ok(ConfigureReceipt {
        revision,
        active: profile.wake != "panel.changed",
        seq: Some(seq),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn attention_config_rejects_unknown_fields_and_invalid_bounds() -> Result<()> {
        let extra = serde_json::from_str::<AttentionConfig>(
            r#"{"min_delta":0.0,"notify":false,"limit":2,"extra":1}"#,
        );
        ensure!(extra.is_err(), "unknown attention fields must be rejected");

        let valid = AttentionConfig::default();
        valid.validate("test")?;
        ensure!(valid.min_delta == DEFAULT_ATTENTION_MIN_DELTA);
        ensure!(valid.limit == DEFAULT_ATTENTION_LIMIT);
        ensure!(!valid.notify);

        let over_limit = AttentionConfig {
            min_delta: 0.0,
            notify: false,
            limit: MAX_ATTENTION_LIMIT + 1,
        };
        ensure!(
            over_limit.validate("test").is_err(),
            "limit above 32 must fail"
        );

        let negative = AttentionConfig {
            min_delta: -0.1,
            notify: false,
            limit: 4,
        };
        ensure!(
            negative.validate("test").is_err(),
            "negative min_delta must fail"
        );
        Ok(())
    }
}
