//! What a review states beside what the runtime computed.

use std::collections::BTreeSet;

use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

use super::{Fault, FaultCode, FigureError, computed_in_turn, ratio::{Written, WrittenFault}};

const MAX_STATED: usize = 16;

/// A number the review gives its reader, and the computed figure it claims to report.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Stated {
    figure: String,
    stated: String,
}

/// `computed` is written the way the review wrote its own number: same unit, same decimals.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Checked {
    Matches { figure: String, stated: String, computed: String, computed_seq: i64 },
    Differs { figure: String, stated: String, computed: String, computed_seq: i64 },
    /// The review stated it without computing it in this turn.
    NotComputed { figure: String, stated: String },
}

pub(crate) fn check(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    review: &[Stated],
) -> std::result::Result<Vec<Checked>, FigureError> {
    if review.len() > MAX_STATED {
        return Err(Fault::new(FaultCode::CountOutOfRange, format!("A review states at most {MAX_STATED} figures.")).into());
    }
    let known = computed_in_turn(tx, run, turn)?;
    let mut named = BTreeSet::new();
    let mut checked = Vec::with_capacity(review.len());
    for Stated { figure, stated } in review {
        super::valid_name(figure)?;
        if !named.insert(figure) {
            return Err(Fault::new(FaultCode::StatedTwice, format!("The review states figure '{figure}' twice.")).into());
        }
        let written = Written::parse(stated).map_err(|error| match error {
            WrittenFault::NotANumber => Fault::new(
                FaultCode::StatedNotNumber,
                format!("figures '{figure}': state one number, such as 77.5% or 2.5 pp."),
            ),
            WrittenFault::Overflow => super::too_large(figure),
        })?;
        let (figure, stated) = (figure.clone(), stated.trim().to_owned());
        let Some(exact) = known.get(&figure) else {
            checked.push(Checked::NotComputed { figure, stated });
            continue;
        };
        let agrees = written.states(exact.value).map_err(|_| super::too_large(&figure))?;
        let computed = written.rewrite(exact.value).map_err(|_| super::too_large(&figure))?;
        let computed_seq = exact.seq;
        checked.push(if agrees {
            Checked::Matches { figure, stated, computed, computed_seq }
        } else {
            Checked::Differs { figure, stated, computed, computed_seq }
        });
    }
    Ok(checked)
}

/// One line for the recipient of the review, or `None` when it states no figures.
pub(crate) fn summary(checked: &[Checked]) -> Option<String> {
    let lines: Vec<String> = checked
        .iter()
        .map(|figure| match figure {
            Checked::Matches { figure, computed, .. } => format!("{figure} {computed} (computed)"),
            Checked::Differs { figure, stated, computed, .. } => {
                format!("{figure} stated {stated}, computed {computed}")
            }
            Checked::NotComputed { figure, stated } => format!("{figure} stated {stated}, not computed"),
        })
        .collect();
    (!lines.is_empty()).then(|| format!("Figures: {}.", lines.join("; ")))
}
