//! Authoritative shared model catalog & capability contract types (SUB-611 / SUB-628).
//!
//! Mirrors `python/synth_code/model_catalog.py` and `model_capabilities.py`:
//! - Strict `#[serde(deny_unknown_fields)]` on every contract struct.
//! - Model identity, picker visibility, and runtime dispatch authorization are separate.
//! - Unknown/unverified fields stay `None` or `SupportState::Unknown` (never coerced to 0/true).
//! - Plugins cannot grant themselves dispatch authorization; cached/bundled origins never authorize.

use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use std::fmt;

pub const MODEL_CATALOG_SCHEMA_VERSION: &str = "synth.model-catalog.v1";
pub const MODEL_CATALOG_SCHEMA_MAJOR: u32 = 1;
pub const MODEL_CATALOG_DEFAULT_PAGE_LIMIT: u32 = 50;
pub const MODEL_CATALOG_MAX_PAGE_LIMIT: u32 = 200;

mod dispatch;
mod envelopes;
pub(crate) use dispatch::{catalog_inspect, catalog_list, catalog_select};

pub(crate) fn has_dynamic_catalog(db: &rusqlite::Connection) -> anyhow::Result<bool> {
    dispatch::dynamic_table_exists(db)
}
pub use envelopes::*;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum CatalogContractErrorCode {
    SchemaVersionIncompatible,
    InvalidValue,
    InvalidCursor,
    RevisionMismatch,
    PluginAuthorizationForbidden,
    AuthorizationInvariantViolated,
    DuplicateModelIdentity,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CatalogContractError {
    pub code: CatalogContractErrorCode,
    pub path: String,
    pub detail: String,
}

impl CatalogContractError {
    pub fn new(
        code: CatalogContractErrorCode,
        path: impl Into<String>,
        detail: impl Into<String>,
    ) -> Self {
        Self {
            code,
            path: path.into(),
            detail: detail.into(),
        }
    }
}

impl fmt::Display for CatalogContractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:?} at {}: {}", self.code, self.path, self.detail)
    }
}

