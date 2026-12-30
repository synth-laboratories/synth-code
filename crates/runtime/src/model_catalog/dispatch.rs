//! Journal-backed handlers for `model/list`, `model/inspect`, and `model/select`
//! (SUB-611 / SUB-628 / SUB-631 / SUB-632).

use super::{
    AuthoritySource, AvailabilityReason, CatalogContractError, CatalogContractErrorCode,
    DynamicCatalogRecord, ExecutionMode,
    MODEL_CATALOG_SCHEMA_VERSION, ModelCatalogEntry, ModelInspectRequest, ModelInspectResponse,
    Modality, ModelLifecycle, ModelListRequest, ModelListResponse, ModelSelectRequest, ModelSelectResponse,
    ReasoningEffort, SelectionApplyTiming, ServiceTier, SupportState,
    bundled_documented_entries, default_route_affordances, paginate_entries,
};
use crate::advice::facts::{ConfigField, ConfigScope, config_changed};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::effort_policy::SettingsOutcome;
use crate::model_lists::{self, ListView};
use crate::models::{STANDARD_SERVICE_TIER, selected, selection_outcome, write_selection};
use crate::roles::DispatchProvider;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use std::collections::BTreeMap;

const DYNAMIC_CATALOG_SCHEMA: &str = "CREATE TABLE IF NOT EXISTS model_catalog_dynamic(
    run TEXT NOT NULL REFERENCES runs,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    record_json TEXT NOT NULL,
    PRIMARY KEY(run, provider_id, model_id));";

const RETIRED_PROVIDER_ID: &str = "codex";

fn ensure_dynamic_table(db: &Connection) -> Result<()> {
    db.execute_batch(DYNAMIC_CATALOG_SCHEMA)?;
    Ok(())
}

pub(crate) fn table_exists(db: &Connection, name: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?1)",
        [name],
        |row| row.get(0),
    )?)
}

fn store_record(tx: &Transaction<'_>, run: &str, record: &DynamicCatalogRecord) -> Result<()> {
    record.entry.validate()?;
    let mut stored = record.clone();
    stored.is_dynamic = true;
    let encoded = serde_json::to_string(&stored)?;
    tx.execute(
        "INSERT INTO model_catalog_dynamic VALUES(?1,?2,?3,?4)
         ON CONFLICT(run,provider_id,model_id) DO UPDATE SET record_json=excluded.record_json",
        params![run, stored.entry.identity.provider_id, stored.entry.identity.model_id, encoded],
    )?;
    Ok(())
}

/// Make `records` everything the run knows about `provider` beside the documented models.
pub(crate) fn replace_records(
    tx: &Transaction<'_>,
    run: &str,
    provider: &str,
    records: &[DynamicCatalogRecord],
) -> Result<()> {
    ensure_dynamic_table(tx)?;
    tx.execute("DELETE FROM model_catalog_dynamic WHERE run=?1 AND provider_id=?2", params![run, provider])?;
    records.iter().try_for_each(|record| store_record(tx, run, record))
}

/// Register records for `run` one by one, as a provider outside the route list would be.
#[cfg(test)]
pub(crate) fn register_dynamic_entries(
    db: &mut Connection,
    run: &str,
    records: &[DynamicCatalogRecord],
) -> Result<()> {
    let tx = db.transaction()?;
    ensure_dynamic_table(&tx)?;
    records.iter().try_for_each(|record| store_record(&tx, run, record))?;
    tx.commit()?;
    Ok(())
}

/// What a run keeps about one provider's models. One unreadable record makes all of it damaged:
/// a list with a hole could hide a withdrawal.
pub(crate) enum KeptRecords {
    Read(Vec<DynamicCatalogRecord>),
    Damaged,
}

pub(crate) fn kept_records(db: &Connection, run: &str, provider: &str) -> Result<KeptRecords> {
    if !table_exists(db, "model_catalog_dynamic")? {
        return Ok(KeptRecords::Read(Vec::new()));
    }
    let mut stmt = db.prepare(
        "SELECT model_id, record_json FROM model_catalog_dynamic WHERE run=?1 AND provider_id=?2 ORDER BY model_id",
    )?;
    let rows = stmt.query_map(params![run, provider], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))?;
    let mut records = Vec::new();
    for row in rows {
        let (model, raw) = row?;
        match decode_record(provider, &model, &raw) {
            Some(record) => records.push(record),
            None => return Ok(KeptRecords::Damaged),
        }
    }
    Ok(KeptRecords::Read(records))
}

