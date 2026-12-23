//! Deterministic structured JSON parsing for probe monitor stdout (SYN-6465).
//!
//! Strictly enforces `deny_unknown_fields`, rejects implicit coercion (e.g. `"0.0"` strings or
//! negative/float counts), and keeps `null` / `{"unavailable": "<reason>"}` distinct from `0.0`.
use super::super::model::{Observation, ObservationRefused, ProbeObservationError, SourceStatus};
use super::{PROBE_LABEL_CHARS_MAX, sanitize_line, sha256_hex};
use engine_core::limits::MONITOR_OBSERVATION_FIELDS_MAX;
use serde::de::{self, Deserialize, Deserializer, MapAccess, Visitor};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fmt::{self, Write as _};

/// Structured, verified output from a single probe invocation.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ProbeReading {
    pub(crate) observation: Observation,
    pub(crate) evidence_ref: Option<String>,
    pub(crate) unavailable_fields: BTreeMap<String, String>,
    pub(crate) unavailable_counts: BTreeMap<String, String>,
    pub(crate) output_sha256: String,
}

#[derive(Clone, Debug, PartialEq)]
enum ProbeMetricValue {
    Measured(f64),
    Unavailable { reason: String },
}

impl<'de> Deserialize<'de> for ProbeMetricValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct MetricVisitor;
        impl<'de> Visitor<'de> for MetricVisitor {
            type Value = ProbeMetricValue;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a finite number, null, or {\"unavailable\":\"<reason>\"}")
            }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
                Ok(ProbeMetricValue::Unavailable {
                    reason: "null".to_owned(),
                })
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                finite_metric(v as f64)
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                finite_metric(v as f64)
            }
            fn visit_f64<E: de::Error>(self, v: f64) -> Result<Self::Value, E> {
                finite_metric(v)
            }
            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                Ok(ProbeMetricValue::Unavailable {
                    reason: parse_unavailable_map(map)?,
                })
            }
        }
        deserializer.deserialize_any(MetricVisitor)
    }
}

fn finite_metric<E: de::Error>(value: f64) -> Result<ProbeMetricValue, E> {
    if !value.is_finite() {
        return Err(E::custom("metric_not_finite"));
    }
    Ok(ProbeMetricValue::Measured(if value == 0.0 {
        0.0
    } else {
        value
    }))
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ProbeCountValue {
    Measured(u64),
    Unavailable { reason: String },
}

impl<'de> Deserialize<'de> for ProbeCountValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct CountVisitor;
        impl<'de> Visitor<'de> for CountVisitor {
            type Value = ProbeCountValue;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a non-negative integer, null, or {\"unavailable\":\"<reason>\"}")
            }
            fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
                Ok(ProbeCountValue::Unavailable {
                    reason: "null".to_owned(),
                })
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> Result<Self::Value, E> {
                Ok(ProbeCountValue::Measured(v))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> Result<Self::Value, E> {
                u64::try_from(v)
                    .map(ProbeCountValue::Measured)
                    .map_err(|_| E::custom("count_negative"))
            }
            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                Ok(ProbeCountValue::Unavailable {
                    reason: parse_unavailable_map(map)?,
                })
            }
        }
        deserializer.deserialize_any(CountVisitor)
    }
}

fn parse_unavailable_map<'de, M: MapAccess<'de>>(mut map: M) -> Result<String, M::Error> {
    let mut reason: Option<String> = None;
    while let Some(key) = map.next_key::<String>()? {
        if key != "unavailable" {
            return Err(de::Error::custom(format!("unknown_unavailable_key:{key}")));
        }
        if reason.is_some() {
            return Err(de::Error::custom("duplicate_unavailable_key"));
        }
        let text: String = map.next_value()?;
        validate_label(&text, "unavailable").map_err(de::Error::custom)?;
        reason = Some(text);
    }
    reason.ok_or_else(|| de::Error::custom("missing_unavailable_reason"))
}

