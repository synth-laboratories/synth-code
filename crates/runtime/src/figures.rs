//! `compute_figures`: exact figures the runtime works out from cited evidence, and the check of
//! the figures a review states. In film r6149c11 the Advisor averaged 90% and 60% as 78%.
//!
//! A call names operands, never values. The runtime reads each number from the owner's words or a
//! committed producer fact, keeps it as an exact ratio, and journals operands and results together
//! in `figures.computed`. A number that cannot be found is a refusal, never zero.

use std::collections::BTreeMap;

use anyhow::Result;
use engine_core::limits::{FIGURE_NAME_BYTES_MAX, FIGURE_OPERANDS_MAX, FIGURES_PER_CALL_MAX};
use rusqlite::{Transaction, params};
use serde::{Deserialize, Serialize};

mod check;
mod evidence;
mod ratio;

pub(crate) use check::{Checked, Stated, check, summary};
use evidence::Operand;
use ratio::{ArithmeticFault, Ratio, Shown};

use crate::{
    agent_tools::LaneTool,
    effect_refusal::EffectRefusal,
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with},
};

pub(crate) const NAME: &str = "compute_figures";
pub(crate) const COMPUTED: &str = "figures.computed";

macro_rules! fault_codes {
    ($($variant:ident => $name:literal),+ $(,)?) => {
        /// Why a figure has no value. One code for each cause.
        #[derive(Clone, Copy, Debug, PartialEq, Eq)]
        pub(crate) enum FaultCode { $($variant),+ }

        impl FaultCode {
            pub(crate) const fn name(self) -> &'static str {
                match self { $(Self::$variant => $name),+ }
            }
        }
    };
}

fault_codes! {
    CountOutOfRange => "figure_count_out_of_range",
    NameInvalid => "figure_name_invalid",
    NameTaken => "figure_name_taken",
    OperandCount => "figure_operand_count",
    FigureUnknown => "figure_unknown",
    EvidenceMissing => "figure_evidence_missing",
    QuoteMissing => "figure_quote_missing",
    QuoteAmbiguous => "figure_quote_ambiguous",
    QuoteCutsNumber => "figure_quote_cuts_number",
    NumberMissing => "figure_number_missing",
    NumberAmbiguous => "figure_number_ambiguous",
    NumberGroupingAmbiguous => "figure_number_grouping_ambiguous",
    RowMissing => "figure_row_missing",
    RowAmbiguous => "figure_row_ambiguous",
    RowNotTable => "figure_row_not_table",
    RowQuotingUnsupported => "figure_row_quoting_unsupported",
    ColumnMissing => "figure_column_missing",
    ColumnAmbiguous => "figure_column_ambiguous",
    PathMissing => "figure_path_missing",
    ValueMissing => "figure_value_missing",
    ValueNotNumber => "figure_value_not_number",
    DivisionByZero => "figure_division_by_zero",
    Overflow => "figure_overflow",
    StatedNotNumber => "figure_stated_not_number",
    StatedTwice => "figure_stated_twice",
}

#[derive(Debug)]
pub(crate) struct Fault {
    code: FaultCode,
    cause: String,
}

impl Fault {
    fn new(code: FaultCode, cause: impl Into<String>) -> Self {
        Self { code, cause: cause.into() }
    }
}

/// A fault the caller can correct, or a failure of the engine underneath it.
#[derive(Debug)]
pub(crate) enum FigureError {
    Fault(Fault),
    Engine(anyhow::Error),
}

impl FigureError {
    /// The model-visible refusal of a fault. An engine failure stays an error.
    pub(crate) fn refusal(self, stage: &str) -> Result<ToolDispatch> {
        match self {
            Self::Fault(Fault { code, cause }) => Ok(refused_with(
                ToolRefusalCode::ToolArgumentsInvalid,
                EffectRefusal {
                    code: code.name().to_owned(),
                    stage: stage.to_owned(),
                    cause: crate::effect_refusal::bounded_cause(&cause),
                },
            )),
            Self::Engine(error) => Err(error),
        }
    }
}

impl From<Fault> for FigureError {
    fn from(fault: Fault) -> Self {
        Self::Fault(fault)
    }
}

impl From<anyhow::Error> for FigureError {
    fn from(error: anyhow::Error) -> Self {
        Self::Engine(error)
    }
}

impl From<rusqlite::Error> for FigureError {
    fn from(error: rusqlite::Error) -> Self {
        Self::Engine(error.into())
    }
}

impl From<serde_json::Error> for FigureError {
    fn from(error: serde_json::Error) -> Self {
        Self::Engine(error.into())
    }
}

type Computing<T> = std::result::Result<T, FigureError>;

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Operation {
    Add,
    Subtract,
    Multiply,
    Divide,
    Mean,
}

