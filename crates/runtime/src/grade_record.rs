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
pub(crate) const DESCRIPTION: &str = "Record one measurement you ran as a grade, so the Advisor sees it. Call it once per measurement: the baseline before you edit, then each candidate on the same seeds. metric names what was measured (e.g. \"bench_ns_per_op\"); value is the finite number read from command_result; higher_is_better says which way is better; seeds lists the seed set or inputs, identical across baseline and candidates; candidate names what was measured (\"baseline\", a revision or the edited file's sha256); job is the command_run job (operation id) whose output holds the number. Example: {\"metric\":\"bench_ns_per_op\",\"value\":1840.5,\"higher_is_better\":false,\"seeds\":[\"1\",\"2\",\"3\"],\"candidate\":\"baseline\",\"job\":\"<receipt job>\"}.";
pub(crate) const SCHEMA: &str = r#"{"type":"object","properties":{"metric":{"type":"string"},"value":{"type":"number"},"higher_is_better":{"type":"boolean"},"seeds":{"type":"array","items":{"type":"string"}},"candidate":{"type":"string"},"job":{"type":"string"}},"required":["metric","value","higher_is_better","seeds","candidate","job"],"additionalProperties":false}"#;

const STAGE: &str = "grade_record";
/// Bound on each text field (metric, candidate, job, one seed).
pub(crate) const TEXT_MAX: usize = 200;
/// Bound on the seed set's size.
pub(crate) const SEEDS_MAX: usize = 1024;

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

/// Typed validation of one measurement.
pub(crate) fn validate(measurement: &Measurement) -> Result<(), Invalid> {
    text("metric", &measurement.metric)?;
    text("candidate", &measurement.candidate)?;
    text("job", &measurement.job)?;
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
    complete(&json!({"recorded": true, "seq": seq, "kind": native::MEASUREMENT_GRADE}))
}

#[cfg(test)]
#[path = "grade_record_tests.rs"]
mod tests;
