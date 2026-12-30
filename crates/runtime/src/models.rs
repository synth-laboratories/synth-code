use crate::advice::facts::{ConfigField, ConfigScope, config_changed};
use crate::domain_refusal::DomainRefusalCode;
use crate::effort_policy::{self, PendingEffort, SettingsOutcome, Target};
use crate::journal::identifier;
use crate::model_catalog::{CatalogOrigin, ExecutionMode, ReasoningEffort};
use crate::model_lists::{self, validate_effort};
use crate::model_routes;
use crate::provider_session::SourceGrant;
use crate::roles::Profile;
use crate::topology::NodePhase;
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashSet};

pub(crate) const STANDARD_SERVICE_TIER: &str = "default";
pub(crate) const SIDE_AGENT_ROLES: &[&str] = &["advisor", "manager", "visualizer"];
const CHILDREN: &str = "@children";

pub const SCHEMA: &str = "CREATE TABLE IF NOT EXISTS role_providers(
    run TEXT REFERENCES runs, role TEXT NOT NULL, provider TEXT NOT NULL,
    PRIMARY KEY(run,role));
    CREATE TABLE IF NOT EXISTS model_overrides(
    run TEXT REFERENCES runs, role TEXT, provider TEXT, model TEXT,
    PRIMARY KEY(run,role,provider));
    CREATE TABLE IF NOT EXISTS model_efforts(
    run TEXT, role TEXT, provider TEXT, effort TEXT NOT NULL, PRIMARY KEY(run,role,provider),
    FOREIGN KEY(run,role,provider) REFERENCES model_overrides(run,role,provider) ON DELETE CASCADE);
    CREATE TABLE IF NOT EXISTS model_service_tiers(
    run TEXT REFERENCES runs, role TEXT, provider TEXT, model TEXT, tier TEXT NOT NULL,
    PRIMARY KEY(run,role,provider,model));";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub enum Provider {
    /// Legacy reader: a profile or receipt recorded before the retired
    /// provider was removed. History stays readable; nothing dispatches it.
    #[serde(rename = "codex")]
    Retired,
    #[serde(rename = "inkling-2-mini")]
    Inkling,
    #[serde(rename = "chatgpt-subscription")]
    ChatGptSubscription,
    #[serde(rename = "morph-subscription")]
    MorphSubscription,
    #[serde(rename = "reflection-subscription")]
    ReflectionSubscription,
    /// A model that runs on this machine. Its steps go to a loopback address only.
    #[serde(rename = "on-device")]
    OnDevice,
}

impl Provider {
    pub const fn is_retired(self) -> bool {
        matches!(self, Self::Retired)
    }

    pub fn id(self) -> &'static str {
        match self {
            Self::Retired => "codex",
            Self::Inkling => "inkling-2-mini",
            Self::ChatGptSubscription => "chatgpt-subscription",
            Self::MorphSubscription => "morph-subscription",
            Self::ReflectionSubscription => "reflection-subscription",
            Self::OnDevice => "on-device",
        }
    }
}

/// Target scope for a typed side-agent model binding (`synth.side-model-bindings.v1`).
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum SideModelScope {
    AllSideAgents,
    Role { name: String },
}

/// An explicit choice for Core on the first profile only. Never changes provider.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InitialCoreModel {
    pub(crate) provider: Provider,
    pub(crate) model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) effort: Option<String>,
}

/// Persistent or runtime side-agent model choice shared across dispatch, roster, and status.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct SideModelBinding {
    pub(crate) scope: SideModelScope,
    pub(crate) provider: Provider,
    pub(crate) model: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) effort: Option<String>,
}

/// Effective `(model, effort)` selection produced by the single authoritative resolver.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ResolvedModelBinding {
    pub(crate) model: Option<String>,
    pub(crate) effort: Option<String>,
    pub(crate) scope: Option<SideModelScope>,
}