impl Operation {
    /// `operands` in the order given; `subtract` and `divide` take exactly two.
    fn apply(self, figure: &str, operands: &[Ratio]) -> Computing<Ratio> {
        let fold = |first: Ratio, rest: &[Ratio], join: fn(Ratio, Ratio) -> std::result::Result<Ratio, ArithmeticFault>| {
            rest.iter().try_fold(first, |total, next| join(total, *next))
        };
        let value = match (self, operands) {
            (Self::Subtract, [left, right]) => left.subtract(*right),
            (Self::Divide, [left, right]) => left.divide(*right),
            (Self::Add, [first, rest @ ..]) => fold(*first, rest, Ratio::add),
            (Self::Multiply, [first, rest @ ..]) => fold(*first, rest, Ratio::multiply),
            (Self::Mean, [first, rest @ ..]) => {
                let count = i128::try_from(operands.len()).map(Ratio::integer).map_err(|_| ArithmeticFault::Overflow);
                count.and_then(|count| fold(*first, rest, Ratio::add)?.divide(count))
            }
            (Self::Subtract | Self::Divide, _) => {
                return Err(Fault::new(FaultCode::OperandCount, format!("Figure '{figure}' needs exactly two operands.")).into());
            }
            (Self::Add | Self::Multiply | Self::Mean, []) => {
                return Err(Fault::new(FaultCode::OperandCount, format!("Figure '{figure}' has no operands.")).into());
            }
        };
        value.map_err(|error| match error {
            ArithmeticFault::DivisionByZero => {
                Fault::new(FaultCode::DivisionByZero, format!("Figure '{figure}' divides by zero.")).into()
            }
            ArithmeticFault::Overflow => too_large(figure).into(),
        })
    }
}

fn too_large(figure: &str) -> Fault {
    Fault::new(FaultCode::Overflow, format!("Figure '{figure}' is too large to hold exactly."))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    figures: Vec<Request>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    figure: String,
    operation: Operation,
    operands: Vec<Operand>,
}

/// The `figures.computed` payload: what was read, from where, and what came of it.
#[derive(Deserialize, Serialize)]
struct Computed {
    schema_version: u8,
    figures: Vec<Figure>,
}

#[derive(Deserialize, Serialize)]
struct Figure {
    figure: String,
    operation: Operation,
    operands: Vec<Reading>,
    value: Ratio,
}

#[derive(Deserialize, Serialize)]
struct Reading {
    evidence: Operand,
    value: Ratio,
}

/// A figure of this turn and the fact that holds its working.
struct Known {
    value: Ratio,
    seq: i64,
}

#[derive(Serialize)]
struct Output {
    computed_seq: i64,
    figures: Vec<OutputFigure>,
}

#[derive(Serialize)]
struct OutputFigure {
    figure: String,
    #[serde(flatten)]
    value: Shown,
    read: Vec<Shown>,
}

fn valid_name(name: &str) -> std::result::Result<(), Fault> {
    let valid = name.len() <= FIGURE_NAME_BYTES_MAX
        && name.starts_with(|c: char| c.is_ascii_lowercase())
        && name.bytes().all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_');
    valid.then_some(()).ok_or_else(|| {
        Fault::new(FaultCode::NameInvalid, "Name a figure in lower case letters, digits and underscores, such as reference_score.")
    })
}

