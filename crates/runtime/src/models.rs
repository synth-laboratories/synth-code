use crate::advice::facts::{ConfigField, ConfigScope, config_changed};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::provider_session::SourceGrant;
use crate::roles::Profile;
use crate::topology::NodePhase;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

const STANDARD_SERVICE_TIER: &str = "default";

pub const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS model_overrides(
    run TEXT REFERENCES runs, role TEXT, provider TEXT, model TEXT,
    PRIMARY KEY(run,role,provider));
    CREATE TABLE IF NOT EXISTS model_efforts(
    run TEXT, role TEXT, provider TEXT, effort TEXT NOT NULL, PRIMARY KEY(run,role,provider),
    FOREIGN KEY(run,role,provider) REFERENCES model_overrides(run,role,provider) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS model_service_tiers(
    run TEXT REFERENCES runs, role TEXT, provider TEXT, model TEXT, tier TEXT NOT NULL,
    PRIMARY KEY(run,role,provider,model));";

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
pub enum Provider {
    /// Legacy reader: a profile or receipt recorded before the retired
    /// provider was removed. History stays readable; nothing dispatches it.
    #[serde(rename = "codex")]
    Retired,
    #[serde(rename = "inkling-2-mini")]
    Inkling,
}

impl Provider {
    pub const fn is_retired(self) -> bool {
        matches!(self, Self::Retired)
    }

    pub fn id(self) -> &'static str {
        match self {
            Self::Retired => "codex",
            Self::Inkling => "inkling-2-mini",
        }
    }
}

impl Profile {
    pub fn assignment(
        &self,
        db: &Connection,
        run: &str,
        role: &str,
    ) -> Result<(&'static str, String)> {
        match role {
            "swarm-dispatch" => Ok(("synth-swarms", String::new())),
            "core" => Ok((self.core.id(), String::new())),
            "side" => Ok((self.side.id(), String::new())),
            _ => crate::topology::assignment(db, run, role, self.core.id(), self.side.id()),
        }
    }
}

#[derive(Serialize)]
pub(crate) struct ModelReceipt<'a> {
    role: &'a str,
    provider: Provider,
    model: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    seq: Option<i64>,
    settings: SettingsOutcome,
}

/// What a model or effort change did to the role's live selection.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SettingsOutcome {
    /// The role holds no live thread, so the change applied at once.
    NoThread,
}

pub fn set<'a>(
    db: &mut Connection,
    run: &str,
    role: &'a str,
    provider: Provider,
    model: Option<&'a str>,
    effort: Option<&str>,
) -> Result<ModelReceipt<'a>> {
    ensure!(
        identifier(role) && role != "swarm-dispatch",
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    ensure!(
        !provider.is_retired(),
        DomainRefusalCode::ProviderRetired.required(Some(run), "model_provider_dispatchable")
    );
    if let Some(model) = model {
        validate(run, provider, model)?;
    }
    // No dispatchable provider exposes a reasoning effort.
    ensure!(
        effort.is_none(),
        DomainRefusalCode::InvalidReasoningEffort.required(Some(run), "reasoning_effort_supported")
    );
    let tx = db.transaction()?;
    let raw: String = tx
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::ModelProfileRequired.required(Some(run), "active_profile_exists")
        })?;
    let profile: Profile = crate::role_migration::profile(&raw)?;
    let (active_provider, _) = profile.assignment(&tx, run, role)?;
    let provider_id = provider.id();
    ensure!(
        provider_id == active_provider,
        DomainRefusalCode::ModelProviderMismatch.required(Some(run), "provider_matches_role")
    );

    let previous = explicit(&tx, run, role, provider_id)?;
    let previous_effort = reasoning_effort(&tx, run, role, provider_id)?;
    let mut receipt = ModelReceipt {
        role,
        provider,
        model,
        seq: None,
        settings: SettingsOutcome::NoThread,
    };
    crate::settings_boundary::clear(&tx, run, role)?;
    if previous.as_deref() == model && previous_effort.as_deref() == effort {
        tx.commit()?;
        return Ok(receipt);
    }
    let seq = write_selection(&tx, run, role, provider_id, model, effort)?;
    tx.commit()?;
    receipt.seq = Some(seq);
    Ok(receipt)
}

