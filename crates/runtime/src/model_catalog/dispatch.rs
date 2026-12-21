//! Journal-backed handlers for `model/list`, `model/inspect`, and `model/select`
//! (SUB-611 / SUB-628 / SUB-631 / SUB-632).

use super::{
    AuthoritySource, AvailabilityReason, CatalogContractError, CatalogContractErrorCode,
    CatalogFreshness, CatalogOrigin, DynamicCatalogRecord, ExecutionMode,
    MODEL_CATALOG_SCHEMA_VERSION, ModelCatalogEntry, ModelInspectRequest, ModelInspectResponse,
    ModelLifecycle, ModelListRequest, ModelListResponse, ModelSelectRequest, ModelSelectResponse,
    ReasoningEffort, RouteRuntimeAffordances, SelectionApplyTiming, ServiceTier, SupportState,
    bundled_documented_entries, default_route_affordances, paginate_entries,
    resolve_selection_apply_timing,
};
use crate::advice::facts::{ConfigField, ConfigScope, config_changed};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::models::{STANDARD_SERVICE_TIER, selected, write_selection};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeMap;

const DYNAMIC_CATALOG_SCHEMA: &str = "CREATE TABLE IF NOT EXISTS model_catalog_dynamic(
    run TEXT NOT NULL REFERENCES runs,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    record_json TEXT NOT NULL,
    PRIMARY KEY(run, provider_id, model_id));";

const RETIRED_PROVIDER_ID: &str = "codex";
const BUILTIN_PROVIDERS: [&str; 2] = ["inkling-2-mini", "chatgpt-subscription"];

/// Optional execution-mode and thread-state overrides for `catalog_select_with_options`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct CatalogSelectOptions {
    pub(crate) execution_mode: ExecutionMode,
    pub(crate) active_thread_override: Option<bool>,
}

fn ensure_dynamic_table(db: &Connection) -> Result<()> {
    db.execute_batch(DYNAMIC_CATALOG_SCHEMA)?;
    Ok(())
}

pub(super) fn dynamic_table_exists(db: &Connection) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_catalog_dynamic')",
        [],
        |row| row.get(0),
    )?)
}

/// Register live/dynamic catalog records for `run` so non-builtin providers, tiers,
/// and runtime affordances resolve fail-closed alongside bundled documented models.
#[allow(dead_code)]
pub(crate) fn register_dynamic_entries(
    db: &mut Connection,
    run: &str,
    records: &[DynamicCatalogRecord],
) -> Result<()> {
    ensure_dynamic_table(db)?;
    let tx = db.transaction()?;
    for record in records {
        record.entry.validate()?;
        let mut stored = record.clone();
        stored.is_dynamic = true;
        let encoded = serde_json::to_string(&stored)?;
        tx.execute(
            "INSERT INTO model_catalog_dynamic VALUES(?1,?2,?3,?4)
             ON CONFLICT(run,provider_id,model_id) DO UPDATE SET record_json=excluded.record_json",
            params![
                run,
                stored.entry.identity.provider_id,
                stored.entry.identity.model_id,
                encoded
            ],
        )?;
    }
    tx.commit()?;
    Ok(())
}

fn load_catalog_records(db: &Connection, run: &str) -> Result<(Vec<DynamicCatalogRecord>, bool)> {
    let mut by_key: BTreeMap<(String, String), DynamicCatalogRecord> = BTreeMap::new();
    for entry in bundled_documented_entries() {
        let affordances = default_route_affordances(&entry);
        let key = (
            entry.identity.provider_id.clone(),
            entry.identity.model_id.clone(),
        );
        by_key.insert(
            key,
            DynamicCatalogRecord {
                entry,
                affordances,
                is_dynamic: false,
            },
        );
    }
    let mut has_dynamic = false;
    if dynamic_table_exists(db)? {
        let mut stmt = db.prepare(
            "SELECT record_json FROM model_catalog_dynamic WHERE run=?1 ORDER BY provider_id, model_id",
        )?;
        let rows = stmt.query_map([run], |row| row.get::<_, String>(0))?;
        for raw in rows {
            let mut record: DynamicCatalogRecord = serde_json::from_str(&raw?)?;
            record.entry.validate()?;
            record.is_dynamic = true;
            has_dynamic = true;
            let key = (
                record.entry.identity.provider_id.clone(),
                record.entry.identity.model_id.clone(),
            );
            by_key.insert(key, record);
        }
    }
    Ok((by_key.into_values().collect(), has_dynamic))
}