fn decode_record(provider: &str, model: &str, raw: &str) -> Option<DynamicCatalogRecord> {
    let record: DynamicCatalogRecord = serde_json::from_str(raw).ok()?;
    let entry = &record.entry;
    let same = entry.identity.provider_id == provider && entry.identity.model_id == model;
    (record.is_dynamic && same && entry.validate().is_ok()).then_some(record)
}

fn kept_providers(db: &Connection, run: &str) -> Result<Vec<String>> {
    if !table_exists(db, "model_catalog_dynamic")? {
        return Ok(Vec::new());
    }
    let mut stmt = db.prepare("SELECT DISTINCT provider_id FROM model_catalog_dynamic WHERE run=?1 ORDER BY provider_id")?;
    let rows = stmt.query_map([run], |row| row.get::<_, String>(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

fn load_catalog_records(db: &Connection, run: &str) -> Result<Vec<DynamicCatalogRecord>> {
    let key = |record: &DynamicCatalogRecord| {
        (record.entry.identity.provider_id.clone(), record.entry.identity.model_id.clone())
    };
    let mut by_key: BTreeMap<(String, String), DynamicCatalogRecord> = bundled_documented_entries()
        .into_iter()
        .map(|entry| DynamicCatalogRecord { affordances: default_route_affordances(&entry), entry, is_dynamic: false })
        .map(|record| (key(&record), record))
        .collect();
    for provider in kept_providers(db, run)? {
        // `model_lists::view` names a damaged list. The documented records stand in for it.
        if let KeptRecords::Read(records) = kept_records(db, run, &provider)? {
            by_key.extend(records.into_iter().map(|record| (key(&record), record)));
        }
    }
    Ok(by_key.into_values().collect())
}

/// Identifies what the run knows about every model. It changes when any record does.
pub(crate) fn revision(db: &Connection, run: &str) -> Result<String> {
    catalog_revision(db, run, &load_catalog_records(db, run)?)
}

/// Whether a picture sent to one bound route reaches the model. Every way it does not is named.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ImageInput {
    Accepted,
    ProviderTextOnly,
    ModelTextOnly,
    ModelInputsUnreported,
    ModelUnlisted,
}

pub(crate) fn image_input(db: &Connection, run: &str, provider: &str, model: &str) -> Result<ImageInput> {
    DispatchProvider::from_assignment(provider)?;
    // Shoal answers an image part with `unsupported_modality`, whatever the model itself can read.
    if !crate::model_routes::provider(provider).is_some_and(|routes| routes.inputs.contains(&Modality::Image)) {
        return Ok(ImageInput::ProviderTextOnly);
    }
    let records = load_catalog_records(db, run)?;
    let listed = records
        .iter()
        .find(|record| record.entry.identity.provider_id == provider && record.entry.identity.model_id == model);
    Ok(match listed.map(|record| record.entry.modalities.inputs.as_deref()) {
        None => ImageInput::ModelUnlisted,
        Some(None) => ImageInput::ModelInputsUnreported,
        Some(Some(inputs)) if inputs.contains(&Modality::Image) => ImageInput::Accepted,
        Some(Some(_)) => ImageInput::ModelTextOnly,
    })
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

fn service_tier_wire(tier: ServiceTier) -> &'static str {
    match tier {
        ServiceTier::Standard => STANDARD_SERVICE_TIER,
        ServiceTier::Fast => "fast",
        ServiceTier::Ultrafast => "ultrafast",
        ServiceTier::Pro => "pro",
    }
}

fn is_builtin_provider(provider_id: &str) -> bool {
    crate::model_routes::provider(provider_id).is_some()
}

pub(super) fn validate_entry_eligible(
    db: &Connection,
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

    // A route can independently name a built-in model. A model known only through
    // account discovery needs current confirmation, even if its kept row was positive.
    let provider = &entry.identity.provider_id;
    if entry.authorization.grant_scope.as_deref() == Some("account_model_list")
        && !model_lists::built_in(provider).any(|model| model == entry.identity.model_id.as_str())
    {
        let view = model_lists::view(db, run, provider)?;
        ensure!(
            view.account_confirmed(),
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

/// Refuse an execution mode the selected route does not carry. No route is verified for
/// persistent reasoning, so it is never accepted and then dropped (SUB-632).
pub(crate) fn admit_execution_mode(run: &str, provider: &str, model: &str, mode: ExecutionMode) -> Result<()> {
    let refusal = match mode {
        ExecutionMode::Standard => return Ok(()),
        ExecutionMode::Persistent => {
            let state = crate::model_routes::model(provider, model)
                .map_or(SupportState::Unknown, |route| route.persistent_reasoning.state);
            match state {
                SupportState::Unsupported => DomainRefusalCode::PersistentReasoningUnsupported
                    .required(Some(run), "persistent_reasoning_supported"),
                SupportState::Unknown => DomainRefusalCode::PersistentReasoningUnverifiedRoute
                    .required(Some(run), "persistent_reasoning_verified"),
                SupportState::Supported => DomainRefusalCode::PersistentReasoningNotCarried
                    .required(Some(run), "persistent_reasoning_request_implemented"),
            }
        }
        ExecutionMode::Background | ExecutionMode::CodeMode => {
            DomainRefusalCode::ExecutionModeUnsupported.required(Some(run), "execution_mode_supported")
        }
    };
    Err(refusal.into())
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
    let records = load_catalog_records(db, run)?;
    let revision = catalog_revision(db, run, &records)?;
    let mut views: BTreeMap<String, ListView> = BTreeMap::new();
    let mut entries = Vec::with_capacity(records.len());
    for DynamicCatalogRecord { entry, .. } in records {
        let provider = entry.identity.provider_id.clone();
        if !views.contains_key(&provider) {
            views.insert(provider.clone(), model_lists::view(db, run, &provider)?);
        }
        entries.push(model_lists::present(&views[&provider], entry));
    }
    // A request that names no provider covers several lists, so it reports the oldest origin.
    let source = match request.scope.provider.as_deref() {
        Some(provider) => match views.remove(provider) {
            Some(view) => view,
            None => model_lists::view(db, run, provider)?,
        },
        None => views.into_values().max_by_key(|view| view.origin).unwrap_or_else(ListView::unasked),
    };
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
    scope.account.clone_from(&source.account);
    Ok(ModelListResponse {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope,
        revision,
        freshness: source.freshness,
        origin: source.origin,
        fault: source.fault,
        observed_at: source.observed_at,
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
    let records = load_catalog_records(db, run)?;
    let revision = catalog_revision(db, run, &records)?;
    let source = model_lists::view(db, run, &request.provider_id)?;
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
        freshness: source.freshness,
        origin: source.origin,
        fault: source.fault,
        model: model_lists::present(&source, model),
        observed_at: source.observed_at,
        expires_at: None,
    })
}

pub(crate) fn catalog_select(
    db: &mut Connection,
    run: &str,
    request: &ModelSelectRequest,
) -> Result<ModelSelectResponse> {
    request.validate()?;
    let tx = db.transaction()?;
    let records = load_catalog_records(&tx, run)?;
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
    validate_entry_eligible(&tx, run, record)?;
    validate_requested_effort(run, &record.entry, request.effort)?;
    let tier_wire = validate_requested_service_tier(run, &record.entry, request.service_tier)?;
    let requested_effort_wire = request.effort.map(ReasoningEffort::as_str);
    // A registered provider's own entry declares its efforts.
    if is_builtin_provider(&request.provider_id) {
        model_lists::validate_effort(&tx, run, &request.provider_id, &request.model_id, requested_effort_wire)?;
    }

    let (previous_model, previous_effort) = previous_selection(&tx, run, role, &request.provider_id)?;
    crate::settings_boundary::clear(&tx, run, role)?;
    let _seq = write_selection(
        &tx,
        run,
        role,
        &request.provider_id,
        Some(&request.model_id),
        requested_effort_wire,
    )?;
    let selection_changed = previous_model.as_deref() != Some(request.model_id.as_str())
        || previous_effort.as_deref() != requested_effort_wire;
    let applied = match selection_outcome(&tx, run, role, &request.provider_id)? {
        SettingsOutcome::NoThread if selection_changed => SelectionApplyTiming::Immediate,
        SettingsOutcome::NoThread => SelectionApplyTiming::NoThread,
        SettingsOutcome::NextTurn => SelectionApplyTiming::NextTurn,
        SettingsOutcome::Queued => SelectionApplyTiming::AfterCompaction,
        SettingsOutcome::Unchanged => SelectionApplyTiming::Immediate,
    };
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
