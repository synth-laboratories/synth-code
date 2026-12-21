use crate::advice::facts::{ConfigField, ConfigScope, config_changed};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::provider_session::SourceGrant;
use crate::roles::Profile;
use crate::topology::NodePhase;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashSet};

pub(crate) const STANDARD_SERVICE_TIER: &str = "default";
pub(crate) const SIDE_AGENT_ROLES: &[&str] = &["advisor", "manager", "visualizer"];
const CHILDREN: &str = "@children";
const SHOAL_MODELS: &[&str] = &[crate::step_receipt::STEP_MODEL, "ember-1.1"];
pub(crate) const CHATGPT_SUBSCRIPTION_DEFAULT_MODEL: &str = "gpt-6.2-sol";
pub(crate) const CHATGPT_SUBSCRIPTION_MODELS: &[&str] = &[
    "gpt-6.2-sol",
    "gpt-6.3-astra",
    "gpt-6.1-terra",
    "gpt-6-luna",
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "gpt-5-mini",
];
pub(crate) const CHATGPT_SUBSCRIPTION_EFFORTS: &[&str] = &["low", "medium", "high", "xhigh"];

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
    match selected.as_deref() {
        Some("chatgpt-subscription") => Ok("chatgpt-subscription"),
        Some("inkling-2-mini") => Ok("inkling-2-mini"),
        Some(_) => anyhow::bail!("unknown stored provider"),
        None => Ok(fallback),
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
}

/// What a model or effort change did to the role's live selection.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SettingsOutcome {
    /// The role holds no live thread, so the change applied at once.
    NoThread,
}

#[cfg(test)]
pub fn set<'a>(
    db: &mut Connection, run: &str, role: &'a str, provider: Provider,
    model: Option<&'a str>, effort: Option<&str>,
) -> Result<ModelReceipt<'a>> {
    set_target(db, run, role, provider, model, effort, false)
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
        validate(run, role, provider, model)?;
    }
    validate_effort(run, provider, effort)?;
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
    let mut receipt = ModelReceipt {
        role,
        provider,
        model,
        seq: None,
        settings: SettingsOutcome::NoThread,
    };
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
        tx.commit()?;
        return Ok(receipt);
    }
    let seq = write_selection(&tx, run, role, provider_id, model, effort)?;
    tx.commit()?;
    receipt.seq = Some(seq);
    Ok(receipt)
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
        validate(run, "side", provider, &binding.model)?;
        validate_effort(run, provider, binding.effort.as_deref())?;
        write_selection(tx, run, role, provider.id(), Some(&binding.model), binding.effort.as_deref())?;
    }
    Ok(())
}

fn validate_effort(run: &str, provider: Provider, effort: Option<&str>) -> Result<()> {
    if let Some(level) = effort {
        let supported = matches!(provider, Provider::ChatGptSubscription)
            && CHATGPT_SUBSCRIPTION_EFFORTS.contains(&level);
        ensure!(
            supported,
            DomainRefusalCode::InvalidReasoningEffort
                .required(Some(run), "reasoning_effort_supported")
        );
    }
    Ok(())
}

fn validate(run: &str, role: &str, provider: Provider, model: &str) -> Result<()> {
    ensure!(
        supported_model_ids(provider.id(), role).contains(&model),
        DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_supported_for_provider")
    );
    Ok(())
}