fn catalog_revision(
    db: &Connection,
    run: &str,
    records: &[DynamicCatalogRecord],
) -> Result<String> {
    let seq: Option<i64> = db
        .query_row(
            "SELECT seq FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    // load_catalog_records orders entries by provider and model, so the digest is
    // independent of registration order and changes on same-key entitlement updates.
    let dynamic: Vec<_> = records.iter().filter(|record| record.is_dynamic).collect();
    if dynamic.is_empty() {
        return Ok(match seq {
            Some(n) => format!("bundled:{run}:{n}"),
            None => format!("bundled:{run}"),
        });
    }
    let digest = crate::file_restore::sha256_hex(&serde_json::to_string(&dynamic)?);
    Ok(match seq {
        Some(n) => format!("live:{run}:{n}:{digest}"),
        None => format!("live:{run}:{digest}"),
    })
}

fn has_active_thread(db: &Connection, run: &str) -> Result<bool> {
    let table_exists: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='turn_steps')",
        [],
        |row| row.get(0),
    )?;
    if !table_exists {
        return Ok(false);
    }
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=?1)",
        [run],
        |row| row.get(0),
    )?)
}

fn service_tier_wire(tier: ServiceTier) -> &'static str {
    match tier {
        ServiceTier::Standard => STANDARD_SERVICE_TIER,
        ServiceTier::Fast => "fast",
        ServiceTier::Ultrafast => "ultrafast",
        ServiceTier::Pro => "pro",
    }
}

fn is_builtin_provider(provider_id: &str) -> bool {
    BUILTIN_PROVIDERS.contains(&provider_id)
}

pub(super) fn validate_entry_eligible(
    run: &str,
    record: &DynamicCatalogRecord,
) -> Result<()> {
    let entry = &record.entry;
    ensure!(
        entry.visibility.lifecycle != ModelLifecycle::ShutDown
            && entry.authorization.availability != AvailabilityReason::ShutDown,
        DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_not_shut_down")
    );
    if record.is_dynamic || !is_builtin_provider(&entry.identity.provider_id) {
        ensure!(
            entry.authorization.authorized
                && entry.authorization.authority_source == AuthoritySource::RuntimePolicy
                && entry.authorization.availability == AvailabilityReason::Available,
            DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_dispatch_authorized")
        );
    }
    Ok(())
}

fn validate_requested_effort(
    run: &str,
    entry: &ModelCatalogEntry,
    effort: Option<ReasoningEffort>,
) -> Result<()> {
    if let Some(level) = effort {
        ensure!(
            !entry.efforts.rejected.contains(&level),
            DomainRefusalCode::InvalidReasoningEffort.required(Some(run), "reasoning_effort_not_rejected")
        );
        if let Some(supported) = entry.efforts.supported.as_ref() {
            ensure!(
                supported.contains(&level),
                DomainRefusalCode::InvalidReasoningEffort.required(Some(run), "reasoning_effort_supported")
            );
        }
    }
    Ok(())
}

fn validate_requested_service_tier(
    run: &str,
    entry: &ModelCatalogEntry,
    service_tier: Option<ServiceTier>,
) -> Result<Option<&'static str>> {
    let Some(tier) = service_tier else {
        return Ok(None);
    };
    let supported = match entry.service_tiers.supported.as_ref() {
        Some(tiers) => tiers.contains(&tier),
        None => tier == ServiceTier::Standard,
    };
    ensure!(
        supported,
        DomainRefusalCode::UnsupportedServiceTier.required(Some(run), "service_tier_supported")
    );
    Ok(Some(service_tier_wire(tier)))
}