/// Make `model` and `effort` the role's live selection and journal the change.
pub(crate) fn write_selection(
    tx: &rusqlite::Transaction<'_>,
    run: &str,
    role: &str,
    provider_id: &str,
    model: Option<&str>,
    effort: Option<&str>,
) -> Result<i64> {
    let profile_seq: i64 = tx
        .query_row(
            "SELECT seq FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::ModelProfileRequired.required(Some(run), "active_profile_exists")
        })?;
    let previous = explicit(tx, run, role, provider_id)?;
    let previous_effort = reasoning_effort(tx, run, role, provider_id)?;
    match model {
        Some(model) => {
            tx.execute(
                "INSERT INTO model_overrides VALUES(?,?,?,?)
                 ON CONFLICT(run,role,provider) DO UPDATE SET model=excluded.model",
                params![run, role, provider_id, model],
            )?;
        }
        None => {
            tx.execute(
                "DELETE FROM model_overrides WHERE run=? AND role=? AND provider=?",
                params![run, role, provider_id],
            )?;
        }
    }
    tx.execute(
        "DELETE FROM model_efforts WHERE run=? AND role=? AND provider=?",
        params![run, role, provider_id],
    )?;
    if let Some(level) = effort {
        tx.execute(
            "INSERT INTO model_efforts VALUES(?,?,?,?)",
            params![run, role, provider_id, level],
        )?;
    }
    #[derive(Serialize)]
    struct ModelSelection<'a> {
        model: Option<&'a str>,
        effort: Option<&'a str>,
    }
    config_changed(
        tx,
        run,
        Some(profile_seq),
        ConfigScope::Role {
            role,
            provider: provider_id,
            model: None,
        },
        ConfigField::Model,
        ModelSelection {
            model: previous.as_deref(),
            effort: previous_effort.as_deref(),
        },
        ModelSelection { model, effort },
    )
}

fn validate(run: &str, provider: Provider, model: &str) -> Result<()> {
    let valid = match provider {
        Provider::Retired => false,
        Provider::Inkling => model == "inkling-2-mini",
    };
    ensure!(
        valid,
        DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_supported_for_provider")
    );
    Ok(())
}

fn explicit(db: &Connection, run: &str, role: &str, provider: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT model FROM model_overrides WHERE run=? AND role=? AND provider=?",
            params![run, role, provider],
            |row| row.get(0),
        )
        .optional()?)
}

pub fn reasoning_effort(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT effort FROM model_efforts WHERE run=? AND role=? AND provider=?",
            params![run, role, provider],
            |row| row.get(0),
        )
        .optional()?)
}

#[derive(Serialize)]
pub(crate) struct ServiceTierReceipt<'a> {
    role: &'a str,
    provider: Provider,
    model: &'a str,
    service_tier: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    seq: Option<i64>,
}

pub fn set_service_tier<'a>(
    db: &mut Connection,
    run: &str,
    role: &'a str,
    provider: Provider,
    model: &'a str,
    tier: &'a str,
) -> Result<ServiceTierReceipt<'a>> {
    ensure!(
        identifier(role) && role != "swarm-dispatch",
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    ensure!(
        identifier(tier),
        DomainRefusalCode::InvalidServiceTier.required(Some(run), "service_tier_identifier")
    );
    if matches!(provider, Provider::Inkling) {
        ensure!(
            tier == STANDARD_SERVICE_TIER,
            DomainRefusalCode::UnsupportedServiceTier.required(Some(run), "service_tier_supported")
        );
    }
    let tx = db.transaction()?;
    let (_, profile) = crate::profiles::load_active(&tx, run)?;
    let (active_provider, _) = profile.assignment(&tx, run, role)?;
    let provider_id = provider.id();
    ensure!(
        active_provider == provider_id
            && selected(&tx, run, role, provider_id)?.as_deref() == Some(model),
        DomainRefusalCode::ServiceTierModelChanged.required(Some(run), "provider_and_model_match")
    );
    let mut receipt = ServiceTierReceipt {
        role,
        provider,
        model,
        service_tier: tier,
        seq: None,
    };
    let previous = service_tier(&tx, run, role, provider_id, Some(model))?;
    if previous.as_deref() == Some(tier) {
        return Ok(receipt);
    }
    tx.execute(
        "INSERT INTO model_service_tiers VALUES(?,?,?,?,?)
         ON CONFLICT(run,role,provider,model) DO UPDATE SET tier=excluded.tier",
        params![run, role, provider_id, model, tier],
    )?;
    let seq = config_changed(
        &tx,
        run,
        None,
        ConfigScope::Role {
            role,
            provider: provider_id,
            model: Some(model),
        },
        ConfigField::ServiceTier,
        previous.as_deref(),
        Some(tier),
    )?;
    tx.commit()?;
    receipt.seq = Some(seq);
    Ok(receipt)
}

