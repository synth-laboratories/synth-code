//! Reading one number out of cited evidence. The caller says where it is; the value comes from
//! the journal. Every way of not finding exactly one number has its own fault.

use std::{collections::BTreeMap, ops::Range};

use engine_core::input_queue::Part;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::{Fault, FaultCode, FigureError, ratio::{Ratio, Written, WrittenFault}};
use crate::tool_registry::StepContext;

/// Where a number is written. None of these carries the number itself.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "from", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Operand {
    /// A number in the words the owner sent, inside an exact quote.
    OwnerText {
        seq: i64,
        quote: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        number: Option<usize>,
    },
    /// A cell of a table the owner sent, by its exact row and its column's header.
    OwnerTable { seq: i64, row: String, column: String },
    /// A value inside a committed producer fact's payload.
    SourceFact { seq: i64, path: Vec<PathStep> },
    /// A figure this turn already computed.
    Figure { figure: String },
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(untagged)]
pub(super) enum PathStep {
    Index(usize),
    Key(String),
}

type Read<T> = std::result::Result<T, FigureError>;

fn fault<T>(code: FaultCode, cause: impl Into<String>) -> Read<T> {
    Err(Fault::new(code, cause).into())
}

pub(super) fn read(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    operand: &Operand,
    known: &BTreeMap<String, super::Known>,
) -> Read<Ratio> {
    match operand {
        Operand::OwnerText { seq, quote, number } => quoted(&owner_text(tx, step, *seq)?, *seq, quote, *number),
        Operand::OwnerTable { seq, row, column } => cell(&owner_text(tx, step, *seq)?, *seq, row, column),
        Operand::SourceFact { seq, path } => fact_value(tx, step, *seq, path),
        Operand::Figure { figure } => match known.get(figure) {
            Some(known) => Ok(known.value),
            None => fault(FaultCode::FigureUnknown, format!("No figure '{figure}' was computed in this turn.")),
        },
    }
}

#[derive(Deserialize)]
struct OwnerInput {
    parts: Vec<Part>,
}

/// The payload of `kind` at `seq`, only when it was committed before this step could cite it.
fn committed(tx: &Transaction<'_>, step: &StepContext<'_>, kind: &str, seq: i64) -> Read<Option<String>> {
    Ok(tx
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND seq=?2 AND kind=?3 AND seq<?4",
            params![step.run, seq, kind, step.cause],
            |row| row.get(0),
        )
        .optional()?)
}

fn owner_text(tx: &Transaction<'_>, step: &StepContext<'_>, seq: i64) -> Read<String> {
    let Some(payload) = committed(tx, step, "input.received", seq)? else {
        return fault(FaultCode::EvidenceMissing, format!("No owner message was committed at #{seq} before this step."));
    };
    let input: OwnerInput = serde_json::from_str(&payload)?;
    Ok(crate::input_queue::resolve_parts(tx, step.run, &input.parts)?)
}

#[derive(Deserialize)]
struct SourceFact {
    payload: Box<RawValue>,
}

fn fact_value(tx: &Transaction<'_>, step: &StepContext<'_>, seq: i64, path: &[PathStep]) -> Read<Ratio> {
    let Some(payload) = committed(tx, step, "source.fact", seq)? else {
        return fault(FaultCode::EvidenceMissing, format!("No producer fact was committed at #{seq} before this step."));
    };
    let fact: SourceFact = serde_json::from_str(&payload)?;
    let mut node: &RawValue = &fact.payload;
    for (depth, step) in path.iter().enumerate() {
        let next = match step {
            PathStep::Key(key) => serde_json::from_str::<BTreeMap<String, &RawValue>>(node.get())
                .ok()
                .and_then(|mut fields| fields.remove(key)),
            PathStep::Index(index) => serde_json::from_str::<Vec<&RawValue>>(node.get())
                .ok()
                .and_then(|items| items.into_iter().nth(*index)),
        };
        let Some(next) = next else {
            return fault(FaultCode::PathMissing, format!("Fact #{seq} has nothing at step {} of the path.", depth + 1));
        };
        node = next;
    }
    match node.get() {
        "null" => fault(FaultCode::ValueMissing, format!("Fact #{seq} holds no value at that path.")),
        literal if literal.starts_with(|c: char| c == '-' || c.is_ascii_digit()) => {
            Written::json(literal).or_else(|error| unreadable(error, literal))
        }
        _ => fault(FaultCode::ValueNotNumber, format!("Fact #{seq} does not hold a number at that path.")),
    }
}

fn unreadable<T>(error: WrittenFault, text: &str) -> Read<T> {
    match error {
        WrittenFault::NotANumber => fault(FaultCode::ValueNotNumber, format!("'{text}' is not a number.")),
        WrittenFault::Overflow => fault(FaultCode::Overflow, format!("'{text}' has more digits than a figure can hold.")),
    }
}