fn validate_label(text: &str, name: &str) -> Result<(), String> {
    if text.trim().is_empty() {
        return Err(format!("{name}_empty"));
    }
    if text.chars().count() > PROBE_LABEL_CHARS_MAX {
        return Err(format!("{name}_too_long"));
    }
    if text.chars().any(char::is_control) {
        return Err(format!("{name}_control_char"));
    }
    Ok(())
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct RawProbePayload {
    status: Option<SourceStatus>,
    fields: Option<BTreeMap<String, ProbeMetricValue>>,
    counts: Option<BTreeMap<String, ProbeCountValue>>,
    digest: Option<String>,
    shape: Option<String>,
    changed_at_ms: Option<u64>,
    evidence_ref: Option<String>,
}

/// Parse strict structured JSON probe stdout into a deterministic [`ProbeReading`].
pub(crate) fn parse_probe_output(
    stdout: &[u8],
    observed_at_ms: u64,
) -> Result<ProbeReading, ObservationRefused> {
    let malformed = |cause: String| ObservationRefused::ProbeFailed {
        error: ProbeObservationError::ProbeMalformedOutput { cause },
    };
    let text = std::str::from_utf8(stdout).map_err(|_| malformed("invalid_utf8".to_owned()))?;
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Err(malformed("empty_stdout".to_owned()));
    }
    let raw: RawProbePayload =
        serde_json::from_str(trimmed).map_err(|err| malformed(sanitize_line(&err.to_string())))?;
    if raw.status.is_none()
        && raw.fields.is_none()
        && raw.counts.is_none()
        && raw.digest.is_none()
        && raw.shape.is_none()
        && raw.changed_at_ms.is_none()
        && raw.evidence_ref.is_none()
    {
        return Err(malformed("empty_probe_object".to_owned()));
    }
    let mut fields = BTreeMap::new();
    let mut unavailable_fields = BTreeMap::new();
    for (key, value) in raw.fields.unwrap_or_default() {
        validate_label(&key, "field_name").map_err(malformed)?;
        match value {
            ProbeMetricValue::Measured(v) => {
                fields.insert(key, v);
            }
            ProbeMetricValue::Unavailable { reason } => {
                unavailable_fields.insert(key, reason);
            }
        }
    }
    let mut counts = BTreeMap::new();
    let mut unavailable_counts = BTreeMap::new();
    for (key, value) in raw.counts.unwrap_or_default() {
        validate_label(&key, "count_name").map_err(malformed)?;
        match value {
            ProbeCountValue::Measured(n) => {
                counts.insert(key, n);
            }
            ProbeCountValue::Unavailable { reason } => {
                unavailable_counts.insert(key, reason);
            }
        }
    }
    let total_entries =
        fields.len() + unavailable_fields.len() + counts.len() + unavailable_counts.len();
    if total_entries > MONITOR_OBSERVATION_FIELDS_MAX {
        return Err(ObservationRefused::TooManyEntries {
            max: MONITOR_OBSERVATION_FIELDS_MAX,
        });
    }
    if let Some(evidence_ref) = &raw.evidence_ref {
        validate_label(evidence_ref, "evidence_ref").map_err(malformed)?;
    }
    if let Some(digest) = &raw.digest {
        validate_label(digest, "digest").map_err(malformed)?;
    }
    let shape = match raw.shape {
        Some(explicit) => {
            if explicit.chars().count() > PROBE_LABEL_CHARS_MAX
                || explicit.chars().any(char::is_control)
            {
                return Err(malformed("shape_invalid".to_owned()));
            }
            explicit
        }
        None => default_shape(&fields, &unavailable_fields, &counts, &unavailable_counts),
    };
    let status = raw.status.unwrap_or(SourceStatus::Running);
    let digest = raw.digest.unwrap_or_else(|| {
        canonical_probe_digest(
            status,
            &shape,
            raw.evidence_ref.as_deref(),
            &fields,
            &unavailable_fields,
            &counts,
            &unavailable_counts,
        )
    });
    let observation = Observation {
        digest,
        changed_at_ms: raw.changed_at_ms.unwrap_or(observed_at_ms),
        fields,
        counts,
        shape,
        status,
        producer_disposition: None,
        disposition_label: None,
        source_evidence: None,
        measurement_state: BTreeMap::new(),
        reason: None,
    };
    observation.check()?;
    Ok(ProbeReading {
        observation,
        evidence_ref: raw.evidence_ref,
        unavailable_fields,
        unavailable_counts,
        output_sha256: sha256_hex(trimmed.as_bytes()),
    })
}

fn default_shape(
    fields: &BTreeMap<String, f64>,
    unavailable_fields: &BTreeMap<String, String>,
    counts: &BTreeMap<String, u64>,
    unavailable_counts: &BTreeMap<String, String>,
) -> String {
    let mut keys: Vec<&str> = fields
        .keys()
        .chain(unavailable_fields.keys())
        .chain(counts.keys())
        .chain(unavailable_counts.keys())
        .map(String::as_str)
        .collect();
    keys.sort_unstable();
    keys.dedup();
    keys.join(",")
}

fn status_tag(status: SourceStatus) -> &'static str {
    match status {
        SourceStatus::Unknown => "unknown",
        SourceStatus::Running => "running",
        SourceStatus::Finished => "finished",
        SourceStatus::Failed => "failed",
    }
}

fn canonical_probe_digest(
    status: SourceStatus,
    shape: &str,
    evidence_ref: Option<&str>,
    fields: &BTreeMap<String, f64>,
    unavailable_fields: &BTreeMap<String, String>,
    counts: &BTreeMap<String, u64>,
    unavailable_counts: &BTreeMap<String, String>,
) -> String {
    let mut hasher = Sha256::new();
    hasher.update(b"synth.probe.obs.v1\n");
    hasher.update(format!("s:{}\n", status_tag(status)).as_bytes());
    hasher.update(format!("h:{}:{shape}\n", shape.len()).as_bytes());
    match evidence_ref {
        Some(reference) => hasher.update(format!("e:{}:{reference}\n", reference.len()).as_bytes()),
        None => hasher.update(b"e:none\n"),
    }
    for (k, &v) in fields {
        let bits = if v == 0.0 {
            0.0_f64.to_bits()
        } else {
            v.to_bits()
        };
        hasher.update(format!("f:{}:{k}={bits:016x}\n", k.len()).as_bytes());
    }
    for (k, r) in unavailable_fields {
        hasher.update(format!("uf:{}:{k}={}:{r}\n", k.len(), r.len()).as_bytes());
    }
    for (k, &c) in counts {
        hasher.update(format!("c:{}:{k}={c}\n", k.len()).as_bytes());
    }
    for (k, r) in unavailable_counts {
        hasher.update(format!("uc:{}:{k}={}:{r}\n", k.len(), r.len()).as_bytes());
    }
    let digest = hasher.finalize();
    let mut out = String::with_capacity(7 + digest.len() * 2);
    out.push_str("sha256:");
    for byte in digest {
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}
