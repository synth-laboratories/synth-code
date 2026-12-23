//! Registered facts emitted by the built-in product command handlers.
use anyhow::{Context, Result};
use rusqlite::Transaction;
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

use super::schema::{
    JsonType::{Array, Boolean, Integer, Number, Object, String as Text},
    PluginData, Schema,
};
use super::source::{NativeFact, Registration, ensure_registered, record_native, registered_dialect};
use crate::run_facts::{ActorRef, CauseRef};

pub(crate) const CONSTRAINT: &str = "tanha.constraint.recorded";
pub(crate) const PAIRED_GRADE: &str = "experiment.paired_grade.recorded";
/// SYN-6714: one measurement Core ran and recorded with `grade_record`.
pub(crate) const MEASUREMENT_GRADE: &str = "experiment.measurement.recorded";
pub(crate) const RECOMMENDATION: &str = "research.recommendation.recorded";
pub(crate) const POLICY_SELECTED: &str = "research.policy.selected";
pub(crate) const PANEL_REVISED: &str = "research.panel.revised";
pub(crate) const NOTE_REVISED: &str = "research.note.revised";
pub(crate) const SWARM_REQUEST: &str = "swarms.request.recorded";
pub(crate) const SWARM_RESULT: &str = "swarms.result.recorded";
/// lane:bridge: one owner-approved `workspace_evaluate` run, recorded at its settle (SYN-6431).
pub(crate) const WORKSPACE_EVALUATION: &str = "workspace.evaluation.recorded";
/// lane:advfail (SYN-6427): an owner-approved `workspace_evaluate` run that settled refused.
pub(crate) const WORKSPACE_EVALUATION_FAILED: &str = "workspace.evaluation.failed";
/// lane:bridge: the built-in dialect (and plugin) of [`WORKSPACE_EVALUATION`]; its first fact
/// registers `native-workspace`, the source the evaluation's Glyph stream is also named.
pub(crate) const WORKSPACE_DIALECT: &str = "workspace";
pub(crate) const RESEARCH_SCORES: &str = "native-research-scores";
pub(crate) const WORKSPACE_SCORE_SOURCE: &str = "native-workspace-scores";
/// Dialect registered in `surface_sources` for accepted `script_launch` Glyph streams.
pub(crate) const SCRIPT_LAUNCH_DIALECT: &str = "glyph-script-launch";

/// Built-in dialects whose lazy registration is a launch of new work, not bookkeeping.
const LAUNCH_DIALECTS: [&str; 2] = ["hillclimb", WORKSPACE_DIALECT]; // lane:bridge

pub(crate) fn is_native_source(source: &str) -> bool {
    source.starts_with("native-")
}

/// Whether a `source.registered` payload is a new source the `source.registered` wake signal
/// observes. A built-in `native-*` registration is the engine's own bookkeeping, made lazily by
/// the first native fact of its dialect (e.g. seeding an agent's playbook); it is no new job or
/// data stream, so it never wakes an agent (lane:pbdigest). The exception is a dialect whose first
/// fact starts work: a Hillclimb campaign's first revision is its launch (SYN-6427), and the
/// Advisor's setup wake observes that registration.
pub(crate) fn registration_wakes(payload: &str) -> Result<bool> {
    #[derive(serde::Deserialize)]
    struct Registered<'a> {
        #[serde(borrow)]
        source: std::borrow::Cow<'a, str>,
    }
    let registered: Registered<'_> =
        serde_json::from_str(payload).context("wake_signal_source_registered_payload_invalid")?;
    Ok(registered.source == RESEARCH_SCORES || registered.source == WORKSPACE_SCORE_SOURCE
        || !is_native_source(&registered.source)
        || LAUNCH_DIALECTS.iter().any(|dialect| registered.source.strip_prefix("native-") == Some(*dialect)))
}

/// One live view per run. Its current point and best value always share a metric and seed set.
pub(crate) fn research_score(
    tx: &Transaction<'_>, run: &str, seq: i64, grade: &crate::grade_record::Measurement,
    count: i64, best: f64,
) -> Result<()> {
    let id = format!("measurement-{seq}");
    let name = grade.metric.chars().filter(|c| !c.is_control()).take(32).collect::<String>();
    let state = serde_json::json!({
        "run":run, "status":"running", "planned":count, "ended":count, "judged":count,
        "queued":0, "running":0, "metrics":[
            {"name":format!("Latest {name}"),"value":grade.value},
            {"name":format!("Best {name}"),"value":best},
            {"name":"Seeds","value":grade.seeds.len()},
            {"name":"Measurement seq","value":seq}
        ]
    });
    record_native(tx, run, &Registration::research_scores()?, NativeFact {
        cause: seq, id: &id, kind: "state", payload: state, actor: ActorRef::Engine,
        cause_ref: CauseRef::System("native_domain_fact"), turn: None,
    })?;
    Ok(())
}

pub(crate) fn record_workspace_score(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    operation: &str,
    mean_reward: f64,
    delta: Option<f64>,
) -> Result<i64> {
    let mut metrics = vec![serde_json::json!({"name": "Mean reward", "value": mean_reward})];
    if let Some(delta) = delta {
        metrics.push(serde_json::json!({"name": "Delta vs incumbent", "value": delta}));
    }
    record_workspace_score_state(tx, run, cause, operation, ActorRef::Agent("core"), serde_json::json!({
        "run": run, "status": "ended",
        "planned": 1, "ended": 1, "judged": 1, "queued": 0, "running": 0,
        "metrics": metrics,
    }))
}

