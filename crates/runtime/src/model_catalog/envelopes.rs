//! Protocol envelopes, pagination cursors, and bundled 10-model inventory (SUB-611 / SUB-628).

use super::{
    CatalogContractError, CatalogContractErrorCode, CatalogFreshness, CatalogOrigin, CatalogScope,
    CatalogUpdateReason, MODEL_CATALOG_DEFAULT_PAGE_LIMIT, MODEL_CATALOG_MAX_PAGE_LIMIT,
    MODEL_CATALOG_SCHEMA_VERSION, ModelCatalogEntry, ModelIdentity, ReasoningEffort,
    SelectionApplyTiming, ServiceTier, default_true, validate_nonempty, validate_schema_version,
};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeSet, sync::LazyLock};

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
    /// Ask the provider for the account's list first. Needs `scope.provider`.
    #[serde(default)]
    pub refresh: bool,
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

/// Why a provider's list is not a fresh one. Two causes never share a name.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ListFault {
    SignedOut,
    /// Signed in, on an account the provider gives no models.
    NotEligible,
    AllowanceExhausted,
    /// Signed in, and the short access token has run out. The next turn renews it.
    RenewalDue,
    /// The route runs on an explicit key or grant, whose list nobody has checked.
    UnverifiedRoute,
    /// The account changed while its list was on the way.
    AccountChanged,
    Unreachable,
    InvalidList,
    /// The kept list cannot be read.
    Damaged,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ModelListResponse {
    pub schema_version: String,
    pub scope: CatalogScope,
    pub revision: String,
    pub freshness: CatalogFreshness,
    pub origin: CatalogOrigin,
    /// Why the list is not a fresh one. Absent when it is, or when nobody asked.
    pub fault: Option<ListFault>,
    /// When the provider gave the list. Absent for the built-in one.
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
    pub fault: Option<ListFault>,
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

static RECORDS: LazyLock<Vec<ModelCatalogEntry>> = LazyLock::new(|| {
    let Ok(records) =
        serde_json::from_str::<Vec<ModelCatalogEntry>>(include_str!("../../schema/model_records.json"))
    else {
        panic!("invalid embedded model records");
    };
    assert!(records.iter().all(|entry| entry.validate().is_ok() && !entry.authorization.authorized));
    assert!(records.iter().all(|entry| {
        crate::model_routes::model(&entry.identity.provider_id, &entry.identity.model_id).is_some()
    }));
    for (id, provider) in crate::model_routes::providers() {
        let mut remaining: BTreeSet<_> = provider.model_ids().into_iter().collect();
        for entry in records.iter().filter(|entry| entry.identity.provider_id == id) {
            let model = entry.identity.model_id.as_str();
            assert!(remaining.remove(model), "duplicate or unknown model record: {id}/{model}");
            assert_eq!(entry.visibility.default, model == provider.default_model());
            if entry.visibility.default {
                assert!(!entry.visibility.hidden);
                assert_eq!(entry.visibility.lifecycle, super::ModelLifecycle::Active);
                let expected = match &provider.efforts {
                    crate::model_routes::Efforts::Supported { default, .. } => Some(*default),
                    _ => None,
                };
                assert_eq!(entry.efforts.default, expected);
            }
        }
        assert!(remaining.is_empty(), "missing model record for {id}");
    }
    records
});

/// Bundled non-authorizing inventory of all Core-recognized models (SUB-628). The published
/// table and `synth-code model matrix` read the same file.
pub fn bundled_documented_entries() -> Vec<ModelCatalogEntry> {
    RECORDS.clone()
}

const B64_TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

const B64_STANDARD: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// Standard base64, the alphabet of a `data:` URL.
pub(crate) fn b64_encode(input: &[u8]) -> String {
    encode_with(B64_STANDARD, input)
}

fn b64url_encode(input: &[u8]) -> String {
    encode_with(B64_TABLE, input)
}

fn encode_with(table: &[u8; 64], input: &[u8]) -> String {
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = u32::from(chunk[0]);
        let b1 = if chunk.len() > 1 { u32::from(chunk[1]) } else { 0 };
        let b2 = if chunk.len() > 2 { u32::from(chunk[2]) } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(char::from(table[((n >> 18) & 0x3f) as usize]));
        out.push(char::from(table[((n >> 12) & 0x3f) as usize]));
        out.push(if chunk.len() > 1 { char::from(table[((n >> 6) & 0x3f) as usize]) } else { '=' });
        out.push(if chunk.len() > 2 { char::from(table[(n & 0x3f) as usize]) } else { '=' });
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
