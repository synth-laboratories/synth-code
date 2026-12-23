//! Public research timeline envelope. A field is only emitted when explicitly declared here.

use crate::history_contract::{DurableEvent, HistorySchema};
use crate::run_facts::RUN_FINISHED;
use serde::{Deserialize, Deserializer, Serialize};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PublicEvent {
    schema: HistorySchema,
    version: u16,
    id: String,
    event_id: String,
    run: String,
    pub(crate) seq: u64,
    kind: String,
    kind_version: u16,
    payload: PublicPayload,
    at: String,
    committed_at: String,
    actor: (),
    turn: (),
    cause: u64,
    profile: Option<String>,
    operation: (),
}

impl From<DurableEvent> for PublicEvent {
    fn from(event: DurableEvent) -> Self {
        let payload = PublicPayload::for_event(&event);
        Self {
            schema: event.schema,
            version: event.version,
            id: event.id,
            event_id: event.event_id,
            run: event.run,
            seq: event.seq,
            kind: event.kind,
            kind_version: event.kind_version,
            payload,
            at: event.at,
            committed_at: event.committed_at,
            actor: (),
            turn: (),
            cause: event.cause,
            profile: event.profile.filter(|profile| profile_digest(profile)),
            operation: (),
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum PublicRunOutcome {
    Completed,
    Cancelled,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
enum PublicPayload {
    RunFinished { outcome: PublicRunOutcome },
    Source(Box<PublicSource>),
    Compacted(PublicCompaction),
    Hidden {},
}

impl PublicPayload {
    fn for_event(event: &DurableEvent) -> Self {
        match event.kind.as_str() {
            RUN_FINISHED => event
                .payload
                .get("outcome")
                .and_then(|outcome| outcome.decode::<PublicRunOutcome>().ok())
                .map_or(Self::Hidden {}, |outcome| Self::RunFinished { outcome }),
            "source.fact" => PublicSource::from_event(event)
                .map_or(Self::Hidden {}, |source| Self::Source(Box::new(source))),
            crate::compaction::CONTEXT_COMPACTED => PublicCompaction::from_event(event)
                .map_or(Self::Hidden {}, Self::Compacted),
            _ => Self::Hidden {},
        }
    }
}

/// Token figures only: the recap blob and the released provider thread stay private.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PublicCompaction {
    role: String,
    estimated_tokens_before: u64,
    estimated_tokens_after: u64,
    context_window_tokens: u64,
}

impl PublicCompaction {
    fn from_event(event: &DurableEvent) -> Option<Self> {
        let fields = &event.payload;
        Some(Self {
            role: fields.get("role")?.as_str()?.to_owned(),
            estimated_tokens_before: fields.get("estimated_tokens_before")?.as_u64()?,
            estimated_tokens_after: fields.get("estimated_tokens_after")?.as_u64()?,
            context_window_tokens: fields.get("context_window_tokens")?.as_u64()?,
        })
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PublicSource {
    source: String,
    dialect: String,
    dialect_version: u32,
    kind: String,
    payload: PublicSourcePayload,
}

#[derive(Deserialize, Serialize)]
#[serde(untagged)]
enum PublicSourcePayload {
    Paired(PublicGrade),
    Panel(PublicPanel),
}

#[derive(Deserialize, Serialize)]
struct PublicGrade {
    pair: crate::research::Pair,
    profile: String,
}

#[derive(Deserialize, Serialize)]
struct PublicPanel {
    #[serde(skip_serializing_if = "Option::is_none")]
    grade: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    choice: Option<String>,
    #[serde(
        default,
        deserialize_with = "present_delta",
        skip_serializing_if = "Option::is_none"
    )]
    delta: Option<Option<f64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    visual: Option<String>,
}

fn present_delta<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<Option<f64>>, D::Error> {
    Option::<f64>::deserialize(deserializer).map(Some)
}

fn profile_digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

impl PublicSource {
    fn from_event(event: &DurableEvent) -> Option<Self> {
        use crate::surface::native::{PAIRED_GRADE, PANEL_REVISED};

        let fields = &event.payload;
        let source = fields.get("source")?.as_str()?;
        let dialect = fields.get("dialect")?.as_str()?;
        let kind = fields.get("kind")?.as_str()?;
        let version = fields.get("dialect_version")?.as_u64()?;
        let payload = fields.get("payload")?;
        // Matching only the event kind would let an unrelated source publish
        // data through the public viewer. All four identity fields are required.
        let (source, dialect, kind, payload) = match (source, dialect, kind, version) {
            ("native-experiment", "experiment", PAIRED_GRADE, 1) => {
                let grade = payload.decode::<PublicGrade>().ok()?;
                if !profile_digest(&grade.profile) {
                    return None;
                }
                (
                    "native-experiment",
                    "experiment",
                    PAIRED_GRADE,
                    PublicSourcePayload::Paired(grade),
                )
            }
            ("native-research", "research", PANEL_REVISED, 1) => {
                let panel = payload.decode::<PublicPanel>().ok()?;
                (
                    "native-research",
                    "research",
                    PANEL_REVISED,
                    PublicSourcePayload::Panel(panel),
                )
            }
            _ => return None,
        };
        Some(Self {
            source: source.to_owned(),
            dialect: dialect.to_owned(),
            kind: kind.to_owned(),
            dialect_version: 1,
            payload,
        })
    }
}

#[cfg(test)]
#[expect(
    clippy::disallowed_types,
    reason = "the redaction oracle injects exact and malformed source wire envelopes"
)]
mod tests {
    use super::*;
    use anyhow::Result;
    use serde_json::{Value, json};

