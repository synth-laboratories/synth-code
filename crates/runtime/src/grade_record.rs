//! SYN-6714: Core's `grade_record` records one measurement it ran (usually with `command_run`)
//! as a typed grade, outside Hillclimb.
//!
//! The fact is `experiment.measurement.recorded` ([`native::MEASUREMENT_GRADE`]), a native
//! `source.fact` of the `experiment` dialect, authored by `agent:core` and caused by the step
//! that carried the call. Its payload is exactly the validated arguments:
//! `{metric, value, higher_is_better, seeds, candidate, job}`. The Advisor wake on
//! `grade.recorded` (SYN-6697) keys off this kind.
use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::{
    effect_refusal::EffectRefusal,
    run_facts::ActorRef,
    surface::native,
    tool_registry::{StepContext, ToolDispatch, ToolRefusalCode, complete, refused_with},
};

pub(crate) const TOOL: &str = "grade_record";
pub(crate) const DESCRIPTION: &str = "Record one measurement you ran as a grade, so the Advisor sees it. Skip automatically recorded grades. Otherwise call once per measurement: the baseline before you edit, then each candidate on the same seeds. metric names what was measured (e.g. \"bench_ns_per_op\"); value is the finite number read from command_result; higher_is_better says which way is better; seeds lists the seed set or inputs, identical across baseline and candidates; candidate names what was measured (\"baseline\", a revision or the edited file's sha256); job is the command_run job (operation id) whose output holds the number. Example: {\"metric\":\"bench_ns_per_op\",\"value\":1840.5,\"higher_is_better\":false,\"seeds\":[\"1\",\"2\",\"3\"],\"candidate\":\"baseline\",\"job\":\"<receipt job>\"}.";
pub(crate) const SCHEMA: &str = r#"{"type":"object","properties":{"metric":{"type":"string"},"value":{"type":"number"},"higher_is_better":{"type":"boolean"},"seeds":{"type":"array","items":{"type":"string"}},"candidate":{"type":"string"},"job":{"type":"string"}},"required":["metric","value","higher_is_better","seeds","candidate","job"],"additionalProperties":false}"#;

const STAGE: &str = "grade_record";
/// Bound on each text field (metric, candidate, job, one seed).
pub(crate) const TEXT_MAX: usize = 200;
/// Bound on the seed set's size.
pub(crate) const SEEDS_MAX: usize = 1024;
const SEED_SET_CHARS: usize = 12;

/// The arguments, and (once validated) the fact payload.
#[derive(Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Measurement {
    pub(crate) metric: String,
    pub(crate) value: f64,
    pub(crate) higher_is_better: bool,
    pub(crate) seeds: Vec<String>,
    pub(crate) candidate: String,
    pub(crate) job: String,
}

/// Why a measurement is refused: the stable code and the field at fault.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Invalid {
    pub(crate) code: &'static str,
    pub(crate) field: &'static str,
}

fn text(field: &'static str, value: &str) -> Result<(), Invalid> {
    let ok = !value.trim().is_empty() && value.len() <= TEXT_MAX && !value.chars().any(char::is_control);
    if ok { Ok(()) } else { Err(Invalid { code: "grade_record_text_invalid", field }) }
}

/// Typed validation of one measurement Core reports.
pub(crate) fn validate(measurement: &Measurement) -> Result<(), Invalid> {
    text("job", &measurement.job)?;
    validate_measured(measurement)
}

/// What was measured, apart from the job that measured it.
pub(crate) fn validate_measured(measurement: &Measurement) -> Result<(), Invalid> {
    text("metric", &measurement.metric)?;
    text("candidate", &measurement.candidate)?;
    if !measurement.value.is_finite() {
        return Err(Invalid { code: "grade_record_value_not_finite", field: "value" });
    }
    if measurement.seeds.is_empty() || measurement.seeds.len() > SEEDS_MAX {
        return Err(Invalid { code: "grade_record_seeds_invalid", field: "seeds" });
    }
    for seed in &measurement.seeds {
        text("seeds", seed)?;
    }
    Ok(())
}

fn refusal(code: &str, cause: String) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ToolArgumentsInvalid,
        EffectRefusal { code: code.to_owned(), stage: STAGE.to_owned(), cause },
    )
}