fn supported_model_ids(provider: &str, role: &str) -> &'static [&'static str] {
    match (provider, role) {
        ("inkling-2-mini", _) => SHOAL_MODELS,
        ("chatgpt-subscription", _) => CHATGPT_SUBSCRIPTION_MODELS,
        _ => &[],
    }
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
    if matches!(provider, Provider::Inkling | Provider::ChatGptSubscription) {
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
    if provider == "inkling-2-mini" || provider == "chatgpt-subscription" {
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
        "inkling-2-mini" => Ok(Some(crate::step_receipt::STEP_MODEL)),
        "chatgpt-subscription" => Ok(Some(CHATGPT_SUBSCRIPTION_DEFAULT_MODEL)),
        "synth-swarms" => Ok(None),
        _ => anyhow::bail!(
            DomainRefusalCode::UnsupportedModelProvider.required(None, "model_provider_supported")
        ),
    }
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
    supported_by_provider: BTreeMap<&'static str, &'static [&'static str]>,
    supported_model_ids: &'static [&'static str],
    service_tier: Option<String>,
    // Providers with configurable reasoning effort (chatgpt-subscription) carry their
    // active effort (or null when using the model default); others omit the field.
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
        let effort = (provider == "chatgpt-subscription").then_some(resolved.effort);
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
            effort,
            supported_by_provider: BTreeMap::from([
                ("inkling-2-mini", SHOAL_MODELS),
                ("chatgpt-subscription", CHATGPT_SUBSCRIPTION_MODELS),
            ]),
            supported_model_ids: supported_model_ids(provider, &role),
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
mod tests {
    use super::*;
    use crate::profiles;
    use anyhow::Context as _;

    #[test]
    fn snapshot_reports_effort_for_chatgpt_subscription_and_omits_it_for_inkling() -> Result<()> {
        let dir = std::env::temp_dir().join(format!(
            "models-snapshot-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let result = (|| -> Result<()> {
            let mut db = crate::journal::open(&dir)?;
            let run = "models-run";
            {
                let tx = db.transaction()?;
                tx.execute("INSERT INTO runs VALUES(?)", [run])?;
                tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
                crate::journal::append_test_fact(&tx, run, "run.started", 0, serde_json::json!({}))?;
                tx.commit()?;
            }
            let profile_json = serde_json::json!({
                "protocol": 1,
                "core": "chatgpt-subscription",
                "side": "inkling-2-mini",
                "wake": "manual"
            });
            profiles::configure(&mut db, run, serde_json::from_value(profile_json.clone())?, None)?;
            let profile: Profile = serde_json::from_value(profile_json)?;
            set(
                &mut db,
                run,
                "core",
                Provider::ChatGptSubscription,
                Some("gpt-6.2-sol"),
                Some("high"),
            )?;

            let snap = snapshot(&db, run, Some(&profile))?;
            let core = snap
                .targets
                .iter()
                .find(|t| t.role == "core")
                .context("core target missing")?;
            let side = snap
                .targets
                .iter()
                .find(|t| t.role == "side")
                .context("side target missing")?;
            assert_eq!(core.effort, Some(Some("high".to_owned())));
            assert_eq!(side.effort, None);

            let core_json = serde_json::to_value(core)?;
            let side_json = serde_json::to_value(side)?;
            assert_eq!(core_json.get("effort"), Some(&serde_json::json!("high")));
            assert_eq!(side_json.get("effort"), None);
            assert_eq!(core_json["supported_model_ids"], serde_json::json!(CHATGPT_SUBSCRIPTION_MODELS));
            validate(run, "core", Provider::ChatGptSubscription, "gpt-6.3-astra")?;
            assert_eq!(side_json["supported_model_ids"], serde_json::json!(SHOAL_MODELS));
            for role in ["core", CHILDREN, "child", "side", "advisor", "manager", "visualizer"] {
                for model in SHOAL_MODELS {
                    validate(run, role, Provider::Inkling, model)?;
                }
                for model in CHATGPT_SUBSCRIPTION_MODELS {
                    validate(run, role, Provider::ChatGptSubscription, model)?;
                }
                assert!(validate(run, role, Provider::ChatGptSubscription, "unknown").is_err());
            }
            assert!(validate(run, "core", Provider::Inkling, "muse-ember-1.1").is_err());

            let mut shoal_profile = serde_json::to_value(&profile)?;
            shoal_profile["core"] = serde_json::json!("inkling-2-mini");
            let shoal_profile: Profile = serde_json::from_value(shoal_profile)?;
            let shoal_snapshot = snapshot(&db, run, Some(&shoal_profile))?;
            let shoal_core = shoal_snapshot.targets.iter().find(|t| t.role == "core")
                .context("Shoal Core target missing")?;
            assert_eq!(shoal_core.supported_model_ids, &["inkling-2-mini", "ember-1.1"]);
            validate(run, "core", Provider::Inkling, "ember-1.1")?;

            // Clearing explicit effort keeps the field present as null for chatgpt-subscription.
            set(
                &mut db,
                run,
                "core",
                Provider::ChatGptSubscription,
                Some("gpt-6.2-sol"),
                None,
            )?;
            let default_snap = snapshot(&db, run, Some(&profile))?;
            let default_core = default_snap
                .targets
                .iter()
                .find(|t| t.role == "core")
                .context("core target missing")?;
            assert_eq!(default_core.effort, Some(None));
            let default_core_json = serde_json::to_value(default_core)?;
            assert_eq!(default_core_json.get("effort"), Some(&serde_json::Value::Null));

            let mut side_profile = serde_json::to_value(&profile)?;
            side_profile["side"] = serde_json::json!("chatgpt-subscription");
            side_profile["subagents"] = serde_json::json!("on");
            profiles::configure(
                &mut db,
                run,
                serde_json::from_value(side_profile.clone())?,
                None,
            )?;
            let side_profile: Profile = serde_json::from_value(side_profile)?;
            {
                let tx = db.transaction()?;
                crate::wakes::policy::start(&tx, run, 0)?;
                tx.commit()?;
            }
            for (role, effort) in [("manager", "high"), ("visualizer", "low")] {
                set(
                    &mut db,
                    run,
                    role,
                    Provider::ChatGptSubscription,
                    Some("gpt-6.2-sol"),
                    Some(effort),
                )?;
            }
            let snapshot = snapshot(&db, run, Some(&side_profile))?;
            for (role, effort) in [("manager", "high"), ("visualizer", "low")] {
                let mut targets = snapshot.targets.iter().filter(|target| target.role == role);
                let target = targets.next().context("profile agent target missing")?;
                assert_eq!(target.model, "gpt-6.2-sol");
                assert_eq!(
                    target.effort.as_ref().and_then(|level| level.as_deref()),
                    Some(effort),
                );
                assert!(targets.next().is_none());
            }
            Ok(())
        })();
        let _ = std::fs::remove_dir_all(&dir);
        result
    }
}
