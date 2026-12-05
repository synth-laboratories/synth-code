//! Registered facts emitted by the built-in product command handlers.
use anyhow::{Context, Result};
use rusqlite::Transaction;
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

use super::schema::{
    JsonType::{Integer, Object, String as Text},
    PluginData, Schema,
};
use super::source::{NativeFact, Registration, record_native};
use crate::run_facts::{ActorRef, CauseRef};

pub(crate) const CONSTRAINT: &str = "tanha.constraint.recorded";
pub(crate) const PAIRED_GRADE: &str = "experiment.paired_grade.recorded";
pub(crate) const RECOMMENDATION: &str = "research.recommendation.recorded";
pub(crate) const POLICY_SELECTED: &str = "research.policy.selected";
pub(crate) const PANEL_REVISED: &str = "research.panel.revised";
pub(crate) const NOTE_REVISED: &str = "research.note.revised";
pub(crate) const SWARM_REQUEST: &str = "swarms.request.recorded";
pub(crate) const SWARM_RESULT: &str = "swarms.result.recorded";

pub(crate) fn is_native_source(source: &str) -> bool {
    source.starts_with("native-")
}

pub(crate) fn record_kind(fact: &crate::protocol::Fact) -> &'static str {
    use crate::protocol::Fact;
    match fact {
        Fact::Attention => "research.attention.recorded",
        Fact::Artifact => "artifacts.publication.recorded",
        Fact::Index => "index.observation.recorded",
        Fact::SwarmRequest => SWARM_REQUEST,
        Fact::SwarmResult => SWARM_RESULT,
        Fact::Correction => "pressure.correction.recorded",
        Fact::Constraint => CONSTRAINT,
        Fact::Observation => "experiment.observation.recorded",
        Fact::Recommendation => RECOMMENDATION,
        Fact::Decision => "research.decision.recorded",
    }
}

pub(crate) fn revise_kind(kind: &str) -> Result<&'static str> {
    Ok(match kind {
        "pressure.correction" => "pressure.correction.revised",
        "pressure.decision" => "pressure.decision.revised",
        "tanha.constraint" => "tanha.constraint.revised",
        "tanha.standard" => "tanha.standard.revised",
        "tanha.contract" => "tanha.contract.revised",
        "research.question" => "research.question.revised",
        "research.interpretation" => "research.interpretation.revised",
        "research.thread" => "research.thread.revised",
        "research.hypothesis" => "research.hypothesis.revised",
        "research.concern" => "research.concern.revised",
        "experiment.observation" => "experiment.observation.revised",
        "experiment.trial" => "experiment.trial.revised",
        "skill.pin" => "skill.pin.revised",
        _ => anyhow::bail!("native_document_kind_unregistered"),
    })
}

pub(crate) fn append(
    tx: &Transaction<'_>,
    run: &str,
    kind: &str,
    cause: i64,
    payload: impl Serialize,
    actor: ActorRef<'_>,
    turn: Option<&str>,
) -> Result<i64> {
    let (plugin, dialect, facts) = catalog(kind)?;
    let registration = Registration::built_in(plugin, dialect, facts)?;
    let payload = PluginData::from_serializable(payload)?;
    let identity = payload.identity();
    let hash = Sha256::digest(serde_json::to_vec(&(kind, cause, identity, &payload))?);
    let id = format!("{hash:x}");
    let cause_ref = turn.map_or(CauseRef::System("native_domain_fact"), CauseRef::Turn);
    record_native(
        tx,
        run,
        &registration,
        NativeFact {
            cause,
            id: &id,
            kind,
            payload,
            actor,
            cause_ref,
            turn,
        },
    )
}

