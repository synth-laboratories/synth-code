//! Orders opt-in measurement state independently of unrelated source facts.

use super::{FactEnvelope, PluginData, SourceFact};
use crate::domain_refusal::DomainRefusalCode as Code;
use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Deserialize;
use serde_json::Number;

const PROJECT_CHARS_MAX: usize = 128;
const ABSOLUTE_VALUE_MAX: f64 = 1e15;
const EPOCH_MILLISECONDS_MAX: i64 = 253_402_300_799_999;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Measurement {
    project: String,
    value: Number,
    source_cursor: i64,
    source_time_ms: i64,
    valid_until_ms: i64,
}

impl Measurement {
    fn decode(run: &str, payload: &PluginData) -> Result<Option<Self>> {
        let Some(decoded) = payload.decode_field::<Self>("measurement") else {
            return Ok(None);
        };
        let measurement = decoded.map_err(|_| {
            Code::InvalidSourcePayload.required(Some(run), "source_measurement_shape")
        })?;
        ensure!(
            !measurement.project.trim().is_empty()
                && measurement.project.chars().count() <= PROJECT_CHARS_MAX
                && !measurement.project.contains(['\x1b', '\r', '\t']),
            Code::InvalidSourcePayload.required(Some(run), "source_measurement_project")
        );
        ensure!(
            measurement.value.as_f64().is_some_and(|value| value.abs() <= ABSOLUTE_VALUE_MAX),
            Code::InvalidSourcePayload.required(Some(run), "source_measurement_value")
        );
        ensure!(
            measurement.source_cursor >= 0,
            Code::InvalidSourcePayload.required(Some(run), "source_measurement_cursor")
        );
        ensure!(
            (0..measurement.valid_until_ms).contains(&measurement.source_time_ms)
                && measurement.valid_until_ms <= EPOCH_MILLISECONDS_MAX,
            Code::InvalidSourcePayload.required(Some(run), "source_measurement_time")
        );
        Ok(Some(measurement))
    }
}

/// The `valid_until_ms` of a measurement payload, when it carries a valid one.
pub(super) fn valid_until(run: &str, payload: &PluginData) -> Option<i64> {
    Measurement::decode(run, payload).ok().flatten().map(|measurement| measurement.valid_until_ms)
}

pub(super) enum Admission {
    Untracked,
    Replay { seq: i64 },
    Advance,
}

pub(super) fn admit(tx: &Transaction<'_>, run: &str, fact: &SourceFact) -> Result<Admission> {
    let Some(incoming) = Measurement::decode(run, &fact.payload)? else {
        return Ok(Admission::Untracked);
    };
    let source = fact.source.as_str();
    // An upgraded journal can already have a measurement as its current state.
    // Once tracked, unrelated state facts cannot reset the measurement cursor.
    let prior: Option<(i64, String)> = tx
        .query_row(
            "SELECT seq, payload FROM events WHERE run=?1 AND seq=coalesce(
                (SELECT seq FROM surface_measurement_heads WHERE run=?1 AND source=?2),
                (SELECT seq FROM surface_fact_heads WHERE run=?1 AND source=?2 AND kind='state')
            )",
            params![run, source],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((seq, payload)) = prior else {
        return Ok(Admission::Advance);
    };
    let envelope: FactEnvelope = serde_json::from_str(&payload)?;
    let Some(previous) = Measurement::decode(run, &envelope.payload)? else {
        return Ok(Admission::Advance);
    };
    ensure!(
        incoming.source_cursor >= previous.source_cursor,
        Code::SourceIdentityConflict.signed(
            Some(run), "source_measurement_cursor_gte", previous.source_cursor, incoming.source_cursor,
        )
    );
    if incoming.source_cursor > previous.source_cursor {
        return Ok(Admission::Advance);
    }
    ensure!(
        incoming.project == previous.project
            && incoming.value == previous.value
            && incoming.source_time_ms == previous.source_time_ms,
        Code::SourceIdentityConflict.required(Some(run), "source_measurement_cursor_immutable")
    );
    if incoming.valid_until_ms > previous.valid_until_ms {
        return Ok(Admission::Advance);
    }
    let next_seq: i64 = tx.query_row(
        "SELECT max(seq)+1 FROM events WHERE run=?1",
        [run],
        |row| row.get(0),
    )?;
    ensure!(
        fact.cause < next_seq,
        Code::InvalidCause.signed(Some(run), "event_cause_lt_next_seq", next_seq, fact.cause)
    );
    Ok(Admission::Replay { seq })
}

pub(super) fn advance(tx: &Transaction<'_>, run: &str, source: &str, seq: i64) -> Result<()> {
    tx.execute(
        "INSERT INTO surface_measurement_heads(run,source,seq) VALUES(?1,?2,?3)
         ON CONFLICT(run,source) DO UPDATE SET seq=excluded.seq",
        params![run, source, seq],
    )?;
    Ok(())
}