/// Where each number of `text` is, with the sign and percent mark that belong to it. Digits that
/// are part of a word (`v2`, `10k`) are not numbers.
fn numbers(text: &str) -> Vec<Range<usize>> {
    let digit = |at: usize| text.as_bytes().get(at).is_some_and(u8::is_ascii_digit);
    let wordy = |c: Option<char>| c.is_some_and(|c| c.is_alphabetic() || c == '_');
    let mut found = Vec::new();
    let mut at = 0;
    while at < text.len() {
        if !digit(at) {
            at += 1;
            continue;
        }
        let (start, mut end) = (at, at);
        while digit(end) || (matches!(text.as_bytes().get(end), Some(b'.' | b',')) && digit(end + 1)) {
            end += 1;
        }
        at = end;
        let (before, after) = (&text[..start], &text[end..]);
        if wordy(before.chars().next_back()) || wordy(after.chars().next()) {
            continue;
        }
        let sign = before.chars().next_back().filter(|c| matches!(c, '-' | '−' | '+')).map_or(0, char::len_utf8);
        let signed = sign > 0 && !before[..start - sign].ends_with(|c: char| c.is_alphanumeric() || matches!(c, ')' | '%'));
        found.push((if signed { start - sign } else { start })..(end + usize::from(after.starts_with('%'))));
    }
    found
}

/// Whether commas inside the number at `at` may separate cells: `300,500` with a comma beside it,
/// or alone on its line.
fn may_be_cells(text: &str, at: &Range<usize>) -> bool {
    let (before, after) = (&text[..at.start], &text[at.end..]);
    let alone = before.rsplit('\n').next().is_none_or(|rest| rest.trim().is_empty())
        && after.split('\n').next().is_none_or(|rest| rest.trim().is_empty());
    text[at.clone()].contains(',') && (alone || before.ends_with(',') || after.starts_with(','))
}

fn quoted(text: &str, seq: i64, quote: &str, number: Option<usize>) -> Read<Ratio> {
    let start = match text.find(quote) {
        Some(start) if !quote.trim().is_empty() => start,
        _ => return fault(FaultCode::QuoteMissing, format!("Message #{seq} does not contain that quote.")),
    };
    if text.rfind(quote) != Some(start) {
        return fault(FaultCode::QuoteAmbiguous, format!("Message #{seq} contains that quote more than once. Quote more of it."));
    }
    let end = start + quote.len();
    let touched: Vec<Range<usize>> =
        numbers(text).into_iter().filter(|found| found.start < end && start < found.end).collect();
    if let Some(cut) = touched.iter().find(|found| found.start < start || end < found.end) {
        return fault(FaultCode::QuoteCutsNumber, format!("The quote cuts '{}' short.", &text[cut.clone()]));
    }
    let chosen = match (number, touched.as_slice()) {
        (_, []) => return fault(FaultCode::NumberMissing, "The quote holds no number."),
        (None, [only]) => only,
        (None, several) => {
            return fault(FaultCode::NumberAmbiguous, format!("The quote holds {} numbers. Say which, counting from 1.", several.len()));
        }
        (Some(number), several) => match number.checked_sub(1).and_then(|index| several.get(index)) {
            Some(found) => found,
            None => return fault(FaultCode::NumberMissing, format!("The quote holds {} numbers, so there is no number {number}.", several.len())),
        },
    };
    let literal = &text[chosen.clone()];
    if may_be_cells(text, chosen) {
        return fault(FaultCode::NumberGroupingAmbiguous, format!("'{literal}' may be one number or several cells. Cite it with owner_table."));
    }
    Written::parse(literal).map(|written| written.value).or_else(|error| unreadable(error, literal))
}

/// The cells of a tab, pipe or comma separated line; `None` when the line is not a row.
fn cells(line: &str) -> Option<Vec<&str>> {
    let line = line.trim();
    let separator = ['\t', '|', ','].into_iter().find(|separator| line.contains(*separator))?;
    let inner = if separator == '|' { line.trim_matches('|') } else { line };
    Some(inner.split(separator).map(str::trim).collect())
}

