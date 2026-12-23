//! Profile configuration, capability grants, self-trigger rollback, and authoritative attention policy.
use crate::domain_refusal::DomainRefusalCode;
use crate::turn_actor::JobPhase;
use std::collections::HashSet;

use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::advice::facts::{ConfigField, ConfigScope, config_changed, rule_paused};
use crate::models::{Provider, SideModelBinding};

pub const DEFAULT_ATTENTION_MIN_DELTA: f64 = 0.0;
pub const DEFAULT_ATTENTION_NOTIFY: bool = false;
pub const DEFAULT_ATTENTION_LIMIT: u8 = 8;
pub const MAX_ATTENTION_LIMIT: u8 = engine_core::limits::ATTENTION_LIMIT_MAX;

/// Strip the retired `turn_limit` key from stored revisions. Nothing ever enforced it (turns have
/// no step limit), so removal changes no behavior. Revision ids are kept: they
/// name history, and nothing recomputes them from the stored config. Configure refuses the key.
pub(crate) const RETIRE_TURN_LIMIT: &str = "UPDATE profiles SET config=json_remove(config,'$.turn_limit')
    WHERE json_valid(config) AND json_type(config,'$.turn_limit') IS NOT NULL;";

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

/// A bundled pack's per-workspace switch. Closed: absence in a profile is `Off`.
#[derive(Debug, Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PackSwitch {
    Off,
    On,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub protocol: u8,
    pub(crate) core: Provider,
    pub(crate) side: Provider,
    pub wake: String,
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
    /// Agent definitions (spec §0.1); live revisions go through `profile_agents::store`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agents: Option<Vec<crate::profile_agents::AgentEntry>>,
    /// The bundled `subagents` pack (SYN-6299): absent means off, a single-agent run with no
    /// side agent armed. `on` seeds `agents` (or the shipped defaults) at run start.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subagents: Option<PackSwitch>,
    /// Eval-mode capture (SYN-6433); absent means `trace.capture = off`. // lane:traces
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trace: Option<crate::model_io::TraceConfig>,
}

impl Profile {
    pub fn effective_attention(&self) -> AttentionConfig {
        self.attention.clone().unwrap_or_default()
    }

