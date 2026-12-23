//! A `glyph:<stream>` monitor observation, read from the bridge's own tables (the same
//! folded state the `glyph.event` facts carry). No file I/O: the bridge already ran.
use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use std::collections::BTreeMap;

use crate::monitors::model::{Observation, ObservationRefused, SourceStatus};
use crate::monitors::tick::{Backlog, BacklogRow};

/// The observation field that folds one row per `judgment` fact (the latest measured).
pub(crate) const JUDGMENT_FIELD: &str = "judgment";

/// Fields: `<name>` (last), `<name>.min`, `<name>.max`, `<name>.rate` per metric from its
/// latest closed window, plus `judgment` (latest measured). Counts: `glyph.event`s per
/// kind, `rejected` lines and `dropped` metric samples. Shape: the metric names.
pub(crate) fn observe(
    tx: &Transaction<'_>,
    run: &str,
    stream: &str,
    observed_at: u64,
) -> Result<Result<Observation, ObservationRefused>> {
    let source: Option<(String, i64, i64, i64, Option<f64>)> = tx
        .query_row(
            "SELECT state,last_event,rejected,dropped,judgment FROM glyph_sources WHERE run=? AND stream=?",
            params![run, stream],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .optional()?;
    let Some((state, last_event, rejected, dropped, judgment)) = source else {
        return Ok(Ok(empty(observed_at, SourceStatus::Unknown)));
    };
    let mut observation = empty(observed_at, SourceStatus::Running);
    if state == super::State::Ended.as_str() {
        observation.status = SourceStatus::Finished;
    }
    // lane:advfail (SYN-6427): a producer that reported its run failed reads Failed, over Ended.
    if super::lifecycle_failed(tx, run, stream)? {
        observation.status = SourceStatus::Failed;
    }
    observation.digest = last_event.to_string();
    if let Some(judgment) = judgment {
        observation.fields.insert(JUDGMENT_FIELD.into(), judgment);
    }
    let mut names = Vec::new();
    let mut statement = tx.prepare(
        "SELECT name,pub_last,pub_min,pub_max,pub_rate FROM glyph_windows WHERE run=? AND stream=? ORDER BY name",
    )?;
    let windows = statement.query_map(params![run, stream], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, Option<f64>>(1)?, r.get::<_, Option<f64>>(2)?,
            r.get::<_, Option<f64>>(3)?, r.get::<_, Option<f64>>(4)?))
    })?;
    for window in windows {
        let (name, last, min, max, rate) = window?;
        for (field, value) in [(name.clone(), last), (format!("{name}.min"), min), (format!("{name}.max"), max), (format!("{name}.rate"), rate)] {
            if let Some(value) = value {
                observation.fields.insert(field, value);
            }
        }
        names.push(name);
    }
    observation.shape = names.join(",");
    let mut statement = tx.prepare("SELECT kind,count FROM glyph_kind_counts WHERE run=? AND stream=?")?;
    let counts = statement.query_map(params![run, stream], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
    for count in counts {
        let (kind, count) = count?;
        observation.counts.insert(kind, u64::try_from(count).unwrap_or(0));
    }
    observation.counts.insert("rejected".into(), u64::try_from(rejected).unwrap_or(0));
    observation.counts.insert("dropped".into(), u64::try_from(dropped).unwrap_or(0));
    Ok(Ok(observation))
}

/// The `judgment` rows of `stream` journaled after seq `after` and before the latest one
/// (which the observation carries), oldest first, at most `max`; the rest are counted as
/// skipped. Each row's digest is its fact's seq, the digest an observation taken right after
/// it would have had. `after` is a monitor's last digest; one that is not a seq has none.
pub(crate) fn judgment_backlog(tx: &Transaction<'_>, run: &str, stream: &str, after: &str, max: usize) -> Result<Backlog> {
    let Ok(after) = after.parse::<i64>() else {
        return Ok(Backlog::default());
    };
    const ROWS: &str = "FROM events WHERE run=?1 AND kind=?2 AND seq>?3
         AND json_extract(payload,'$.source')=?4 AND json_extract(payload,'$.kind')=?5
         AND seq<(SELECT max(seq) FROM events WHERE run=?1 AND kind=?2
                  AND json_extract(payload,'$.source')=?4 AND json_extract(payload,'$.kind')=?5)";
    let kind = super::Kind::Judgment.as_str();
    let args = params![run, super::EVENT_KIND, after, stream, kind];
    let total: i64 = tx.query_row(&format!("SELECT count(*) {ROWS}"), args, |r| r.get(0))?;
    let mut statement = tx.prepare(&format!(
        "SELECT seq,json_extract(payload,'$.values.value') {ROWS} ORDER BY seq LIMIT ?6"
    ))?;
    let limit = i64::try_from(max).unwrap_or(i64::MAX);
    let rows = statement
        .query_map(params![run, super::EVENT_KIND, after, stream, kind, limit], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, Option<f64>>(1)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let read = u64::try_from(rows.len()).unwrap_or(u64::MAX);
    let rows = rows
        .into_iter()
        .filter_map(|(seq, value)| value.map(|value| BacklogRow { digest: seq.to_string(), value }))
        .collect();
    Ok(Backlog { rows, skipped: u64::try_from(total).unwrap_or(0).saturating_sub(read) })
}

fn empty(observed_at: u64, status: SourceStatus) -> Observation {
    Observation {
        digest: String::new(),
        changed_at_ms: observed_at,
        fields: BTreeMap::new(),
        counts: BTreeMap::new(),
        shape: String::new(),
        status,
        producer_disposition: None,
        disposition_label: None,
        source_evidence: None,
        measurement_state: BTreeMap::new(),
        reason: None,
    }
}