fn cell(text: &str, seq: i64, row: &str, column: &str) -> Read<Ratio> {
    let lines: Vec<&str> = text.lines().map(str::trim).collect();
    let matching: Vec<usize> =
        lines.iter().enumerate().filter(|(_, line)| **line == row.trim() && !line.is_empty()).map(|(index, _)| index).collect();
    let index = match matching.as_slice() {
        [] => return fault(FaultCode::RowMissing, format!("Message #{seq} has no line that reads exactly like that row.")),
        [index] => *index,
        several => return fault(FaultCode::RowAmbiguous, format!("Message #{seq} has that row {} times.", several.len())),
    };
    if row.contains('"') {
        return fault(FaultCode::RowQuotingUnsupported, "The row has quoted cells. Cite the number with owner_text.");
    }
    let Some(values) = cells(row) else {
        return fault(FaultCode::RowNotTable, "That line is not a row of a table. Cite the number with owner_text.");
    };
    // The header is the first line of the block of rows with this many cells.
    let width = values.len();
    let above =
        lines[..index].iter().rev().take_while(|line| cells(line).is_some_and(|row| row.len() == width)).count();
    let header = cells(lines[index - above]).unwrap_or_default();
    let mut named = header.iter().enumerate().filter(|(_, name)| above > 0 && **name == column.trim());
    let position = match (named.next(), named.next()) {
        (Some((position, _)), None) => position,
        (None, _) => return fault(FaultCode::ColumnMissing, format!("The table has no column '{column}' above that row.")),
        (Some(_), Some(_)) => return fault(FaultCode::ColumnAmbiguous, format!("The table has more than one column '{column}'.")),
    };
    match values.get(position).copied().unwrap_or_default() {
        "" => fault(FaultCode::ValueMissing, format!("The row is empty under '{column}'.")),
        value => Written::parse(value).map(|written| written.value).or_else(|error| unreadable(error, value)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn code<T>(result: Read<T>) -> Option<FaultCode> {
        match result {
            Err(FigureError::Fault(fault)) => Some(fault.code),
            _ => None,
        }
    }

    fn read_ok<T>(result: Read<T>) -> anyhow::Result<T> {
        result.map_err(|error| anyhow::anyhow!("{error:?}"))
    }

    fn at(text: &str, quote: &str, number: Option<usize>) -> Read<String> {
        quoted(text, 1, quote, number).map(String::from)
    }

    #[test]
    fn a_quote_yields_the_number_the_owner_wrote() -> anyhow::Result<()> {
        let text = "Ordinary: 450 of 500 done, 1,250 seen. At least 55% (was −2.5). Model v2 ran 10k steps.";
        let read = |quote: &str, number| read_ok(at(text, quote, number));
        assert_eq!(read("Ordinary: 450 of 500", Some(2))?, "500/1");
        assert_eq!(read("1,250 seen", None)?, "1250/1");
        assert_eq!(read("At least 55%", None)?, "11/20");
        assert_eq!(read("(was −2.5)", None)?, "-5/2");
        Ok(())
    }

    #[test]
    fn a_quote_that_is_not_one_whole_number_is_refused_by_cause() {
        let text = "Ordinary: 450 of 500 done, 60% later.\n300,500\nModel v2 ran 10k steps, then steps,1,200,3";
        for (quote, number, expected) in [
            ("Ordinary: 451", None, FaultCode::QuoteMissing),
            ("  ", None, FaultCode::QuoteMissing),
            ("steps", None, FaultCode::QuoteAmbiguous),
            ("of 50", None, FaultCode::QuoteCutsNumber),
            ("done, 60", None, FaultCode::QuoteCutsNumber),
            ("450 of 500", None, FaultCode::NumberAmbiguous),
            ("450 of 500", Some(0), FaultCode::NumberMissing),
            ("450 of 500", Some(3), FaultCode::NumberMissing),
            ("Model v2 ran 10k", None, FaultCode::NumberMissing),
            ("300,500", None, FaultCode::NumberGroupingAmbiguous),
            ("1,200,3", None, FaultCode::NumberGroupingAmbiguous),
        ] {
            assert_eq!(code(at(text, quote, number)), Some(expected), "{quote:?} {number:?}");
        }
    }

    #[test]
    fn a_table_cell_is_read_under_its_header() -> anyhow::Result<()> {
        let text = "Rates\nname,done,total\na,30,50\nb,,50\nc,n/a,50\nc2,1,1\nc2,1,1\nd,\"1,2\",5\n\n| k | v | v |\n|---|---|---|\n| x | 4 | 5 |\nlone,7";
        let read = |row: &str, column: &str| cell(text, 1, row, column);
        assert_eq!(String::from(read_ok(read("a,30,50", "done"))?), "30/1");
        assert_eq!(String::from(read_ok(cell("k|v\nx|4", 1, "x|4", "v"))?), "4/1");
        for (row, column, expected) in [
            ("a,30", "done", FaultCode::RowMissing),
            ("c2,1,1", "done", FaultCode::RowAmbiguous),
            ("a,30,50", "rate", FaultCode::ColumnMissing),
            ("name,done,total", "done", FaultCode::ColumnMissing),
            ("lone,7", "7", FaultCode::ColumnMissing),
            ("| x | 4 | 5 |", "v", FaultCode::ColumnAmbiguous),
            ("b,,50", "done", FaultCode::ValueMissing),
            ("c,n/a,50", "done", FaultCode::ValueNotNumber),
            ("d,\"1,2\",5", "done", FaultCode::RowQuotingUnsupported),
            ("Rates", "done", FaultCode::RowNotTable),
        ] {
            assert_eq!(code(read(row, column)), Some(expected), "{row} {column}");
        }
        Ok(())
    }
}