fn validate_execution_mode(
    run: &str,
    entry: &ModelCatalogEntry,
    affordances: &RouteRuntimeAffordances,
    mode: ExecutionMode,
    effort: Option<ReasoningEffort>,
) -> Result<()> {
    if mode == ExecutionMode::Persistent {
        ensure!(
            entry.visibility.lifecycle == ModelLifecycle::Active
                && affordances.persistent_reasoning == SupportState::Supported,
            DomainRefusalCode::InvalidProviderModel.required(Some(run), "persistent_mode_supported")
        );
        ensure!(
            effort.is_none(),
            DomainRefusalCode::InvalidReasoningEffort
                .required(Some(run), "persistent_mode_omits_fixed_effort")
        );
    }
    Ok(())
}

fn previous_selection(
    db: &Connection,
    run: &str,
    role: &str,
    provider_id: &str,
) -> Result<(Option<String>, Option<String>)> {
    let override_model: Option<String> = db
        .query_row(
            "SELECT model FROM model_overrides WHERE run=?1 AND role=?2 AND provider=?3",
            params![run, role, provider_id],
            |row| row.get(0),
        )
        .optional()?;
    let model = match override_model {
        Some(m) => Some(m),
        None if is_builtin_provider(provider_id) => selected(db, run, role, provider_id)?,
        None => None,
    };
    let effort: Option<String> = db
        .query_row(
            "SELECT effort FROM model_efforts WHERE run=?1 AND role=?2 AND provider=?3",
            params![run, role, provider_id],
            |row| row.get(0),
        )
        .optional()?;
    Ok((model, effort))
}

pub(crate) fn catalog_list(
    db: &Connection,
    run: &str,
    request: &ModelListRequest,
) -> Result<ModelListResponse> {
    request.validate()?;
    let (records, has_dynamic) = load_catalog_records(db, run)?;
    let revision = catalog_revision(db, run, &records)?;
    let entries: Vec<ModelCatalogEntry> = records.into_iter().map(|r| r.entry).collect();
    let (models, next_cursor, total_count) = paginate_entries(
        entries,
        &revision,
        request.scope.provider.as_deref(),
        request.include_hidden,
        request.include_unavailable,
        request.cursor.as_deref(),
        request.limit,
    )?;
    let mut scope = request.scope.clone();
    if scope.session.is_none() {
        scope.session = Some(run.to_owned());
    }
    Ok(ModelListResponse {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope,
        revision,
        freshness: if has_dynamic { CatalogFreshness::Fresh } else { CatalogFreshness::Unknown },
        origin: if has_dynamic { CatalogOrigin::Live } else { CatalogOrigin::Bundled },
        observed_at: None,
        expires_at: None,
        models,
        next_cursor,
        total_count,
    })
}

pub(crate) fn catalog_inspect(
    db: &Connection,
    run: &str,
    request: &ModelInspectRequest,
) -> Result<ModelInspectResponse> {
    request.validate()?;
    let (records, has_dynamic) = load_catalog_records(db, run)?;
    let revision = catalog_revision(db, run, &records)?;
    let model = records
        .into_iter()
        .map(|r| r.entry)
        .find(|entry| {
            entry.identity.provider_id == request.provider_id
                && entry.identity.model_id == request.model_id
        })
        .ok_or_else(|| {
            DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_catalog_entry_exists")
        })?;
    let mut scope = request.scope.clone();
    if scope.session.is_none() {
        scope.session = Some(run.to_owned());
    }
    Ok(ModelInspectResponse {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope,
        revision,
        freshness: if has_dynamic { CatalogFreshness::Fresh } else { CatalogFreshness::Unknown },
        origin: if has_dynamic { CatalogOrigin::Live } else { CatalogOrigin::Bundled },
        observed_at: None,
        expires_at: None,
        model,
    })
}

pub(crate) fn catalog_select(
    db: &mut Connection,
    run: &str,
    request: &ModelSelectRequest,
) -> Result<ModelSelectResponse> {
    catalog_select_with_options(db, run, request, CatalogSelectOptions::default())
}