    fn source(fields: Value) -> Result<DurableEvent> {
        Ok(serde_json::from_value(json!({
            "schema":"synth-code.v2", "version":2, "id":"run/2", "event_id":"run/2",
            "run":"run", "seq":2, "kind":"source.fact", "kind_version":1,
            "payload":fields, "at":"when", "committed_at":"when",
            "actor":"hidden", "actor_ref":{"kind":"agent","id":"hidden"},
            "turn":"hidden", "subject":{"kind":"node","id":"hidden"},
            "cause_ref":{"kind":"turn","id":"hidden"}, "cause":1, "profile":null,
            "operation":"hidden", "history_change":null, "links":[{"target":"hidden"}],
        }))?)
    }

    #[test]
    fn research_viewer_requires_exact_source_dialect_kind_and_version() -> Result<()> {
        let eligible = json!({
            "source":"native-research",
            "dialect":"research",
            "kind":crate::surface::native::PANEL_REVISED,
            "dialect_version":1,
            "payload":{"grade":7,"visual":"measurement_status","delta":null,"summary":"hidden"},
        });
        for (field, impostor) in [
            ("source", json!("arbitrary-research")),
            ("dialect", json!("experiment")),
            ("kind", json!(crate::surface::native::NOTE_REVISED)),
            ("dialect_version", json!(2)),
        ] {
            let mut fields = eligible.clone();
            fields[field] = impostor;
            let public = serde_json::to_value(PublicEvent::from(source(fields)?))?;
            assert_eq!(public["payload"], json!({}), "leaked through {field}");
        }
        let public = serde_json::to_value(PublicEvent::from(source(eligible)?))?;
        assert_eq!(
            public["payload"]["payload"],
            json!({
                "grade":7, "visual":"measurement_status", "delta":null,
            })
        );
        for key in ["actor", "turn", "operation"] {
            assert_eq!(public.get(key), Some(&Value::Null));
        }
        for key in [
            "actor_ref",
            "subject",
            "cause_ref",
            "history_change",
            "links",
        ] {
            assert!(public.get(key).is_none(), "leaked {key}");
        }
        Ok(())
    }

    #[test]
    fn context_compaction_publishes_token_figures_only() -> Result<()> {
        let mut event = source(json!({
            "role":"core", "through":1, "summary_blob":{"sha256":"a".repeat(64),"bytes":3},
            "estimated_tokens_before":900, "estimated_tokens_after":40,
            "context_window_tokens":1000, "trigger_tokens":800,
            "usage_source":"provider_last", "thread_released":"thread-private"
        }))?;
        event.kind = crate::compaction::CONTEXT_COMPACTED.to_owned();
        let public = serde_json::to_value(PublicEvent::from(event))?;
        assert_eq!(
            public["payload"],
            json!({
                "role":"core", "estimated_tokens_before":900, "estimated_tokens_after":40,
                "context_window_tokens":1000,
            })
        );
        let round_trip: PublicEvent = serde_json::from_value(public)?;
        assert_eq!(round_trip.seq, 2);
        Ok(())
    }

    #[test]
    fn scoped_profile_requires_a_revision_digest() -> Result<()> {
        let fields = json!({});
        let mut event = source(fields.clone())?;
        event.profile = Some("private profile contents".into());
        let public = serde_json::to_value(PublicEvent::from(event))?;
        assert_eq!(public.get("profile"), Some(&Value::Null));

        let mut event = source(fields)?;
        let digest = "a".repeat(64);
        event.profile = Some(digest.clone());
        let public = serde_json::to_value(PublicEvent::from(event))?;
        assert_eq!(public["profile"], digest);
        Ok(())
    }

    #[test]
    fn malformed_nested_public_field_fails_closed() -> Result<()> {
        let panel = source(json!({
            "source":"native-research",
            "dialect":"research",
            "kind":crate::surface::native::PANEL_REVISED,
            "dialect_version":1,
            "payload":{"visual":{"private":"hidden"}},
        }))?;
        let public = serde_json::to_value(PublicEvent::from(panel))?;
        assert_eq!(public["payload"], json!({}));
        Ok(())
    }
}