fn catalog(kind: &str) -> Result<(&'static str, &'static str, BTreeMap<String, Schema>)> {
    let domain = kind
        .split('.')
        .next()
        .context("native_fact_domain_required")?;
    let (plugin, dialect, facts) = match domain {
        "tanha" => (
            "memory",
            "tanha",
            BTreeMap::from([
                (CONSTRAINT.into(), summary_schema()),
                ("tanha.constraint.revised".into(), document_schema()),
                ("tanha.standard.revised".into(), document_schema()),
                ("tanha.contract.revised".into(), document_schema()),
            ]),
        ),
        "experiment" => (
            "research",
            "experiment",
            BTreeMap::from([
                ("experiment.observation.recorded".into(), summary_schema()),
                ("experiment.observation.revised".into(), document_schema()),
                ("experiment.trial.revised".into(), document_schema()),
                (
                    PAIRED_GRADE.into(),
                    Schema::object(&[("id", Text), ("pair", Object), ("profile", Text)]),
                ),
            ]),
        ),
        "research" if is_research_document(kind) => (
            "memory",
            "research-documents",
            BTreeMap::from([
                ("research.question.revised".into(), document_schema()),
                ("research.interpretation.revised".into(), document_schema()),
                ("research.thread.revised".into(), document_schema()),
                ("research.hypothesis.revised".into(), document_schema()),
                ("research.concern.revised".into(), document_schema()),
            ]),
        ),
        "research" => (
            "research",
            "research",
            BTreeMap::from([
                ("research.attention.recorded".into(), summary_schema()),
                ("research.decision.recorded".into(), summary_schema()),
                (RECOMMENDATION.into(), Schema::object(&[("summary", Text)])),
                (
                    POLICY_SELECTED.into(),
                    Schema::object(&[
                        ("summary", Text),
                        ("grade", Integer),
                        ("profile", Text),
                        ("choice", Text),
                    ]),
                ),
                (
                    PANEL_REVISED.into(),
                    Schema::object(&[
                        ("summary", Text),
                        ("grade", Integer),
                        ("profile", Text),
                        ("visual", Text),
                    ]),
                ),
                (
                    NOTE_REVISED.into(),
                    Schema::object(&[("summary", Text), ("machine", Text), ("profile", Text)]),
                ),
            ]),
        ),
        "pressure" => (
            "memory",
            "pressure",
            BTreeMap::from([
                ("pressure.correction.recorded".into(), summary_schema()),
                ("pressure.correction.revised".into(), document_schema()),
                ("pressure.decision.revised".into(), document_schema()),
            ]),
        ),
        "skill" => (
            "skills",
            "skill",
            BTreeMap::from([("skill.pin.revised".into(), document_schema())]),
        ),
        "index" => (
            "research",
            "index",
            BTreeMap::from([("index.observation.recorded".into(), summary_schema())]),
        ),
        "artifacts" => (
            "memory",
            "artifacts",
            BTreeMap::from([("artifacts.publication.recorded".into(), summary_schema())]),
        ),
        "swarms" => (
            "swarms",
            "swarms",
            BTreeMap::from([
                (SWARM_REQUEST.into(), summary_schema()),
                (SWARM_RESULT.into(), summary_schema()),
            ]),
        ),
        "hillclimb" => ("hillclimb", "hillclimb", hillclimb_schemas()),
        _ => anyhow::bail!("native_fact_domain_unregistered"),
    };
    Ok((plugin, dialect, facts))
}

fn is_research_document(kind: &str) -> bool {
    matches!(
        kind,
        "research.question.revised"
            | "research.interpretation.revised"
            | "research.thread.revised"
            | "research.hypothesis.revised"
            | "research.concern.revised"
    )
}

fn summary_schema() -> Schema {
    Schema::object(&[("id", Text), ("summary", Text)]).closed()
}

fn document_schema() -> Schema {
    Schema::object(&[
        ("document", Text),
        ("scope", Text),
        ("revision", Integer),
        ("summary", Text),
        ("author", Text),
    ])
    .optional("operation", Schema::scalar(Text))
    .optional("supersedes", Schema::nullable_object())
    .optional("experiment", Schema::nullable_object())
    .closed()
}

fn hillclimb_schemas() -> BTreeMap<String, Schema> {
    BTreeMap::from([
        (
            "hillclimb.campaign.revised".into(),
            Schema::object(&[
                ("operation", Text),
                ("id", Text),
                ("revision", Integer),
                ("cohort", Text),
                ("objective", Text),
            ]),
        ),
        (
            "hillclimb.candidate.frozen".into(),
            Schema::object(&[
                ("operation", Text),
                ("campaign", Integer),
                ("candidate", Text),
                ("policy_sha256", Text),
                ("artifact", Object),
            ]),
        ),
        (
            "hillclimb.grade.recorded".into(),
            Schema::object(&[
                ("operation", Text),
                ("campaign", Integer),
                ("candidate", Integer),
                ("constraint", Integer),
                ("evaluator", Text),
                ("cohort", Text),
                ("seed", Integer),
                ("metric", Text),
                ("unit", Text),
                ("baseline_sha256", Text),
                ("measurement", Text),
                ("pair", Object),
            ]),
        ),
        (
            "hillclimb.wake.admitted".into(),
            Schema::object(&[
                ("operation", Text),
                ("source", Integer),
                ("profile", Text),
                ("action", Text),
                ("target", Text),
                ("goal", Text),
            ]),
        ),
        (
            "hillclimb.wake.rejected".into(),
            Schema::object(&[
                ("operation", Text),
                ("source", Integer),
                ("profile", Text),
                ("action", Text),
                ("target", Text),
                ("goal", Text),
                ("code", Text),
                ("refusal", Object),
            ]),
        ),
    ])
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn built_in_document_registration_matches_existing_schema() -> Result<()> {
        let (plugin, dialect, facts) = catalog("skill.pin.revised")?;
        let registration = Registration::built_in(plugin, dialect, facts)?;
        let old: Registration = serde_json::from_value(json!({
            "source":"native-skill","plugin":"skills","dialect":"skill","dialect_version":1,
            "schema_ref":"skill.v1","transport":"push","bounds":{"max_payload_bytes":32768},
            "streams":{},"facts":{"skill.pin.revised":{
                "type":"object","required":["document","scope","revision","summary","author"],
                "additionalProperties":false,"properties":{
                    "document":{"type":"string"},"scope":{"type":"string"},
                    "revision":{"type":"integer"},"summary":{"type":"string"},
                    "author":{"type":"string"},"operation":{"type":"string"},
                    "supersedes":{"type":["null","object"]},"experiment":{"type":["null","object"]}
                }
            }}
        }))?;
        assert_eq!(registration, old);
        Ok(())
    }
}