fn inherits_side_binding(db: &Connection, run: &str, role: &str) -> Result<bool> {
    if matches!(role, "core" | "side" | "swarm-dispatch") {
        return Ok(false);
    }
    if SIDE_AGENT_ROLES.contains(&role) {
        return Ok(true);
    }
    Ok(crate::profile_agents::store::active(db, run)?.is_some_and(|set| {
        set.agents
            .iter()
            .any(|agent| agent.enabled && agent.role == crate::profile_agents::RoleClass::Side && agent.name == role)
    }))
}

fn child(db: &Connection, run: &str, role: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM nodes WHERE run=? AND id=? AND json_extract(input,'$[1]')='subagent')",
        params![run, role], |row| row.get(0),
    )?)
}

fn provider_choice(db: &Connection, run: &str, role: &str, fallback: &'static str) -> Result<&'static str> {
    let selected: Option<String> = db.query_row(
        "SELECT provider FROM role_providers WHERE run=? AND role=?",
        params![run, role], |row| row.get(0),
    ).optional()?;
    let Some(selected) = selected else { return Ok(fallback) };
    model_routes::provider(&selected).map(model_routes::ProviderRoutes::id).context("unknown stored provider")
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
            // SYN-6423: an enabled agent of the applied agent set (profile data) is a side
            // role; its woken inputs run on the side provider without a delegated node.
            _ if crate::profile_agents::store::active(db, run)?.is_some_and(|set| {
                set.agents.iter().any(|agent| agent.enabled && agent.name == role)
            }) =>
            {
                Ok((provider_choice(db, run, role, self.side.id())?, String::new()))
            }
            _ => {
                let (base, goal) = crate::topology::assignment(db, run, role, self.core.id(), self.side.id())?;
                let base = if child(db, run, role)? {
                    provider_choice(db, run, CHILDREN, self.core.id())?
                } else { base };
                Ok((provider_choice(db, run, role, base)?, goal))
            }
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
    #[serde(skip_serializing_if = "Option::is_none")]
    effort: Option<ReasoningEffort>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pending_effort: Option<PendingEffort>,
}

#[cfg(test)]
pub fn set<'a>(
    db: &mut Connection, run: &str, role: &'a str, provider: Provider,
    model: Option<&'a str>, effort: Option<&str>,
) -> Result<ModelReceipt<'a>> {
    set_target(db, run, role, provider, model, effort, false)
}

/// Refuse a mode the target route does not carry, before anything is stored.
pub(crate) fn admit_mode(run: &str, provider: Provider, model: Option<&str>, mode: ExecutionMode) -> Result<()> {
    if mode == ExecutionMode::Standard {
        return Ok(());
    }
    let model = match model {
        Some(model) => Some(model),
        None => default_model(provider.id())?,
    };
    let model = model.ok_or_else(|| {
        DomainRefusalCode::ModelTargetProviderRequired.required(Some(run), "model_target_exists")
    })?;
    crate::model_catalog::admit_execution_mode(run, provider.id(), model, mode)
}