pub fn service_tier(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
    model: Option<&str>,
) -> Result<Option<String>> {
    if provider == "inkling-2-mini" {
        return Ok(Some(STANDARD_SERVICE_TIER.to_owned()));
    }
    Ok(db.query_row(
        "SELECT tier FROM model_service_tiers WHERE run=? AND role=? AND provider=? AND model=?",
        params![run, role, provider, model],
        |row| row.get(0),
    ).optional()?)
}

fn default_model(provider: &str) -> Result<Option<&'static str>> {
    match provider {
        "inkling-2-mini" => Ok(Some("inkling-2-mini")),
        "synth-swarms" => Ok(None),
        _ => anyhow::bail!(
            DomainRefusalCode::UnsupportedModelProvider.required(None, "model_provider_supported")
        ),
    }
}

pub fn selected(db: &Connection, run: &str, role: &str, provider: &str) -> Result<Option<String>> {
    let Some(default) = default_model(provider)? else {
        return Ok(None);
    };
    Ok(Some(
        explicit(db, run, role, provider)?.unwrap_or_else(|| default.to_owned()),
    ))
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ThreadBinding {
    Fresh,
    Resume,
    ToolPolicyChanged,
    /// The role's context crossed the compaction trigger at this reservation.
    Compacted,
}

/// No dispatchable provider keeps a provider-side thread: every reservation
/// starts fresh and carries engine-owned context. The binding stays typed so
/// legacy receipts that recorded one still decode.
pub fn bind_thread(
    _db: &Connection,
    _run: &str,
    _role: &str,
    _provider: &str,
    _model: Option<&str>,
    _agent_tools: bool,
    _active_sources: &[SourceGrant],
) -> Result<(Option<String>, Option<ThreadBinding>)> {
    Ok((None, None))
}

#[cfg(test)]
pub fn thread(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
    model: Option<&str>,
) -> Result<Option<String>> {
    bind_thread(db, run, role, provider, model, false, &[]).map(|(thread, _)| thread)
}

#[derive(Serialize)]
pub(crate) struct ModelOverride {
    provider: &'static str,
    model: String,
}

#[derive(Serialize)]
pub(crate) struct ModelTarget {
    role: String,
    provider: &'static str,
    model: String,
    service_tier: Option<String>,
    // No dispatchable provider exposes a reasoning effort; legacy snapshots
    // may carry one, so the field stays optional.
    #[serde(skip_serializing_if = "Option::is_none")]
    effort: Option<Option<String>>,
}

#[derive(Default)]
pub struct ModelSnapshot {
    pub(crate) overrides: BTreeMap<String, ModelOverride>,
    pub(crate) targets: Vec<ModelTarget>,
}

pub fn snapshot(db: &Connection, run: &str, profile: Option<&Profile>) -> Result<ModelSnapshot> {
    let mut snapshot = ModelSnapshot::default();
    let Some(profile) = profile else {
        return Ok(snapshot);
    };
    let mut query = db.prepare(
        "SELECT id FROM nodes WHERE run=? AND state=?
         AND json_extract(input,'$[1]') IN ('core','side_agent','subagent','swarm','workflow','worker') ORDER BY opened",
    )?;
    let mut roles = vec!["core".to_owned(), "side".to_owned()];
    for row in query.query_map(params![run, NodePhase::Open.as_str()], |row| {
        row.get::<_, String>(0)
    })? {
        roles.push(row?);
    }
    for role in roles {
        let (provider, _) = profile.assignment(db, run, &role)?;
        let override_model = explicit(db, run, &role, provider)?;
        let model = override_model
            .as_deref()
            .or(default_model(provider)?)
            .ok_or_else(|| {
                DomainRefusalCode::ModelTargetProviderRequired
                    .required(Some(run), "model_target_exists")
            })?;
        snapshot.targets.push(ModelTarget {
            service_tier: service_tier(db, run, &role, provider, Some(model))?,
            effort: None,
            role: role.clone(),
            provider,
            model: model.to_owned(),
        });
        if let Some(model) = override_model {
            snapshot
                .overrides
                .insert(role, ModelOverride { provider, model });
        }
    }
    Ok(snapshot)
}