/// `grade_record`: core only (dispatch gates it). Appends the measurement fact.
pub(crate) fn record(tx: &Transaction<'_>, step: &StepContext<'_>, arguments: &str) -> Result<ToolDispatch> {
    let measurement = match serde_json::from_str::<Measurement>(arguments) {
        Ok(measurement) => measurement,
        Err(error) => return Ok(refusal("grade_record_arguments_invalid", error.to_string())),
    };
    if let Err(invalid) = validate(&measurement) {
        return Ok(refusal(invalid.code, invalid.field.to_owned()));
    }
    if let Err(cause) = crate::command_result::check_measurement_job(tx, step.run, &measurement.job)? {
        return Ok(refusal("grade_record_job_unverified", cause.to_owned()));
    }
    let seq = native::append(
        tx,
        step.run,
        native::MEASUREMENT_GRADE,
        step.cause,
        &measurement,
        ActorRef::Agent(step.actor),
        None,
    )?;
    crate::advice::measurements::schedule(tx, step.run, seq, &measurement)?;
    let progress = experiment_progress(tx, step.run, seq)?;
    complete(&json!({"recorded": true, "seq": seq, "kind": native::MEASUREMENT_GRADE,
                      "experiment_progress":progress}))
}

/// Report the best matched result through this receipt. A reread must not rewrite history.
pub(crate) fn experiment_progress(tx: &Transaction<'_>, run: &str, seq: i64) -> Result<serde_json::Value> {
    let seeds: String = tx.query_row(
        "SELECT json_extract(payload,'$.seeds') FROM native_domain_events WHERE run=?1 AND kind=?2 AND seq=?3",
        rusqlite::params![run, native::MEASUREMENT_GRADE, seq], |row| row.get(0),
    )?;
    let (metric, higher, best_seq, best, value, edits, stale, ties): (String, bool, i64, String, f64, i64, i64, i64) =
        tx.query_row(
            "WITH target AS (
                 SELECT json_extract(payload,'$.metric') metric,
                        json_extract(payload,'$.higher_is_better') higher,
                        json_extract(payload,'$.seeds') seeds
                   FROM native_domain_events WHERE run=?1 AND kind=?2 AND seq=?3
             ), points AS (
                 SELECT n.seq,json_extract(n.payload,'$.candidate') candidate,
                        json_extract(n.payload,'$.value') value,t.higher,t.metric
                   FROM native_domain_events n CROSS JOIN target t
                  WHERE n.run=?1 AND n.kind=?2 AND n.seq<=?3
                    AND json_extract(n.payload,'$.metric')=t.metric
                    AND json_extract(n.payload,'$.higher_is_better')=t.higher
                    AND json_extract(n.payload,'$.seeds')=t.seeds
             ), leader AS (
                 SELECT * FROM points ORDER BY CASE WHEN higher THEN value ELSE -value END DESC,seq LIMIT 1
             ), edits AS (
                 SELECT candidate,min(seq) first_seen,max(seq) last_seen
                   FROM points WHERE candidate!='baseline' GROUP BY candidate
             )
             SELECT l.metric,l.higher,l.seq,l.candidate,l.value,count(e.candidate),
                    count(*) FILTER(WHERE e.first_seen>l.seq),
                    count(*) FILTER(WHERE e.first_seen>l.seq AND p.value=l.value)
               FROM leader l LEFT JOIN edits e ON true LEFT JOIN points p ON p.seq=e.last_seen
              GROUP BY l.seq,l.metric,l.higher,l.candidate,l.value",
            rusqlite::params![run, native::MEASUREMENT_GRADE, seq],
            |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?,r.get(5)?,r.get(6)?,r.get(7)?)),
        )?;
    let next = match stale {
        0..=3 => "compare",
        4..=7 => "check whether the change executes and affects the measured outcome",
        _ => "pause tuning; test a different mechanism against the saved best",
    };
    Ok(json!({
        "metric":metric, "higher_is_better":higher, "seed_set":seed_set(&seeds), "through_seq":seq,
        "best":{"seq":best_seq,"candidate":best,"value":value},
        "distinct_edits":edits, "edits_without_gain":stale, "ties_since_best":ties, "next":next
    }))
}

/// Names a seed set without listing it, so two series on one metric read apart.
fn seed_set(seeds: &str) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(seeds)).chars().take(SEED_SET_CHARS).collect()
}

#[cfg(test)]
#[path = "grade_record_tests.rs"]
mod tests;