pub fn set_target<'a>(
    db: &mut Connection,
    run: &str,
    role: &'a str,
    provider: Provider,
    model: Option<&'a str>,
    effort: Option<&str>,
    bind_provider: bool,
) -> Result<ModelReceipt<'a>> {
    ensure!(
        (identifier(role) || role == CHILDREN) && role != "swarm-dispatch",
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    ensure!(
        !provider.is_retired(),
        DomainRefusalCode::ProviderRetired.required(Some(run), "model_provider_dispatchable")
    );
    if let Some(model) = model {
        validate(db, run, provider, model)?;
    }
    if let Some(target) = model.map_or_else(|| default_model(provider.id()), |model| Ok(Some(model)))? {
        validate_effort(db, run, provider.id(), target, effort)?;
    }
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
    let active_provider = if role == CHILDREN {
        provider_choice(&tx, run, role, profile.core.id())?
    } else {
        profile.assignment(&tx, run, role)?.0
    };
    let provider_id = provider.id();
    let independent = bind_provider && (role == CHILDREN || SIDE_AGENT_ROLES.contains(&role)
        || child(&tx, run, role)?);
    ensure!(
        independent || provider_id == active_provider,
        DomainRefusalCode::ModelProviderMismatch.required(Some(run), "provider_matches_role")
    );

    let previous = explicit(&tx, run, role, provider_id)?;
    let previous_effort = explicit_effort(&tx, run, role, provider_id)?;
    crate::settings_boundary::clear(&tx, run, role)?;
    if independent {
        if model.is_some() {
            tx.execute("INSERT INTO role_providers VALUES(?,?,?) ON CONFLICT(run,role)
                DO UPDATE SET provider=excluded.provider", params![run, role, provider_id])?;
        } else {
            ensure!(active_provider == provider_id, "provider changed before reset");
            tx.execute("DELETE FROM role_providers WHERE run=? AND role=?", params![run, role])?;
        }
        tx.execute("DELETE FROM model_efforts WHERE run=? AND role=? AND provider<>?",
            params![run, role, provider_id])?;
        tx.execute("DELETE FROM model_overrides WHERE run=? AND role=? AND provider<>?",
            params![run, role, provider_id])?;
    }
    if !independent && previous.as_deref() == model && previous_effort.as_deref() == effort {
        ensure_core_model_eligible(&tx, run, role, provider_id, model)?;
        let receipt = receipt(&tx, run, role, provider, model, None)?;
        tx.commit()?;
        return Ok(receipt);
    }
    let seq = write_selection(&tx, run, role, provider_id, model, effort)?;
    let receipt = receipt(&tx, run, role, provider, model, Some(seq))?;
    tx.commit()?;
    Ok(receipt)
}

fn receipt<'a>(
    db: &Connection, run: &str, role: &'a str, provider: Provider, model: Option<&'a str>, seq: Option<i64>,
) -> Result<ModelReceipt<'a>> {
    let settings = selection_outcome(db, run, role, provider.id())?;
    let view = effort_view(db, run, role, provider.id())?;
    Ok(ModelReceipt {
        role, provider, model, seq, settings,
        effort: view.map(|view| view.in_use),
        pending_effort: view.and_then(|view| view.pending),
    })
}

/// The effort a client shows for the role. `None` when the route offers none.
fn effort_view(db: &Connection, run: &str, role: &str, provider: &str) -> Result<Option<effort_policy::EffortView>> {
    let binding = resolve_binding(db, run, role, provider)?;
    let Some(model) = binding.model.as_deref() else { return Ok(None) };
    effort_policy::view(db, Target { run, role, provider, model }, binding.effort.as_deref())
}

/// What the role's stored selection does to its live context.
pub(crate) fn selection_outcome(db: &Connection, run: &str, role: &str, provider: &str) -> Result<SettingsOutcome> {
    if model_routes::provider(provider).is_none() {
        return Ok(SettingsOutcome::NoThread);
    }
    let binding = resolve_binding(db, run, role, provider)?;
    let Some(model) = binding.model.as_deref() else { return Ok(SettingsOutcome::NoThread) };
    effort_policy::outcome(db, Target { run, role, provider, model }, binding.effort.as_deref())
}

/// Force the role's held effort into its next turn. `None` when nothing is held.
pub(crate) fn apply_held_effort(tx: &rusqlite::Transaction<'_>, run: &str, role: &str) -> Result<Option<i64>> {
    let (_, profile) = crate::profiles::load_active(tx, run)?;
    let provider = profile.assignment(tx, run, role)?.0;
    let binding = resolve_binding(tx, run, role, provider)?;
    let Some(model) = binding.model.as_deref() else { return Ok(None) };
    effort_policy::apply_now(tx, Target { run, role, provider, model }, binding.effort.as_deref())
}