fn computed_in_turn(tx: &Transaction<'_>, run: &str, turn: &str) -> Computing<BTreeMap<String, Known>> {
    let mut statement = tx.prepare_cached(
        "SELECT e.seq,e.payload FROM events e JOIN fact_metadata f USING(run,seq)
         WHERE e.run=?1 AND e.kind=?2 AND f.turn=?3 ORDER BY e.seq",
    )?;
    let rows = statement
        .query_map(params![run, COMPUTED, turn], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut known = BTreeMap::new();
    for (seq, payload) in rows {
        let computed: Computed = serde_json::from_str(&payload)?;
        known.extend(computed.figures.into_iter().map(|figure| (figure.figure, Known { value: figure.value, seq })));
    }
    Ok(known)
}

/// All of the requested figures or none: a later one may build on an earlier one.
fn compute(tx: &Transaction<'_>, step: &StepContext<'_>, requests: Vec<Request>) -> Computing<Vec<Figure>> {
    if requests.is_empty() || requests.len() > FIGURES_PER_CALL_MAX {
        return Err(Fault::new(FaultCode::CountOutOfRange, format!("Ask for 1 to {FIGURES_PER_CALL_MAX} figures in one call.")).into());
    }
    let mut known = computed_in_turn(tx, step.run, step.turn)?;
    let mut figures = Vec::with_capacity(requests.len());
    for Request { figure, operation, operands } in requests {
        valid_name(&figure)?;
        if known.contains_key(&figure) {
            return Err(Fault::new(FaultCode::NameTaken, format!("Figure '{figure}' already has a value in this turn.")).into());
        }
        if operands.len() > FIGURE_OPERANDS_MAX {
            return Err(Fault::new(FaultCode::OperandCount, format!("Figure '{figure}' takes at most {FIGURE_OPERANDS_MAX} operands.")).into());
        }
        let operands = operands
            .into_iter()
            .map(|evidence| Ok(Reading { value: evidence::read(tx, step, &evidence, &known)?, evidence }))
            .collect::<Computing<Vec<_>>>()?;
        let values: Vec<Ratio> = operands.iter().map(|reading| reading.value).collect();
        let value = operation.apply(&figure, &values)?;
        // Not journaled yet; the sequence is only read back from committed facts.
        known.insert(figure.clone(), Known { value, seq: step.cause });
        figures.push(Figure { figure, operation, operands, value });
    }
    Ok(figures)
}

fn shown(figure: &Figure) -> Computing<OutputFigure> {
    let show = |value: Ratio| Shown::new(value).map_err(|_| too_large(&figure.figure));
    Ok(OutputFigure {
        figure: figure.figure.clone(),
        value: show(figure.value)?,
        read: figure.operands.iter().map(|reading| show(reading.value)).collect::<std::result::Result<_, _>>()?,
    })
}

fn compute_figures(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    crate::agent_tools::once(tx, step, call, |_| {
        let worked = compute(tx, step, args.figures)
            .and_then(|figures| Ok((figures.iter().map(shown).collect::<Computing<Vec<_>>>()?, figures)));
        let (shown, figures) = match worked {
            Ok(worked) => worked,
            Err(error) => return error.refusal(NAME),
        };
        let computed_seq = append_explicit(
            tx,
            step.run,
            COMPUTED,
            step.cause,
            Computed { schema_version: 1, figures },
            FactMetadata {
                actor: ActorRef::Agent(step.actor),
                cause: CauseRef::Turn(step.turn),
                subject: SubjectId::Turn(step.turn),
                turn: Some(step.turn),
                kind_version: 1,
            },
        )?;
        complete(&Output { computed_seq, figures: shown })
    })
}

pub(crate) const COMPUTE: LaneTool = LaneTool {
    name: NAME,
    description: "Work out figures exactly from evidence. Say where each number is written; the runtime reads it and does the arithmetic. Figures run in order and may use earlier ones by name. Use this for every rate, mean and difference you state, then list them in finish_review figures.",
    parameters: r#"{
        "type":"object","additionalProperties":false,"required":["figures"],
        "properties":{"figures":{"type":"array","minItems":1,"maxItems":16,"items":{
            "type":"object","additionalProperties":false,"required":["figure","operation","operands"],
            "properties":{
                "figure":{"type":"string","description":"A new name, such as reference_score. Lower case, digits and underscores."},
                "operation":{"type":"string","enum":["add","subtract","multiply","divide","mean"],"description":"subtract and divide take two operands: first minus second, first over second."},
                "operands":{"type":"array","minItems":1,"maxItems":16,"items":{"anyOf":[
                    {"type":"object","additionalProperties":false,"required":["from","seq","row","column"],"properties":{
                        "from":{"type":"string","enum":["owner_table"]},
                        "seq":{"type":"integer","minimum":1,"description":"Event number of the owner's input.received."},
                        "row":{"type":"string","description":"The whole line, copied exactly."},
                        "column":{"type":"string","description":"The column's header."}}},
                    {"type":"object","additionalProperties":false,"required":["from","seq","quote"],"properties":{
                        "from":{"type":"string","enum":["owner_text"]},
                        "seq":{"type":"integer","minimum":1,"description":"Event number of the owner's input.received."},
                        "quote":{"type":"string","description":"Exact words that appear once and hold the whole number."},
                        "number":{"type":"integer","minimum":1,"description":"Which number of the quote, counting from 1. Leave out when it holds one."}}},
                    {"type":"object","additionalProperties":false,"required":["from","seq","path"],"properties":{
                        "from":{"type":"string","enum":["source_fact"]},
                        "seq":{"type":"integer","minimum":1,"description":"Event number of the source.fact."},
                        "path":{"type":"array","minItems":1,"items":{"type":["string","integer"]},"description":"Keys and zero-based indexes inside the fact's payload."}}},
                    {"type":"object","additionalProperties":false,"required":["from","figure"],"properties":{
                        "from":{"type":"string","enum":["figure"]},
                        "figure":{"type":"string","description":"A figure computed earlier in this turn."}}}
                ]}}}}}}
    }"#,
    handler: compute_figures,
};
