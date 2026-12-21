//! Protocol envelopes, pagination cursors, and bundled 10-model inventory (SUB-611 / SUB-628).

use super::{
    AuthoritySource, AvailabilityReason, CatalogContractError, CatalogContractErrorCode,
    CatalogFreshness, CatalogOrigin, CatalogScope, CatalogUpdateReason, CommercialMetadata,
    DispatchAuthorization, EffortSupport, FeatureSupport, FundingSource,
    MODEL_CATALOG_DEFAULT_PAGE_LIMIT, MODEL_CATALOG_MAX_PAGE_LIMIT, MODEL_CATALOG_SCHEMA_VERSION,
    Modality, ModalitySupport, ModelCatalogEntry, ModelIdentity, ModelLifecycle, ModelLimits,
    PickerVisibility, ReasoningEffort, SelectionApplyTiming, ServiceTier, ServiceTierSupport,
    SupportState, default_true, validate_nonempty, validate_schema_version,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

const CURSOR_BYTES_MAX: usize = 2048;

fn default_schema_version() -> String {
    MODEL_CATALOG_SCHEMA_VERSION.to_owned()
}

fn default_page_limit() -> u32 {
    MODEL_CATALOG_DEFAULT_PAGE_LIMIT
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelListRequest {
    #[serde(default = "default_schema_version")]
    pub schema_version: String,
    #[serde(default)]
    pub scope: CatalogScope,
    #[serde(default)]
    pub include_hidden: bool,
    #[serde(default = "default_true")]
    pub include_unavailable: bool,
    #[serde(default)]
    pub cursor: Option<String>,
    #[serde(default = "default_page_limit")]
    pub limit: u32,
}

impl ModelListRequest {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        validate_schema_version(&self.schema_version)?;
        self.scope.validate()?;
        if self.limit == 0 || self.limit > MODEL_CATALOG_MAX_PAGE_LIMIT {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::InvalidValue,
                "limit",
                format!("limit must be in 1..={MODEL_CATALOG_MAX_PAGE_LIMIT}"),
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelListResponse {
    pub schema_version: String,
    pub scope: CatalogScope,
    pub revision: String,
    pub freshness: CatalogFreshness,
    pub origin: CatalogOrigin,
    pub observed_at: Option<String>,
    pub expires_at: Option<String>,
    pub models: Vec<ModelCatalogEntry>,
    pub next_cursor: Option<String>,
    pub total_count: usize,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelInspectRequest {
    #[serde(default = "default_schema_version")]
    pub schema_version: String,
    #[serde(default)]
    pub scope: CatalogScope,
    pub provider_id: String,
    pub model_id: String,
}

impl ModelInspectRequest {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        validate_schema_version(&self.schema_version)?;
        self.scope.validate()?;
        validate_nonempty(&self.provider_id, "provider_id")?;
        validate_nonempty(&self.model_id, "model_id")?;
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelInspectResponse {
    pub schema_version: String,
    pub scope: CatalogScope,
    pub revision: String,
    pub freshness: CatalogFreshness,
    pub origin: CatalogOrigin,
    pub observed_at: Option<String>,
    pub expires_at: Option<String>,
    pub model: ModelCatalogEntry,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelSelectRequest {
    #[serde(default = "default_schema_version")]
    pub schema_version: String,
    #[serde(default)]
    pub scope: CatalogScope,
    pub provider_id: String,
    pub model_id: String,
    #[serde(default)]
    pub effort: Option<ReasoningEffort>,
    #[serde(default)]
    pub service_tier: Option<ServiceTier>,
    #[serde(default)]
    pub expected_revision: Option<String>,
    #[serde(default = "default_true")]
    pub preserve_history_identity: bool,
}

impl ModelSelectRequest {
    pub fn validate(&self) -> Result<(), CatalogContractError> {
        validate_schema_version(&self.schema_version)?;
        self.scope.validate()?;
        validate_nonempty(&self.provider_id, "provider_id")?;
        validate_nonempty(&self.model_id, "model_id")?;
        if let Some(rev) = self.expected_revision.as_deref() {
            validate_nonempty(rev, "expected_revision")?;
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelSelectResponse {
    pub schema_version: String,
    pub scope: CatalogScope,
    pub revision: String,
    pub provider_id: String,
    pub model_id: String,
    pub effort: Option<ReasoningEffort>,
    pub service_tier: Option<ServiceTier>,
    pub applied: SelectionApplyTiming,
    pub previous_provider_id: Option<String>,
    pub previous_model_id: Option<String>,
    pub history_preserved: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
pub struct ModelUpdatedEvent {
    pub schema_version: String,
    pub scope: CatalogScope,
    pub revision: String,
    pub previous_revision: Option<String>,
    pub freshness: CatalogFreshness,
    pub origin: CatalogOrigin,
    pub observed_at: String,
    pub expires_at: Option<String>,
    pub reason: CatalogUpdateReason,
    #[serde(default)]
    pub added: Vec<ModelIdentity>,
    #[serde(default)]
    pub removed: Vec<ModelIdentity>,
    #[serde(default)]
    pub changed: Vec<ModelIdentity>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct CursorPayload {
    r: String,
    k: (String, u8, u8, String),
}

pub fn encode_cursor(
    revision: &str,
    sort_key: (String, u8, u8, String),
) -> Result<String, CatalogContractError> {
    let raw = serde_json::to_vec(&CursorPayload {
        r: revision.to_owned(),
        k: sort_key,
    })
    .map_err(|err| {
        CatalogContractError::new(
            CatalogContractErrorCode::InvalidCursor,
            "cursor",
            err.to_string(),
        )
    })?;
    Ok(b64url_encode(&raw))
}

pub fn decode_cursor(
    cursor: &str,
    expected_revision: &str,
) -> Result<(String, u8, u8, String), CatalogContractError> {
    if cursor.is_empty() || cursor.len() > CURSOR_BYTES_MAX {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::InvalidCursor,
            "cursor",
            "cursor length out of bounds",
        ));
    }
    let bytes = b64url_decode(cursor).ok_or_else(|| {
        CatalogContractError::new(
            CatalogContractErrorCode::InvalidCursor,
            "cursor",
            "malformed base64url cursor",
        )
    })?;
    let payload: CursorPayload = serde_json::from_slice(&bytes).map_err(|_| {
        CatalogContractError::new(
            CatalogContractErrorCode::InvalidCursor,
            "cursor",
            "malformed cursor payload",
        )
    })?;
    if payload.r != expected_revision {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::RevisionMismatch,
            "cursor",
            "cursor revision mismatch",
        ));
    }
    Ok(payload.k)
}

pub fn paginate_entries(
    entries: Vec<ModelCatalogEntry>,
    revision: &str,
    provider_filter: Option<&str>,
    include_hidden: bool,
    include_unavailable: bool,
    cursor: Option<&str>,
    limit: u32,
) -> Result<(Vec<ModelCatalogEntry>, Option<String>, usize), CatalogContractError> {
    if limit == 0 || limit > MODEL_CATALOG_MAX_PAGE_LIMIT {
        return Err(CatalogContractError::new(
            CatalogContractErrorCode::InvalidValue,
            "limit",
            "limit out of bounds",
        ));
    }
    let mut seen = BTreeSet::new();
    let mut filtered = Vec::with_capacity(entries.len());
    for entry in entries {
        entry.validate()?;
        if !seen.insert((entry.identity.provider_id.clone(), entry.identity.model_id.clone())) {
            return Err(CatalogContractError::new(
                CatalogContractErrorCode::DuplicateModelIdentity,
                "models",
                "duplicate (provider_id, model_id)",
            ));
        }
        if provider_filter.is_some_and(|p| p != entry.identity.provider_id) {
            continue;
        }
        if !include_hidden && entry.visibility.hidden {
            continue;
        }
        if !include_unavailable && !entry.authorization.authorized {
            continue;
        }
        filtered.push(entry);
    }
    filtered.sort_by_key(ModelCatalogEntry::sort_key);
    let total = filtered.len();
    let after = cursor
        .map(|raw| decode_cursor(raw, revision))
        .transpose()?;
    let remaining: Vec<ModelCatalogEntry> = filtered
        .into_iter()
        .filter(|entry| after.as_ref().is_none_or(|key| entry.sort_key() > *key))
        .collect();
    let take = limit as usize;
    let has_more = remaining.len() > take;
    let page: Vec<ModelCatalogEntry> = remaining.into_iter().take(take).collect();
    let next_cursor = match (has_more, page.last()) {
        (true, Some(last)) => Some(encode_cursor(revision, last.sort_key())?),
        _ => None,
    };
    Ok((page, next_cursor, total))
}

/// Bundled non-authorizing inventory of all 10 Core-recognized models (SUB-628).
pub fn bundled_documented_entries() -> Vec<ModelCatalogEntry> {
    use Modality as M;
    use ReasoningEffort as E;
    let openai_picker = Some(vec![E::Low, E::Medium, E::High, E::Xhigh]);
    let mk = |provider: &str,
              model: &str,
              display: &str,
              default: bool,
              lifecycle: ModelLifecycle,
              context: u64,
              max_in: Option<u64>,
              max_out: u64,
              compact_at: Option<u64>,
              long_ctx: Option<u64>,
              send_limit: bool,
              inputs: Vec<Modality>,
              efforts: Option<Vec<ReasoningEffort>>,
              default_effort: Option<ReasoningEffort>,
              rejected: Vec<ReasoningEffort>| ModelCatalogEntry {
        identity: ModelIdentity {
            provider_id: provider.to_owned(),
            model_id: model.to_owned(),
            snapshot_id: None,
            alias_of: None,
        },
        display_name: display.to_owned(),
        description: None,
        visibility: PickerVisibility {
            hidden: lifecycle == ModelLifecycle::ShutDown,
            default,
            lifecycle,
            retirement: None,
        },
        authorization: DispatchAuthorization {
            authorized: false,
            availability: match lifecycle {
                ModelLifecycle::ShutDown => AvailabilityReason::ShutDown,
                ModelLifecycle::Deprecated => AvailabilityReason::Deprecated,
                ModelLifecycle::Active => AvailabilityReason::Unavailable,
            },
            authority_source: AuthoritySource::ProviderAdvisory,
            reason_detail: Some("bundled documentation does not grant route eligibility".to_owned()),
            grant_scope: None,
        },
        efforts: EffortSupport { supported: efforts, default: default_effort, rejected },
        service_tiers: ServiceTierSupport {
            supported: Some(vec![ServiceTier::Standard]),
            default: Some(ServiceTier::Standard),
        },
        modalities: ModalitySupport { inputs: Some(inputs), outputs: Some(vec![M::Text]) },
        features: FeatureSupport {
            streaming: if provider == "chatgpt-subscription" { SupportState::Supported } else { SupportState::Unknown },
            tool_calling: if provider == "chatgpt-subscription" { SupportState::Supported } else { SupportState::Unknown },
            structured_output: if provider == "chatgpt-subscription" { SupportState::Supported } else { SupportState::Unknown },
            parallel_tool_calls: SupportState::Unsupported,
        },
        limits: ModelLimits {
            context_tokens: Some(context),
            max_input_tokens: max_in,
            max_output_tokens: Some(max_out),
            step_output_tokens: Some(12_288),
            auto_compaction_threshold_tokens: compact_at,
            long_context_threshold_tokens: long_ctx,
            wire_enforces_output_limit: if send_limit { SupportState::Supported } else { SupportState::Unsupported },
        },
        commercial: CommercialMetadata {
            funding_source: if provider == "chatgpt-subscription" {
                FundingSource::ChatgptSubscription
            } else {
                FundingSource::Unknown
            },
            price_units: None,
            privacy_policy_ref: None,
        },
    };
    vec![
        mk("inkling-2-mini", "inkling-2-mini", "Inkling 2 Mini", true, ModelLifecycle::Active, 262_144, None, 32_768, Some(196_608), None, true, vec![M::Text], Some(vec![E::None, E::Low, E::Medium, E::High, E::Xhigh]), None, vec![]),
        mk("inkling-2-mini", "ember-1.1", "Ember 1.1", false, ModelLifecycle::Active, 1_048_576, None, 524_288, None, None, true, vec![M::Text, M::Image, M::Video, M::Audio, M::Pdf], Some(vec![E::Minimal, E::Low, E::Medium, E::High, E::Xhigh, E::Max]), Some(E::Max), vec![E::None]),
        mk("chatgpt-subscription", "gpt-6.3-astra", "GPT-6.3 Astra", false, ModelLifecycle::Active, 1_050_000, Some(922_000), 128_000, None, None, false, vec![M::Text, M::Image, M::Audio], Some(vec![E::Low, E::Medium, E::High, E::Xhigh, E::Max]), None, vec![E::None]),
        mk("chatgpt-subscription", "gpt-6.2-sol", "GPT-6.2 Sol", true, ModelLifecycle::Active, 1_050_000, Some(922_000), 128_000, None, None, false, vec![M::Text, M::Image], None, None, vec![E::None]),
        mk("chatgpt-subscription", "gpt-6.1-terra", "GPT-6.1 Terra", false, ModelLifecycle::Active, 1_050_000, None, 128_000, None, None, false, vec![M::Text, M::Image], Some(vec![E::None, E::Low, E::Medium, E::High, E::Xhigh, E::Max]), Some(E::Medium), vec![]),
        mk("chatgpt-subscription", "gpt-6-luna", "GPT-6 Luna", false, ModelLifecycle::Active, 1_050_000, None, 128_000, None, None, false, vec![M::Text, M::Image], Some(vec![E::None, E::Low, E::Medium, E::High, E::Xhigh, E::Max]), Some(E::Medium), vec![]),
        mk("chatgpt-subscription", "gpt-5.4", "GPT-5.4", false, ModelLifecycle::Active, 1_050_000, None, 128_000, None, Some(272_000), false, vec![M::Text, M::Image], Some(vec![E::None, E::Low, E::Medium, E::High, E::Xhigh]), Some(E::None), vec![]),
        mk("chatgpt-subscription", "gpt-5.3-codex", "GPT-5.3 Codex", false, ModelLifecycle::Deprecated, 400_000, None, 128_000, None, None, false, vec![M::Text, M::Image], openai_picker.clone(), None, vec![]),
        mk("chatgpt-subscription", "gpt-5.2-codex", "GPT-5.2 Codex", false, ModelLifecycle::ShutDown, 400_000, None, 128_000, None, None, false, vec![M::Text, M::Image], openai_picker, None, vec![]),
        mk("chatgpt-subscription", "gpt-5-mini", "GPT-5 Mini", false, ModelLifecycle::ShutDown, 400_000, None, 128_000, None, None, false, vec![M::Text, M::Image], None, None, vec![]),
    ]
}

const B64_TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

fn b64url_encode(input: &[u8]) -> String {
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = u32::from(chunk[0]);
        let b1 = if chunk.len() > 1 { u32::from(chunk[1]) } else { 0 };
        let b2 = if chunk.len() > 2 { u32::from(chunk[2]) } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(char::from(B64_TABLE[((n >> 18) & 0x3f) as usize]));
        out.push(char::from(B64_TABLE[((n >> 12) & 0x3f) as usize]));
        out.push(if chunk.len() > 1 { char::from(B64_TABLE[((n >> 6) & 0x3f) as usize]) } else { '=' });
        out.push(if chunk.len() > 2 { char::from(B64_TABLE[(n & 0x3f) as usize]) } else { '=' });
    }
    out
}

fn b64url_val(byte: u8) -> Option<u8> {
    match byte {
        b'A'..=b'Z' => Some(byte - b'A'),
        b'a'..=b'z' => Some(byte - b'a' + 26),
        b'0'..=b'9' => Some(byte - b'0' + 52),
        b'-' => Some(62),
        b'_' => Some(63),
        _ => None,
    }
}

fn b64url_decode(input: &str) -> Option<Vec<u8>> {
    let bytes = input.as_bytes();
    if bytes.len() & 3 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity((bytes.len() / 4) * 3);
    for chunk in bytes.chunks_exact(4) {
        let a = b64url_val(chunk[0])?;
        let b = b64url_val(chunk[1])?;
        out.push((a << 2) | (b >> 4));
        if chunk[2] != b'=' {
            let c = b64url_val(chunk[2])?;
            out.push((b << 4) | (c >> 2));
            if chunk[3] != b'=' {
                let d = b64url_val(chunk[3])?;
                out.push((c << 6) | d);
            }
        } else if chunk[3] != b'=' {
            return None;
        }
    }
    Some(out)
}