fn ensure_core_model_eligible(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
    model: Option<&str>,
) -> Result<()> {
    if role != "core" {
        return Ok(());
    }
    let effective_model = match model {
        Some(model) => Some(model),
        // A historical reset can drain retired settings without selecting a live route.
        None if provider == Provider::Retired.id() => None,
        None => default_model(provider)?,
    };
    if let Some(model) = effective_model
        && let Some(refusal) = crate::model_catalog::core_refusal(db, run, provider, model)?
    {
        return Err(refusal.into());
    }
    Ok(())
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
    ensure_core_model_eligible(tx, run, role, provider_id, model)?;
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
    let previous_effort = explicit_effort(tx, run, role, provider_id)?;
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
    let seq = config_changed(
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
    )?;
    // A registered provider outside the route list has no verified effort to hold.
    if model_routes::provider(provider_id).is_some()
        && let Some(model) = resolve_binding(tx, run, role, provider_id)?.model
    {
        effort_policy::record_held(tx, Target { run, role, provider: provider_id, model: &model }, seq, effort)?;
    }
    Ok(seq)
}

/// Give the new run `into` the models, efforts and tiers a person chose in `source`.
pub(crate) fn copy_choices(tx: &rusqlite::Transaction<'_>, source: &str, into: &str) -> Result<()> {
    for sql in [
        "INSERT OR REPLACE INTO role_providers SELECT ?2,role,provider FROM role_providers WHERE run=?1",
        "INSERT OR REPLACE INTO model_overrides SELECT ?2,role,provider,model FROM model_overrides WHERE run=?1",
        "INSERT OR REPLACE INTO model_efforts SELECT ?2,role,provider,effort FROM model_efforts WHERE run=?1",
        "INSERT OR REPLACE INTO model_service_tiers SELECT ?2,role,provider,model,tier FROM model_service_tiers WHERE run=?1",
    ] {
        tx.execute(sql, params![source, into])?;
    }
    Ok(())
}

pub(crate) fn apply_initial_side_models(
    tx: &rusqlite::Transaction<'_>,
    run: &str,
    provider: Provider,
    bindings: &[SideModelBinding],
) -> Result<()> {
    let mut seen = HashSet::new();
    for binding in bindings {
        let role = match &binding.scope {
            SideModelScope::AllSideAgents => "side",
            SideModelScope::Role { name } if SIDE_AGENT_ROLES.contains(&name.as_str()) => name,
            SideModelScope::Role { .. } => {
                return Err(DomainRefusalCode::InvalidModelRole
                    .required(Some(run), "initial_side_model_role_supported")
                    .into());
            }
        };
        ensure!(
            seen.insert(role),
            DomainRefusalCode::InvalidModelRole.required(Some(run), "initial_side_model_role_unique")
        );
        ensure!(
            binding.provider == provider,
            DomainRefusalCode::ModelProviderMismatch.required(Some(run), "provider_matches_role")
        );
        validate(tx, run, provider, &binding.model)?;
        validate_effort(tx, run, provider.id(), &binding.model, binding.effort.as_deref())?;
        write_selection(tx, run, role, provider.id(), Some(&binding.model), binding.effort.as_deref())?;
    }
    Ok(())
}

/// Validate a saved Core choice against this project's catalogue before committing the new thread.
pub(crate) fn continue_core(
    tx: &rusqlite::Transaction<'_>, run: &str, provider: Provider, model: &str, effort: Option<&str>,
) -> Result<()> {
    validate(tx, run, provider, model)?;
    validate_effort(tx, run, provider.id(), model, effort)?;
    write_selection(tx, run, "core", provider.id(), Some(model), effort)?;
    // New ChatGPT subagents use Core's first model and effort. Keep later choices independent.
    if provider == Provider::ChatGptSubscription
        && provider_choice(tx, run, CHILDREN, provider.id())? == provider.id()
        && explicit(tx, run, CHILDREN, provider.id())?.is_none()
    {
        write_selection(tx, run, CHILDREN, provider.id(), Some(model), effort)?;
    }
    Ok(())
}