    /// Refuse the multi-agent and research surfaces the compiled edition does not offer.
    fn admit_edition(&self, run: &str) -> anyhow::Result<()> {
        use crate::edition::{EditionFeature, require, require_with_pack};
        // The public edition offers both with the bundled `subagents` pack on (SYN-6299).
        if self.advisor == Some(true) {
            require_with_pack(run, EditionFeature::Advisor, self.subagents_enabled())?;
        }
        if self.subagents_enabled() {
            require_with_pack(run, EditionFeature::Subagents, true)?;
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

    /// Whether the `subagents` pack is on for this run (SYN-6299: off by default).
    pub fn subagents_enabled(&self) -> bool {
        self.subagents == Some(PackSwitch::On)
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
    configure_with_initial_models(db, run, profile, expected_revision, &[])
}

pub(crate) fn configure_with_initial_models(
    db: &mut Connection,
    run: &str,
    profile: Profile,
    expected_revision: Option<&str>,
    initial_side_models: &[SideModelBinding],
) -> Result<ConfigureReceipt> {
    let tx = db.transaction()?;
    let receipt = configure_in(&tx, run, profile, expected_revision, initial_side_models)?;
    tx.commit()?;
    Ok(receipt)
}

/// As [`configure_with_initial_models`], in a transaction that the caller commits.
pub(crate) fn configure_in(
    tx: &Transaction<'_>,
    run: &str,
    profile: Profile,
    expected_revision: Option<&str>,
    initial_side_models: &[SideModelBinding],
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
    // Public edition enforces manual approval on every write; beta admits YOLO for core user turns.
    if cfg!(feature = "public-edition") {
        ensure!(
            profile.permissions != Some(WorkspacePermissions::Yolo),
            DomainRefusalCode::WorkspaceWriteUnsupported
                .required(Some(run), "workspace_write_grant_supported")
        );
    }
    ensure!(
        !profile.core.is_retired() && !profile.side.is_retired(),
        DomainRefusalCode::ProviderRetired.required(Some(run), "profile_provider_dispatchable")
    );
    if let Some(rule) = &profile.attention {
        rule.validate(run)?;
    }
    profile.admit_edition(run)?;
    if let Some(agents) = &profile.agents {
        // Agent definitions belong to the subagents pack; with it off they would never arm.
        ensure!(
            profile.subagents_enabled(),
            DomainRefusalCode::InvalidPluginComposition.required(Some(run), "subagents_pack_on_for_agents")
        );
        // The registry is the tool catalog: entries naming an unknown tool refuse here too.
        let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
        crate::profile_agents::validate(agents, &catalog)?;
    }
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
    let prev = tx
        .query_row(
            "SELECT rev FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get::<_, String>(0),
        )
        .optional()?;
    ensure!(
        initial_side_models.is_empty() || prev.is_none(),
        DomainRefusalCode::StaleProfileRevision.required(Some(run), "initial_side_models_require_new_run")
    );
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
        .map(|rev| load_revision(tx, run, rev))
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
            tx,
            run,
            source,
            "panel.changed",
            "self_trigger",
            json!({"revision": revision, "cause": "self_trigger", "rule": "panel.changed"}),
        )?;
        config_changed(
            tx,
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
            tx,
            run,
            None,
            scope,
            ConfigField::Profile,
            previous,
            Some(candidate),
        )?;
        let subagents_ended = crate::delegation::waiting_wake(tx, run)?;
        crate::composition::install(
            tx,
            run,
            &revision,
            seq,
            profile.machines.as_deref().unwrap_or_default(),
        )?;
        tx.execute(
            "INSERT INTO profiles VALUES(?,?,?,?)",
            params![run, seq, revision, config],
        )?;
        crate::wakes::policy::configure_agents(tx, run, &profile)?;
        if let Some(after_pause_of) = subagents_ended {
            crate::delegation::wake_under_profile(tx, run, seq, after_pause_of.as_deref())?;
        }
        crate::models::apply_initial_side_models(tx, run, profile.side, initial_side_models)?;
        seq
    };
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

    struct TempJournal {
        dir: std::path::PathBuf,
        db: Connection,
    }

    impl Drop for TempJournal {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn open_test_journal(label: &str, run: &str) -> Result<TempJournal> {
        let dir = std::env::temp_dir().join(format!(
            "profiles-f3-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
        crate::journal::append_test_fact(&tx, run, "run.started", 0, json!({}))?;
        tx.commit()?;
        Ok(TempJournal { dir, db })
    }

    fn profile_with_agents(subagents: Option<&str>, prompt_text: &str, tool: &str, cadence_s: u64) -> Result<Profile> {
        let mut raw = json!({
            "protocol": 1,
            "core": "inkling-2-mini",
            "side": "inkling-2-mini",
            "wake": "decision",
            "advisor": subagents == Some("on"),
            "agents": [{
                "name": "scout",
                "role": "side",
                "enabled": true,
                "prompt": {"inline": {"text": prompt_text}},
                "tools": [tool, "queue_to"],
                "wake": {
                    "cadence": {"every": {"seconds": cadence_s}},
                    "signals": ["user.asked:scout", "grade.recorded"]
                },
                "context": {"items": ["goal"]},
                "grants": {
                    "queue_to": ["core"],
                    "revise_others": false,
                    "workspace_write": false
                }
            }]
        });
        if let Some(switch) = subagents {
            raw["subagents"] = json!(switch);
        }
        Ok(serde_json::from_value(raw)?)
    }

    #[test]
    fn agents_entries_require_subagents_pack_and_reject_unknown_tools() -> Result<()> {
        let run = "profiles-f3-refuse";
        let mut tj = open_test_journal("refuse", run)?;

        let without_pack = profile_with_agents(None, "Watch regressions.", "read_journal", 120)?;
        let err = configure(&mut tj.db, run, without_pack, None)
            .err()
            .context("agents without subagents=on must refuse")?;
        let refusal = err
            .downcast_ref::<crate::fault::Refusal>()
            .context("expected typed fault::Refusal")?;
        assert_eq!(refusal.failed_check, "subagents_pack_on_for_agents");

        let unknown_tool = profile_with_agents(Some("on"), "Watch regressions.", "nonexistent_tool", 120)?;
        let err = configure(&mut tj.db, run, unknown_tool, None)
            .err()
            .context("agents naming an unknown tool must refuse")?;
        let agent_err = err
            .downcast_ref::<crate::profile_agents::AgentRefusal>()
            .context("expected typed AgentRefusal")?;
        assert_eq!(agent_err.code(), "unknown_tool");
        Ok(())
    }

    #[test]
    fn agents_entries_with_prompt_tools_and_wake_persist_seed_and_stage() -> Result<()> {
        use crate::profile_agents::{Cadence, PromptSource, WakeSignal};

        let run = "profiles-f3-apply";
        let mut tj = open_test_journal("apply", run)?;

        let initial = profile_with_agents(Some("on"), "Track held-out drift.", "read_journal", 120)?;
        let receipt = configure(&mut tj.db, run, initial, None)?;
        ensure!(receipt.active, "configured profile must become active");

        let (_rev, stored) = load_active(&tj.db, run)?;
        let stored_agents = stored.agents.context("stored profile must retain agents")?;
        assert_eq!(stored_agents.len(), 1);
        assert_eq!(stored_agents[0].prompt, PromptSource::Inline { text: "Track held-out drift.".into() });
        assert_eq!(stored_agents[0].tools, vec!["read_journal".to_owned(), "queue_to".to_owned()]);
        assert_eq!(stored_agents[0].wake.cadence, Cadence::Every { seconds: 120 });
        assert_eq!(
            stored_agents[0].wake.signals,
            vec![WakeSignal("user.asked:scout".into()), WakeSignal("grade.recorded".into())]
        );

        crate::wakes::policy::seed(&tj.db, run)?;
        let active = crate::profile_agents::store::active(&tj.db, run)?
            .context("seeded agent set must exist")?;
        assert_eq!(active.agents, stored_agents);

        let updated = profile_with_agents(Some("on"), "Check floor variance.", "read_file", 180)?;
        let receipt2 = configure(&mut tj.db, run, updated, Some(&receipt.revision))?;
        ensure!(receipt2.active, "updated profile must become active");
        let working = crate::profile_agents::store::working(&tj.db, run)?;
        assert_eq!(working.agents[0].prompt, PromptSource::Inline { text: "Check floor variance.".into() });
        assert_eq!(working.agents[0].tools, vec!["read_file".to_owned(), "queue_to".to_owned()]);
        assert_eq!(working.agents[0].wake.cadence, Cadence::Every { seconds: 180 });
        Ok(())
    }
}