impl std::error::Error for CatalogContractError {}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum CatalogOrigin {
    Live,
    Cached,
    Bundled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum CatalogFreshness {
    Fresh,
    Stale,
    Expired,
    Unknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ModelLifecycle {
    Active,
    Deprecated,
    ShutDown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum AvailabilityReason {
    Available,
    Unavailable,
    Unhealthy,
    Excluded,
    UpgradeRequired,
    AllowanceExhausted,
    Deprecated,
    ShutDown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AuthoritySource {
    RuntimePolicy,
    ProviderAdvisory,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ReasoningEffort {
    None,
    Minimal,
    Low,
    Medium,
    High,
    Xhigh,
    Max,
}

impl ReasoningEffort {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Minimal => "minimal",
            Self::Low => "low",
            Self::Medium => "medium",
            Self::High => "high",
            Self::Xhigh => "xhigh",
            Self::Max => "max",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ServiceTier {
    Standard,
    Fast,
    Ultrafast,
    Pro,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Modality {
    Text,
    Image,
    Audio,
    Video,
    Pdf,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SupportState {
    Supported,
    Unsupported,
    #[default]
    Unknown,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum FundingSource {
    SynthFree,
    SynthAllowance,
    SynthPaid,
    ChatgptSubscription,
    Byok,
    Local,
    #[default]
    Unknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum SelectionApplyTiming {
    Immediate,
    NextTurn,
    AfterCompaction,
    NoThread,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum CatalogUpdateReason {
    Refresh,
    AccountChanged,
    GrantChanged,
    ProviderChanged,
    Revoked,
    Retired,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum CodeModeSupport {
    Portable,
    Native,
    Unsupported,
    #[default]
    Unknown,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum InterleavedReasoningSupport {
    ResponsesReplay,
    CurrentTurnReplay,
    Unsupported,
    #[default]
    Unknown,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
#[allow(dead_code)]
pub enum ExecutionMode {
    #[default]
    Standard,
    Persistent,
    Background,
    CodeMode,
}

fn default_true() -> bool {
    true
}

fn default_currency() -> String {
    "USD".to_owned()
}

fn default_lifecycle() -> ModelLifecycle {
    ModelLifecycle::Active
}

fn default_availability() -> AvailabilityReason {
    AvailabilityReason::Unavailable
}

fn default_authority_source() -> AuthoritySource {
    AuthoritySource::ProviderAdvisory
}

pub fn validate_schema_version(version: &str) -> Result<(), CatalogContractError> {
    let Some(suffix) = version.strip_prefix("synth.model-catalog.v") else {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::SchemaVersionIncompatible,
            "schema_version",
            format!("incompatible schema_version '{version}'"),
        ));
    };
    let mut parts = suffix.splitn(2, '.');
    let major_ok = parts
        .next()
        .and_then(|s| s.parse::<u32>().ok())
        .is_some_and(|major| major == MODEL_CATALOG_SCHEMA_MAJOR);
    let minor_ok = parts
        .next()
        .is_none_or(|minor| !minor.is_empty() && minor.chars().all(|c| c.is_ascii_digit()));
    if !major_ok || !minor_ok {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::SchemaVersionIncompatible,
            "schema_version",
            format!("unsupported schema_version '{version}'"),
        ));
    }
    Ok(())
}

fn validate_nonempty(value: &str, path: &str) -> Result<(), CatalogContractError> {
    if value.trim().is_empty() {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::InvalidValue,
            path,
            "must be non-empty",
        ));
    }
    Ok(())
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogScope {
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub account: Option<String>,
    #[serde(default)]
    pub workspace: Option<String>,
    #[serde(default)]
    pub session: Option<String>,
    #[serde(default)]
    pub role: Option<String>,
}

impl CatalogScope {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        for (name, field) in [
            ("scope.provider", self.provider.as_deref()),
            ("scope.account", self.account.as_deref()),
            ("scope.workspace", self.workspace.as_deref()),
            ("scope.session", self.session.as_deref()),
            ("scope.role", self.role.as_deref()),
        ] {
            if let Some(value) = field {
                validate_nonempty(value, name)?;
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelIdentity {
    pub provider_id: String,
    pub model_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub snapshot_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub alias_of: Option<String>,
}

impl ModelIdentity {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        validate_nonempty(&self.provider_id, "identity.provider_id")?;
        validate_nonempty(&self.model_id, "identity.model_id")?;
        if let Some(snap) = self.snapshot_id.as_deref() {
            validate_nonempty(snap, "identity.snapshot_id")?;
        }
        if let Some(alias) = self.alias_of.as_deref() {
            validate_nonempty(alias, "identity.alias_of")?;
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RetirementMetadata {
    #[serde(default)]
    pub retired_at: Option<String>,
    #[serde(default)]
    pub shutdown_at: Option<String>,
    #[serde(default)]
    pub replacement_provider_id: Option<String>,
    #[serde(default)]
    pub replacement_model_id: Option<String>,
    #[serde(default)]
    pub migration_note: Option<String>,
    #[serde(default = "default_true")]
    pub requires_explicit_migration: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PickerVisibility {
    #[serde(default)]
    pub hidden: bool,
    #[serde(default)]
    pub default: bool,
    #[serde(default = "default_lifecycle")]
    pub lifecycle: ModelLifecycle,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retirement: Option<RetirementMetadata>,
}

impl Default for PickerVisibility {
    fn default() -> Self {
        Self {
            hidden: false,
            default: false,
            lifecycle: ModelLifecycle::Active,
            retirement: None,
        }
    }
}

impl PickerVisibility {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        if self.default && self.lifecycle == ModelLifecycle::ShutDown {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::InvalidValue,
                "visibility.default",
                "a shut_down model cannot be marked default",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct DispatchAuthorization {
    #[serde(default)]
    pub authorized: bool,
    #[serde(default = "default_availability")]
    pub availability: AvailabilityReason,
    #[serde(default = "default_authority_source")]
    pub authority_source: AuthoritySource,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason_detail: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub grant_scope: Option<String>,
}

impl Default for DispatchAuthorization {
    fn default() -> Self {
        Self {
            authorized: false,
            availability: AvailabilityReason::Unavailable,
            authority_source: AuthoritySource::ProviderAdvisory,
            reason_detail: None,
            grant_scope: None,
        }
    }
}

impl DispatchAuthorization {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        if self.authorized && self.authority_source != AuthoritySource::RuntimePolicy {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::PluginAuthorizationForbidden,
                "authorization.authority_source",
                "only runtime_policy may grant dispatch authorization",
            ));
        }
        if self.authorized && self.availability != AvailabilityReason::Available {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::AuthorizationInvariantViolated,
                "authorization.availability",
                "authorized model must have availability='available'",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EffortSupport {
    #[serde(default)]
    pub supported: Option<Vec<ReasoningEffort>>,
    #[serde(default)]
    pub default: Option<ReasoningEffort>,
    #[serde(default)]
    pub rejected: Vec<ReasoningEffort>,
}

impl EffortSupport {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        let rejected_set: BTreeSet<ReasoningEffort> = self.rejected.iter().copied().collect();
        if rejected_set.len() != self.rejected.len() {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::InvalidValue,
                "efforts.rejected",
                "duplicate rejected effort",
            ));
        }
        if let Some(supported) = self.supported.as_ref() {
            let supported_set: BTreeSet<ReasoningEffort> = supported.iter().copied().collect();
            if supported_set.len() != supported.len() {
                return Err(CatalogContractError::new(
                    CatalogContractErrorCode::InvalidValue,
                    "efforts.supported",
                    "duplicate supported effort",
                ));
            }
            if supported_set.intersection(&rejected_set).next().is_some() {
                return Err(CatalogContractError::new(
                    CatalogContractErrorCode::InvalidValue,
                    "efforts.supported",
                    "effort cannot be both supported and rejected",
                ));
            }
        }
        if let Some(default) = self.default {
            if rejected_set.contains(&default) {
                return Err(CatalogContractError::new(
                    CatalogContractErrorCode::InvalidValue,
                    "efforts.default",
                    "default effort is explicitly rejected",
                ));
            }
            if let Some(supported) = self.supported.as_ref()
                && !supported.contains(&default)
            {
                return Err(CatalogContractError::new(
                    CatalogContractErrorCode::InvalidValue,
                    "efforts.default",
                    "default effort is not in supported efforts",
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ServiceTierSupport {
    #[serde(default)]
    pub supported: Option<Vec<ServiceTier>>,
    #[serde(default)]
    pub default: Option<ServiceTier>,
}

impl ServiceTierSupport {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        if let (Some(default), Some(supported)) = (self.default, self.supported.as_ref())
            && !supported.contains(&default)
        {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::InvalidValue,
                "service_tiers.default",
                "default service tier is not in supported tiers",
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModalitySupport {
    #[serde(default)]
    pub inputs: Option<Vec<Modality>>,
    #[serde(default)]
    pub outputs: Option<Vec<Modality>>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FeatureSupport {
    #[serde(default)]
    pub streaming: SupportState,
    #[serde(default)]
    pub tool_calling: SupportState,
    #[serde(default)]
    pub structured_output: SupportState,
    #[serde(default)]
    pub parallel_tool_calls: SupportState,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelLimits {
    #[serde(default)]
    pub context_tokens: Option<u64>,
    #[serde(default)]
    pub max_input_tokens: Option<u64>,
    #[serde(default)]
    pub max_output_tokens: Option<u64>,
    #[serde(default)]
    pub step_output_tokens: Option<u64>,
    #[serde(default)]
    pub auto_compaction_threshold_tokens: Option<u64>,
    #[serde(default)]
    pub long_context_threshold_tokens: Option<u64>,
    #[serde(default)]
    pub wire_enforces_output_limit: SupportState,
}

impl ModelLimits {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        for (path, value) in [
            ("limits.context_tokens", self.context_tokens),
            ("limits.max_input_tokens", self.max_input_tokens),
            ("limits.max_output_tokens", self.max_output_tokens),
            ("limits.step_output_tokens", self.step_output_tokens),
            ("limits.auto_compaction_threshold_tokens", self.auto_compaction_threshold_tokens),
            ("limits.long_context_threshold_tokens", self.long_context_threshold_tokens),
        ] {
            if value == Some(0) {
                return Err(CatalogContractError::new(
                    CatalogContractErrorCode::InvalidValue,
                    path,
                    "missing limit must be null, never 0",
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PriceUnits {
    pub unit: String,
    #[serde(default = "default_currency")]
    pub currency: String,
    #[serde(default)]
    pub input_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub output_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub cached_input_micros_per_unit: Option<u64>,
    #[serde(default)]
    pub long_context_input_micros_per_unit: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PrivacyPolicyRef {
    pub policy_id: String,
    #[serde(default)]
    pub url: Option<String>,
    #[serde(default)]
    pub summary: Option<String>,
    #[serde(default)]
    pub zero_data_retention: SupportState,
    #[serde(default)]
    pub as_of: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CommercialMetadata {
    #[serde(default)]
    pub funding_source: FundingSource,
    #[serde(default)]
    pub price_units: Option<PriceUnits>,
    #[serde(default)]
    pub privacy_policy_ref: Option<PrivacyPolicyRef>,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelCatalogEntry {
    pub identity: ModelIdentity,
    pub display_name: String,
    #[serde(default)]
    pub description: Option<String>,
    #[serde(default)]
    pub visibility: PickerVisibility,
    #[serde(default)]
    pub authorization: DispatchAuthorization,
    #[serde(default)]
    pub efforts: EffortSupport,
    #[serde(default)]
    pub service_tiers: ServiceTierSupport,
    #[serde(default)]
    pub modalities: ModalitySupport,
    #[serde(default)]
    pub features: FeatureSupport,
    #[serde(default)]
    pub limits: ModelLimits,
    #[serde(default)]
    pub commercial: CommercialMetadata,
}

impl ModelCatalogEntry {
    pub fn sort_key(&self) -> (String, u8, u8, String) {
        (
            self.identity.provider_id.clone(),
            if self.visibility.default { 0 } else { 1 },
            if self.visibility.hidden { 1 } else { 0 },
            self.identity.model_id.clone(),
        )
    }

    pub fn validate(&self) -> Result<(), CatalogContractError> {
        self.identity.validate()?;
        validate_nonempty(&self.display_name, "entry.display_name")?;
        self.visibility.validate()?;
        self.authorization.validate()?;
        self.efforts.validate()?;
        self.service_tiers.validate()?;
        self.limits.validate()?;
        Ok(())
    }

    #[allow(dead_code)]
    pub fn validate_plugin_advertisement(&self) -> Result<(), CatalogContractError> {
        self.validate()?;
        if self.authorization.authorized
            || self.authorization.authority_source == AuthoritySource::RuntimePolicy
        {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::PluginAuthorizationForbidden,
                "entry.authorization",
                "plugin cannot assert runtime_policy or grant itself dispatch access",
            ));
        }
        Ok(())
    }
}

/// Verified runtime affordances paired with a catalog entry (SUB-628 / SUB-631 / SUB-632).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RouteRuntimeAffordances {
    #[serde(default)]
    pub cache_preserving_effort_change: SupportState,
    #[serde(default)]
    pub persistent_reasoning: SupportState,
    #[serde(default)]
    pub interleaved_reasoning: InterleavedReasoningSupport,
}

/// Catalog entry paired with runtime affordances and origin flag for live/dynamic resolution.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct DynamicCatalogRecord {
    pub entry: ModelCatalogEntry,
    #[serde(default)]
    pub affordances: RouteRuntimeAffordances,
    #[serde(default)]
    pub is_dynamic: bool,
}

/// Recheck a live, run-scoped withdrawal without using the bundled inventory
/// as permission. The provider's own admission checks still run on every send.
pub(crate) fn core_refusal(
    db: &rusqlite::Connection,
    run: &str,
    provider: &str,
    model: &str,
) -> anyhow::Result<Option<crate::fault::Refusal>> {
    use rusqlite::OptionalExtension as _;

    if !dispatch::dynamic_table_exists(db)? {
        return Ok(None);
    }
    let row = db.query_row(
        "SELECT record_json FROM model_catalog_dynamic
         WHERE run=?1 AND provider_id=?2 AND model_id=?3",
        rusqlite::params![run, provider, model],
        |row| row.get::<_, String>(0),
    ).optional()?;
    let Some(raw) = row else { return Ok(None) };
    let record: DynamicCatalogRecord = serde_json::from_str(&raw)?;
    record.entry.validate()?;
    anyhow::ensure!(
        record.is_dynamic
            && record.entry.identity.provider_id == provider
            && record.entry.identity.model_id == model,
        "model_catalog_record_mismatch"
    );
    if record.entry.authorization.authority_source != AuthoritySource::RuntimePolicy {
        return Ok(None);
    }
    match dispatch::validate_entry_eligible(run, &record) {
        Ok(()) => Ok(None),
        Err(error) => Ok(Some(error.downcast::<crate::fault::Refusal>()?)),
    }
}

#[cfg(test)]
pub(crate) fn withdraw_core_for_test(
    db: &mut rusqlite::Connection,
    run: &str,
    provider: &str,
    model: &str,
) -> anyhow::Result<()> {
    let mut entry = bundled_documented_entries()
        .into_iter()
        .find(|entry| entry.identity.provider_id == provider && entry.identity.model_id == model)
        .ok_or_else(|| anyhow::anyhow!("expected a documented route for withdrawal"))?;
    entry.authorization = DispatchAuthorization {
        authority_source: AuthoritySource::RuntimePolicy,
        ..DispatchAuthorization::default()
    };
    let denial = DynamicCatalogRecord {
        entry,
        affordances: RouteRuntimeAffordances::default(),
        is_dynamic: true,
    };
    dispatch::register_dynamic_entries(db, run, &[denial])
}

/// Default documented affordances for built-in catalog entries.
pub fn default_route_affordances(entry: &ModelCatalogEntry) -> RouteRuntimeAffordances {
    if entry.identity.provider_id == "chatgpt-subscription"
        && entry.visibility.lifecycle == ModelLifecycle::Active
    {
        return match entry.identity.model_id.as_str() {
            "gpt-6.3-astra" => RouteRuntimeAffordances {
                cache_preserving_effort_change: SupportState::Supported,
                persistent_reasoning: SupportState::Supported,
                interleaved_reasoning: InterleavedReasoningSupport::ResponsesReplay,
            },
            "gpt-6.2-sol" | "gpt-6.1-terra" | "gpt-6-luna" => RouteRuntimeAffordances {
                cache_preserving_effort_change: SupportState::Supported,
                persistent_reasoning: SupportState::Unsupported,
                interleaved_reasoning: InterleavedReasoningSupport::ResponsesReplay,
            },
            _ => RouteRuntimeAffordances {
                cache_preserving_effort_change: SupportState::Unknown,
                persistent_reasoning: SupportState::Unsupported,
                interleaved_reasoning: InterleavedReasoningSupport::ResponsesReplay,
            },
        };
    }
    RouteRuntimeAffordances::default()
}

/// Compute genuine selection apply timing (SUB-631) from thread state and route affordances.
pub fn resolve_selection_apply_timing(
    has_active_thread: bool,
    effort_changed: bool,
    model_changed: bool,
    affordances: &RouteRuntimeAffordances,
) -> SelectionApplyTiming {
    if !has_active_thread {
        if effort_changed || model_changed {
            return SelectionApplyTiming::Immediate;
        }
        return SelectionApplyTiming::NoThread;
    }
    if effort_changed {
        return match affordances.cache_preserving_effort_change {
            SupportState::Supported => SelectionApplyTiming::Immediate,
            SupportState::Unsupported | SupportState::Unknown => {
                SelectionApplyTiming::AfterCompaction
            }
        };
    }
    if model_changed {
        return SelectionApplyTiming::NextTurn;
    }
    SelectionApplyTiming::Immediate
}

#[cfg(test)]
#[path = "model_catalog_tests.rs"]
mod tests;