/// Refuse a model the account lost, or one neither the built-in nor the account's list offers.
fn validate(db: &Connection, run: &str, provider: Provider, model: &str) -> Result<()> {
    if let Some(refusal) = crate::model_catalog::core_refusal(db, run, provider.id(), model)? {
        return Err(refusal.into());
    }
    ensure!(
        model_lists::selectable_ids(db, run, provider.id())?.iter().any(|id| id == model),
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

fn explicit_effort(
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

/// Resolve `(model, effort)` through one precedence chain: explicit role override,
/// then the shared `side` (`AllSideAgents`) binding for side roles, then the provider default.
/// Effort stays attached to the winning override so a role override never inherits `side`'s effort.
pub(crate) fn resolve_binding(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
) -> Result<ResolvedModelBinding> {
    let Some(default) = default_model(provider)? else {
        return Ok(ResolvedModelBinding {
            model: None,
            effort: None,
            scope: None,
        });
    };
    if let Some(model) = explicit(db, run, role, provider)? {
        let scope = if role == "side" {
            SideModelScope::AllSideAgents
        } else {
            SideModelScope::Role {
                name: role.to_owned(),
            }
        };
        return Ok(ResolvedModelBinding {
            model: Some(model),
            effort: explicit_effort(db, run, role, provider)?,
            scope: Some(scope),
        });
    }
    if role != CHILDREN && !matches!(role, "core" | "side") && child(db, run, role)?
        && let Some(model) = explicit(db, run, CHILDREN, provider)?
    {
        return Ok(ResolvedModelBinding {
            model: Some(model),
            effort: explicit_effort(db, run, CHILDREN, provider)?,
            scope: None,
        });
    }
    if inherits_side_binding(db, run, role)?
        && let Some(model) = explicit(db, run, "side", provider)?
    {
        return Ok(ResolvedModelBinding {
            model: Some(model),
            effort: explicit_effort(db, run, "side", provider)?,
            scope: Some(SideModelScope::AllSideAgents),
        });
    }
    Ok(ResolvedModelBinding {
        model: Some(default.to_owned()),
        effort: None,
        scope: None,
    })
}

#[cfg(test)]
pub fn reasoning_effort(
    db: &Connection,
    run: &str,
    role: &str,
    provider: &str,
) -> Result<Option<String>> {
    Ok(resolve_binding(db, run, role, provider)?.effort)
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
        (identifier(role) || role == CHILDREN) && role != "swarm-dispatch",
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    ensure!(
        identifier(tier),
        DomainRefusalCode::InvalidServiceTier.required(Some(run), "service_tier_identifier")
    );
    if model_routes::provider(provider.id()).is_some() {
        ensure!(
            tier == STANDARD_SERVICE_TIER,
            DomainRefusalCode::UnsupportedServiceTier.required(Some(run), "service_tier_supported")
        );
    }
    let tx = db.transaction()?;
    let (_, profile) = crate::profiles::load_active(&tx, run)?;
    let active_provider = if role == CHILDREN {
        provider_choice(&tx, run, role, profile.core.id())?
    } else {
        profile.assignment(&tx, run, role)?.0
    };
    let provider_id = provider.id();
    ensure!(
        active_provider == provider_id
            && selected(&tx, run, role, provider_id)?.as_deref() == Some(model),
        DomainRefusalCode::ServiceTierModelChanged.required(Some(run), "provider_and_model_match")
    );
    ensure_core_model_eligible(&tx, run, role, provider_id, Some(model))?;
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
    if model_routes::provider(provider).is_some() {
        return Ok(Some(STANDARD_SERVICE_TIER.to_owned()));
    }
    Ok(db.query_row(
        "SELECT tier FROM model_service_tiers WHERE run=? AND role=? AND provider=? AND model=?",
        params![run, role, provider, model],
        |row| row.get(0),
    ).optional()?)
}

fn default_model(provider: &str) -> Result<Option<&'static str>> {
    if provider == "synth-swarms" {
        return Ok(None);
    }
    let routes = model_routes::provider(provider).ok_or_else(|| {
        DomainRefusalCode::UnsupportedModelProvider.required(None, "model_provider_supported")
    })?;
    Ok(Some(routes.default_model()))
}

pub fn selected(db: &Connection, run: &str, role: &str, provider: &str) -> Result<Option<String>> {
    Ok(resolve_binding(db, run, role, provider)?.model)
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
    #[serde(skip_serializing_if = "Option::is_none")]
    dispatch_refusal: Option<&'static str>,
    role: String,
    provider: &'static str,
    model: String,
    supported_by_provider: BTreeMap<&'static str, Vec<String>>,
    supported_model_ids: Vec<String>,
    /// Where `supported_model_ids` came from.
    catalog_origin: CatalogOrigin,
    service_tier: Option<String>,
    /// The effort in use. Absent when the provider's effort control is not offered.
    #[serde(skip_serializing_if = "Option::is_none")]
    effort: Option<ReasoningEffort>,
    /// A chosen effort the role does not use yet, and what it waits for.
    #[serde(skip_serializing_if = "Option::is_none")]
    pending_effort: Option<PendingEffort>,
}

impl ModelTarget {
    /// Its provider and model.
    pub(crate) fn route(&self) -> (&'static str, &str) {
        (self.provider, &self.model)
    }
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
    let mut roles = vec!["core".to_owned(), "side".to_owned(), CHILDREN.to_owned()];
    if let Some(set) = crate::profile_agents::store::active(db, run)? {
        roles.extend(set.agents.into_iter().filter_map(|agent| {
            (agent.enabled && agent.role == crate::profile_agents::RoleClass::Side)
                .then_some(agent.name)
        }));
    }
    for row in query.query_map(params![run, NodePhase::Open.as_str()], |row| {
        row.get::<_, String>(0)
    })? {
        roles.push(row?);
    }
    let offered: BTreeMap<&'static str, Vec<String>> = model_routes::providers()
        .map(|(id, _)| Ok((id, model_lists::selectable_ids(db, run, id)?)))
        .collect::<Result<_>>()?;
    let mut seen = std::collections::HashSet::new();
    for role in roles.into_iter().filter(|role| seen.insert(role.clone())) {
        let provider = if role == CHILDREN {
            provider_choice(db, run, CHILDREN, profile.core.id())?
        } else { profile.assignment(db, run, &role)?.0 };
        let override_model = explicit(db, run, &role, provider)?;
        let resolved = resolve_binding(db, run, &role, provider)?;
        let model = resolved.model.ok_or_else(|| {
            DomainRefusalCode::ModelTargetProviderRequired
                .required(Some(run), "model_target_exists")
        })?;
        let effort = effort_view(db, run, &role, provider)?;
        let dispatch_refusal = if role == "core" {
            crate::model_catalog::core_refusal(db, run, provider, &model)?
                .map(|refusal| refusal.failed_check)
                .or_else(|| crate::core_eligibility::projected_refusal(provider, &model))
        } else {
            None
        };
        snapshot.targets.push(ModelTarget {
            dispatch_refusal,
            service_tier: service_tier(db, run, &role, provider, Some(&model))?,
            effort: effort.map(|effort| effort.in_use),
            pending_effort: effort.and_then(|effort| effort.pending),
            supported_by_provider: offered.clone(),
            supported_model_ids: offered.get(provider).cloned().unwrap_or_default(),
            catalog_origin: model_lists::view(db, run, provider)?.origin,
            role: role.clone(),
            provider,
            model,
        });
        if let Some(model) = override_model {
            snapshot
                .overrides
                .insert(role, ModelOverride { provider, model });
        }
    }
    Ok(snapshot)
}

pub(crate) use crate::model_catalog::{catalog_inspect, catalog_list, catalog_select};

#[cfg(test)]
#[path = "models_tests.rs"]
mod tests;