pub(crate) fn record_workspace_score_state(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    operation: &str,
    actor: ActorRef<'_>,
    state: serde_json::Value,
) -> Result<i64> {
    let registration = Registration::workspace_score()?;
    record_native(
        tx,
        run,
        &registration,
        NativeFact {
            cause,
            id: operation,
            kind: "state",
            payload: state,
            actor,
            cause_ref: CauseRef::System("native_domain_fact"),
            turn: None,
        },
    )
}

pub(crate) struct ScriptLaunchBinding<'a> {
    pub(crate) effect: &'a str,
    pub(crate) operation_id: &'a str,
    pub(crate) run_id: &'a str,
    pub(crate) stream: &'a str,
    pub(crate) window_ms: u64,
}

/// Project an accepted `script_launch` binding onto the session-facing `surface_sources` table.
/// Idempotent across replay/reconciliation when given the effect's immutable `origin_seq` and
/// identical launch binding; conflicting registrations or facts fail closed.
pub(crate) fn record_script_launch(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    binding: ScriptLaunchBinding<'_>,
) -> Result<i64> {
    let registration = Registration::script_launch(binding.stream)?;
    ensure_registered(tx, run, &registration, cause)?;
    record_native(
        tx,
        run,
        &registration,
        NativeFact {
            cause,
            id: binding.operation_id,
            kind: "launch",
            payload: serde_json::json!({
                "effect": binding.effect,
                "operation_id": binding.operation_id,
                "run_id": binding.run_id,
                "stream": binding.stream,
                "status": "started",
                "window_ms": binding.window_ms,
            }),
            actor: crate::run_facts::ActorRef::Engine,
            cause_ref: CauseRef::Effect(binding.effect),
            turn: None,
        },
    )
}

/// Whether `stream` belongs to a launched script.
pub(crate) fn is_script_launch(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<bool> {
    Ok(registered_dialect(tx, run, stream)?.as_deref() == Some(SCRIPT_LAUNCH_DIALECT))
}

/// Mirror a bridge-ingested `glyph.event` onto the session-facing surface when `stream` is a
/// registered `script_launch` source, leaving unrelated `glyph_sources` unchanged.
#[allow(clippy::too_many_arguments, clippy::disallowed_types)]
pub(crate) fn record_script_launch_event(
    tx: &Transaction<'_>,
    run: &str,
    stream: &str,
    seq: i64,
    kind: &str,
    ids: &serde_json::Value,
    values: &serde_json::Value,
    observed_at: i64,
) -> Result<()> {
    if !is_script_launch(tx, run, stream)? {
        return Ok(());
    }
    let registration = Registration::script_launch(stream)?;
    let fact_id = format!("glyph-{seq}");
    record_native(
        tx,
        run,
        &registration,
        NativeFact {
            cause: seq,
            id: &fact_id,
            kind: "event",
            payload: serde_json::json!({
                "source": stream,
                "kind": kind,
                "ids": ids,
                "values": values,
                "observed_at": observed_at,
            }),
            actor: crate::run_facts::ActorRef::Engine,
            cause_ref: CauseRef::System("glyph_bridge"),
            turn: None,
        },
    )?;
    Ok(())
}

pub(crate) fn record_kind(fact: &crate::protocol::Fact) -> &'static str {
    use crate::protocol::Fact;
    match fact {
        Fact::Attention => "research.attention.recorded",
        Fact::Artifact => "artifacts.publication.recorded",
        Fact::ArtifactShare => "artifacts.share.recorded",
        Fact::ArtifactRevoke => "artifacts.revoke.recorded",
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
        "agent.playbook" => "agent.playbook.revised", // lane:playbook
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
                (
                    MEASUREMENT_GRADE.into(),
                    Schema::object(&[
                        ("metric", Text),
                        ("value", Number),
                        ("higher_is_better", Boolean),
                        ("seeds", Array),
                        ("candidate", Text),
                    ])
                    // Null when no single job can be named; `unattributed` then says why.
                    .optional("job", Schema::nullable(Text))
                    .optional("unattributed", Schema::scalar(Text)),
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
            BTreeMap::from([
                ("artifacts.publication.recorded".into(), summary_schema()),
                ("artifacts.share.recorded".into(), summary_schema()),
                ("artifacts.revoke.recorded".into(), summary_schema()),
            ]),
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
        "workspace" => (WORKSPACE_DIALECT, WORKSPACE_DIALECT, BTreeMap::from([(WORKSPACE_EVALUATION.into(), evaluation_schema()), (WORKSPACE_EVALUATION_FAILED.into(), evaluation_failed_schema())])), // lane:bridge lane:advfail
        "agent" => ("subagents", "playbook", BTreeMap::from([("agent.playbook.revised".into(), document_schema())])), // lane:playbook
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

/// lane:bridge: scores are not in the fact; they are Glyph `measurement` rows on `stream`.
fn evaluation_schema() -> Schema {
    Schema::object(&[("operation", Text), ("effect", Text), ("policy_sha256", Text), ("stream", Text)]).closed()
}

/// lane:advfail: the typed cause of a refused evaluation; `refusal` is the adapter's, or null.
fn evaluation_failed_schema() -> Schema {
    Schema::object(&[("operation", Text), ("effect", Text), ("stream", Text), ("cause", Text), ("code", Text)])
        .optional("refusal", Schema::nullable_object())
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