pub(crate) fn catalog_select_with_options(
    db: &mut Connection,
    run: &str,
    request: &ModelSelectRequest,
    options: CatalogSelectOptions,
) -> Result<ModelSelectResponse> {
    request.validate()?;
    let tx = db.transaction()?;
    let (records, _) = load_catalog_records(&tx, run)?;
    let revision = catalog_revision(&tx, run, &records)?;
    if let Some(expected) = request.expected_revision.as_deref()
        && expected != revision
    {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::RevisionMismatch,
            "expected_revision",
            format!("expected revision '{expected}', current is '{revision}'"),
        )
        .into());
    }
    let role = request.scope.role.as_deref().ok_or_else(|| {
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_select_role_required")
    })?;
    ensure!(
        (identifier(role) || role == "@children") && role != "swarm-dispatch",
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    ensure!(
        request.provider_id != RETIRED_PROVIDER_ID,
        DomainRefusalCode::ProviderRetired.required(Some(run), "model_provider_dispatchable")
    );
    let provider_known = records
        .iter()
        .any(|r| r.entry.identity.provider_id == request.provider_id);
    ensure!(
        provider_known,
        DomainRefusalCode::UnsupportedModelProvider.required(Some(run), "model_provider_supported")
    );
    let record = records
        .iter()
        .find(|r| {
            r.entry.identity.provider_id == request.provider_id
                && r.entry.identity.model_id == request.model_id
        })
        .ok_or_else(|| {
            DomainRefusalCode::InvalidProviderModel.required(Some(run), "model_supported_for_provider")
        })?;
    validate_entry_eligible(run, record)?;
    validate_requested_effort(run, &record.entry, request.effort)?;
    let tier_wire = validate_requested_service_tier(run, &record.entry, request.service_tier)?;
    validate_execution_mode(
        run,
        &record.entry,
        &record.affordances,
        options.execution_mode,
        request.effort,
    )?;

    let (previous_model, previous_effort) = previous_selection(&tx, run, role, &request.provider_id)?;
    let requested_effort_wire = request.effort.map(ReasoningEffort::as_str);
    let model_changed = previous_model.as_deref() != Some(request.model_id.as_str());
    let effort_changed = requested_effort_wire.is_some()
        && previous_effort.as_deref() != requested_effort_wire;
    let active_thread = match options.active_thread_override {
        Some(flag) => flag,
        None => has_active_thread(&tx, run)?,
    };
    let applied = resolve_selection_apply_timing(
        active_thread,
        effort_changed,
        model_changed,
        &record.affordances,
    );

    crate::settings_boundary::clear(&tx, run, role)?;
    let persisted_effort = if applied == SelectionApplyTiming::AfterCompaction {
        previous_effort.as_deref()
    } else {
        requested_effort_wire
    };
    let _seq = write_selection(
        &tx,
        run,
        role,
        &request.provider_id,
        Some(&request.model_id),
        persisted_effort,
    )?;
    if let Some(tier) = tier_wire {
        let previous_tier: Option<String> = tx
            .query_row(
                "SELECT tier FROM model_service_tiers WHERE run=?1 AND role=?2 AND provider=?3 AND model=?4",
                params![run, role, &request.provider_id, &request.model_id],
                |row| row.get(0),
            )
            .optional()?;
        if previous_tier.as_deref() != Some(tier) {
            tx.execute(
                "INSERT INTO model_service_tiers VALUES(?1,?2,?3,?4,?5)
                 ON CONFLICT(run,role,provider,model) DO UPDATE SET tier=excluded.tier",
                params![run, role, &request.provider_id, &request.model_id, tier],
            )?;
            let _tier_seq = config_changed(
                &tx,
                run,
                None,
                ConfigScope::Role {
                    role,
                    provider: &request.provider_id,
                    model: Some(&request.model_id),
                },
                ConfigField::ServiceTier,
                previous_tier.as_deref(),
                Some(tier),
            )?;
        }
    }
    tx.commit()?;

    let mut scope = request.scope.clone();
    if scope.session.is_none() {
        scope.session = Some(run.to_owned());
    }
    Ok(ModelSelectResponse {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope,
        revision,
        provider_id: request.provider_id.clone(),
        model_id: request.model_id.clone(),
        effort: request.effort,
        service_tier: request.service_tier,
        applied,
        previous_provider_id: previous_model.as_ref().map(|_| request.provider_id.clone()),
        previous_model_id: previous_model,
        history_preserved: request.preserve_history_identity,
    })
}

#[cfg(test)]
#[path = "dispatch_tests.rs"]
mod tests;
