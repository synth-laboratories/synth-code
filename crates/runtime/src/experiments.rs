//! A typed experiment links a falsifiable question to its actual measurement and inputs.
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, ensure};
use rusqlite::{Connection, params};
use serde::Deserialize;
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Experiment {
    hypothesis: String,
    conditions: String,
    evaluator: String,
    cohort: String,
    policy_sha256: String,
    artifact_sha256: Option<String>,
    source_events: Vec<i64>,
    outcome: Outcome,
    metric: String,
    value: Option<f64>,
}
#[derive(Deserialize, Eq, PartialEq)]
#[serde(from = "String")]
enum Outcome {
    Scored,
    CompileFailed,
    Refused,
    NotScored,
    Pending,
    Unsupported,
}

impl From<String> for Outcome {
    fn from(outcome: String) -> Self {
        match outcome.as_str() {
            "scored" => Self::Scored,
            "compile_failed" => Self::CompileFailed,
            "refused" => Self::Refused,
            "not_scored" => Self::NotScored,
            "pending" => Self::Pending,
            _ => Self::Unsupported,
        }
    }
}

pub fn validate(db: &Connection, run: &str, text: &str) -> Result<()> {
    crate::edition::require(Some(run), crate::edition::EditionFeature::Experiments)?;
    let e: Experiment = serde_json::from_str(text).map_err(|_| {
        DomainRefusalCode::InvalidExperiment.required(Some(run), "experiment_matches_schema")
    })?;
    for (field, value) in [
        ("hypothesis", &e.hypothesis),
        ("conditions", &e.conditions),
        ("evaluator", &e.evaluator),
        ("cohort", &e.cohort),
        ("metric", &e.metric),
    ] {
        DomainRefusalCode::InvalidExperimentFields.text(Some(run), field, value, 700)?;
    }
    let sha = |s: &str| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit());
    ensure!(
        sha(&e.policy_sha256) && e.artifact_sha256.as_deref().is_none_or(sha),
        DomainRefusalCode::InvalidExperimentDigest.required(Some(run), "valid_experiment_digests")
    );
    ensure!(
        e.outcome != Outcome::Unsupported
            && (e.outcome == Outcome::Scored) == e.value.is_some()
            && e.value.is_none_or(f64::is_finite),
        DomainRefusalCode::InvalidExperimentOutcome
            .required(Some(run), "valid_experiment_outcome_and_value")
    );
    ensure!(
        !e.source_events.is_empty() && e.source_events.len() <= 12,
        DomainRefusalCode::ExperimentSourcesRequired.range(
            Some(run),
            "experiment_sources",
            1,
            12,
            e.source_events.len() as u64
        )
    );
    for seq in e.source_events {
        ensure!(
            db.query_row(
                "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND seq=?)",
                params![run, seq],
                |r| r.get::<_, bool>(0)
            )?,
            DomainRefusalCode::UnknownExperimentSource
                .required(Some(run), "experiment_source_exists")
        );
    }
    Ok(())
}
