//! The data of the views in a conversation, read from what the Glyph bridge journaled.
//!
//! One rule for every client: the points are the journal's metric windows and the readings they kept, so a view that ended
//! looks the same after a restart and when its producer's files are gone. Only the newest window may still be open. A value nobody measured stays `None`, never zero.

use anyhow::Result;
use engine_core::limits::{
    COMMAND_STREAM_PREFIX_CHARS, GLYPH_DETAIL_POINTS_MIN, INLINE_AUTOMATIC_WINDOWS_MIN, INLINE_FIELDS_MAX, INLINE_POINTS_MAX,
    INLINE_VIEWS_MAX, SIDE_LIVE_POLL_SECONDS,
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use std::collections::BTreeMap;

use super::inline_view::{Anchor, Definitions, InlineKind, InlineSpec, definitions};
use crate::{glyph_bridge::{self, detail::Reading}, monitors::model::SourceStatus, wakes::job_source::settled_status};

/// The points of one source, in the order the bridge wrote them.
pub(super) const SCHEMA: &str = "
CREATE INDEX IF NOT EXISTS inline_view_points ON events(run,json_extract(payload,'$.source'),seq)
    WHERE kind='glyph.event';";

/// What every command's stream says of itself at its end; not something the command measured.
const ENDING: [&str; 2] = ["exit_status", "duration_ms"];
const DONE: &str = "completed";
const TOTAL: &str = "total";
/// Metrics that count the steps of a run. A chart of one says nothing that its time axis does not.
const COUNTERS: [&str; 5] = ["epoch", "iteration", "step", "update", DONE];

/// The words of `PillState`, so that a view, its panel and its pill say the same.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum State {
    /// Nothing was measured yet.
    Waiting,
    Running,
    Done,
    Failed,
    /// Nothing arrives any more, and nobody knows a better end.
    Stale,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
struct Point {
    at_ms: i64,
    last: Option<f64>,
    min: Option<f64>,
    max: Option<f64>,
    /// How many readings the producer wrote in this window.
    #[serde(skip)]
    readings: i64,
}

/// One summary of a metric, and the readings it kept.
struct Window {
    whole: Point,
    kept: Vec<Reading>,
}

impl Point {
    fn of(at_ms: i64, value: Option<f64>) -> Self {
        Self { at_ms, last: value, min: value, max: value, readings: 0 }
    }

    /// Both as one point: its last value, and every value between its lowest and its highest.
    fn with(self, later: Self) -> Self {
        let either = |a: Option<f64>, b: Option<f64>, pick: fn(f64, f64) -> f64| match (a, b) {
            (Some(a), Some(b)) => Some(pick(a, b)),
            (a, b) => a.or(b),
        };
        Self {
            at_ms: later.at_ms,
            last: later.last,
            min: either(self.min, later.min, f64::min),
            max: either(self.max, later.max, f64::max),
            readings: self.readings + later.readings,
        }
    }
}

#[derive(Debug, Serialize)]
struct Series {
    name: String,
    unit: Option<String>,
    /// How many readings the producer wrote.
    readings: i64,
    last: Option<f64>,
    min: Option<f64>,
    max: Option<f64>,
    points: Vec<Point>,
}

#[derive(Debug, Serialize)]
struct View {
    id: String,
    /// Null for a view the runtime made itself.
    revision: Option<i64>,
    source: String,
    kind: InlineKind,
    title: String,
    fields: Vec<String>,
    anchor: Anchor,
    /// Where the step stands in the journal, for a client that no longer holds the step itself.
    seq: Option<i64>,
    /// How many summaries its longest line has: a client reads the view of a long run less often.
    summaries: usize,
    shown: bool,
    state: State,
    /// When the newest of the data was recorded.
    updated_ms: Option<i64>,
    series: Vec<Series>,
}

#[derive(Debug, Serialize)]
pub(crate) struct InlineViews {
    run: String,
    /// The end of the presentation journal, for the owner's own change of a view.
    revision: i64,
    views: Vec<View>,
    /// Older views that this reply leaves out.
    omitted: usize,
}

/// How far the source itself has got, before its values are looked at.
#[derive(Clone, Copy, PartialEq)]
enum Status {
    Moving,
    Quiet,
    Ended,
    Failed,
    Doubt,
}

fn status(db: &Connection, run: &str, stream: &str, now_ms: i64) -> Result<Status> {
    let row: Option<(String, Option<String>, Option<i64>, i64)> = db
        .prepare_cached("SELECT state,lifecycle,progress_ms,stall_ms FROM glyph_sources WHERE run=? AND stream=?")?
        .query_row(params![run, stream], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))
        .optional()?;
    let Some((state, lifecycle, progress_ms, stall_ms)) = row else { return Ok(Status::Quiet) };
    match lifecycle.as_deref() {
        Some("failed") => return Ok(Status::Failed),
        Some(glyph_bridge::IN_DOUBT | "cancelled") => return Ok(Status::Doubt),
        Some("completed") => return Ok(Status::Ended),
        _ => (),
    }
    if let Some(settled) = settled_status(db, run, stream)? {
        return Ok(if settled == SourceStatus::Failed { Status::Failed } else { Status::Ended });
    }
    if state == glyph_bridge::State::Ended.as_str() {
        return Ok(Status::Ended);
    }
    let quiet = state == glyph_bridge::State::Stalled.as_str()
        || progress_ms.is_some_and(|at| now_ms.saturating_sub(at) >= stall_ms);
    Ok(if quiet { Status::Quiet } else { Status::Moving })
}

/// Whether more data may come from `stream`.
pub(super) fn moving(db: &Connection, run: &str, stream: &str) -> Result<bool> {
    Ok(status(db, run, stream, super::retained_measurement::now_ms()?)? == Status::Moving)
}

/// Every metric of `stream`, each with all of its windows.
fn readings(db: &Connection, run: &str, stream: &str) -> Result<BTreeMap<String, Vec<Window>>> {
    let mut statement = db.prepare_cached(
        "SELECT json_extract(payload,'$.ids.name'),json_extract(payload,'$.observed_at'),
                json_extract(payload,'$.values.last'),json_extract(payload,'$.values.min'),
                json_extract(payload,'$.values.max'),COALESCE(json_extract(payload,'$.values.count'),0),
                json_extract(payload,'$.readings')
         FROM events WHERE run=?1 AND kind='glyph.event' AND json_extract(payload,'$.source')=?2
           AND json_extract(payload,'$.kind')='metric' ORDER BY seq",
    )?;
    let mut rows = statement.query(params![run, stream])?;
    let mut found: BTreeMap<String, Vec<Window>> = BTreeMap::new();
    while let Some(row) = rows.next()? {
        let Some(name) = row.get::<_, Option<String>>(0)? else { continue };
        let whole = Point { at_ms: row.get(1)?, last: row.get(2)?, min: row.get(3)?, max: row.get(4)?, readings: row.get(5)? };
        let ago: Vec<Reading> = row.get::<_, Option<String>>(6)?.map_or_else(|| Ok(Vec::new()), |text| serde_json::from_str(&text))?;
        let kept = ago
            .into_iter()
            .map(|(ago, value)| (whole.at_ms.saturating_sub(ago), value))
            .collect();
        found.entry(name).or_default().push(Window { whole, kept });
    }
    // The window that is open now: the bridge reads the source each second and writes the journal when a window closes.
    let mut statement = db.prepare_cached(
        "SELECT w.name,COALESCE(s.progress_ms,w.opened_ms),w.last,w.min,w.max,w.count,w.detail FROM glyph_windows w
         JOIN glyph_sources s ON s.run=w.run AND s.stream=w.stream WHERE w.run=? AND w.stream=? AND w.opened_ms IS NOT NULL",
    )?;
    let mut rows = statement.query(params![run, stream])?;
    while let Some(row) = rows.next()? {
        let whole = Point { at_ms: row.get(1)?, last: row.get(2)?, min: row.get(3)?, max: row.get(4)?, readings: row.get(5)? };
        let kept = glyph_bridge::detail::kept(row.get::<_, Option<String>>(6)?.as_deref())?;
        found.entry(row.get(0)?).or_default().push(Window { whole, kept });
    }
    Ok(found)
}

/// At most `most` points: neighbours become one that keeps their lowest, highest and last value. The first and the last
/// reading stay as they are, and a reading without a value stays a gap.
fn thinned(points: &[Point], most: usize) -> Vec<Point> {
    if points.len() <= most || most < 3 {
        return points.to_vec();
    }
    let inner = &points[1..points.len() - 1];
    let size = inner.len().div_ceil(most - 2);
    let mut kept = vec![points[0]];
    kept.extend(inner.chunks(size).filter_map(|part| part.iter().copied().reduce(Point::with)));
    kept.push(points[points.len() - 1]);
    kept
}

/// The line of WINDOWS in at most `most` points, the same share for each window. A run of many windows is its summaries.
fn line(windows: &[Window], most: usize) -> Vec<Point> {
    let share = most / windows.len().max(1);
    let mut before = None;
    let mut points = Vec::new();
    for window in windows {
        if share < GLYPH_DETAIL_POINTS_MIN || window.kept.is_empty() {
            points.push(window.whole);
        } else {
            points.extend(thinned(&spread(&window.kept, before), share));
        }
        before = Some(window.whole.at_ms);
    }
    thinned(&points, most)
}

/// Readings that the bridge found in one look came since the look before, so they stand evenly in that second.
fn spread(kept: &[Reading], mut before: Option<i64>) -> Vec<Point> {
    let look = i64::try_from(SIDE_LIVE_POLL_SECONDS * 1_000).unwrap_or(i64::MAX);
    let mut points = Vec::with_capacity(kept.len());
    for together in kept.chunk_by(|one, next| one.0 == next.0) {
        let (at_ms, count) = (together[0].0, i64::try_from(together.len()).unwrap_or(i64::MAX));
        let since = before.map_or(look, |before| at_ms.saturating_sub(before).clamp(0, look));
        points.extend((1..).zip(together).map(|(place, (_, value))| {
            Point::of(
                at_ms.saturating_sub(since.saturating_mul(count - place) / count),
                *value,
            )
        }));
        before = Some(at_ms);
    }
    points
}

fn series(name: &str, windows: &[Window], unit: Option<String>, kind: InlineKind) -> Series {
    let whole = windows.iter().map(|window| window.whole).reduce(|before, later| Point { last: later.last.or(before.last), ..before.with(later) });
    // Only a line is drawn from its points. The other kinds say one number for each field.
    let points_shown = if kind == InlineKind::Line { line(windows, INLINE_POINTS_MAX) } else { Vec::new() };
    Series {
        name: name.to_owned(),
        unit,
        readings: whole.map_or(0, |point| point.readings),
        last: whole.and_then(|point| point.last),
        min: whole.and_then(|point| point.min),
        max: whole.and_then(|point| point.max),
        points: points_shown,
    }
}

fn units(db: &Connection, run: &str, stream: &str) -> Result<BTreeMap<String, String>> {
    Ok(db
        .prepare_cached("SELECT name,unit FROM glyph_windows WHERE run=? AND stream=? AND unit IS NOT NULL")?
        .query_map(params![run, stream], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

/// Views that a long command or script gets by itself: one for its step, once it has something to follow.
fn automatic(db: &Connection, run: &str, defined: &Definitions) -> Result<Vec<(String, InlineSpec)>> {
    let mut statement = db.prepare_cached(
        "SELECT g.stream,c.turn,c.call_id FROM glyph_sources g
         JOIN effect_delivery d ON d.run=g.run
              AND substr(g.stream,-?2)=substr(d.operation,1,?2) AND substr(g.stream,-?2-1,1)='-'
         JOIN turn_step_calls c ON c.run=d.run AND c.effect_id=d.id
         WHERE g.run=?1 ORDER BY g.seq",
    )?;
    let launched = statement
        .query_map(params![run, i64::try_from(COMMAND_STREAM_PREFIX_CHARS)?], |row| {
            Ok((row.get::<_, String>(0)?, Anchor { turn: row.get(1)?, tool: row.get(2)? }))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut counted = db.prepare_cached(
        "SELECT json_extract(payload,'$.ids.name'),count(*) FROM events
         WHERE run=?1 AND kind='glyph.event' AND json_extract(payload,'$.source')=?2
           AND json_extract(payload,'$.kind')='metric' GROUP BY 1 ORDER BY 1",
    )?;
    let mut made = Vec::new();
    for (stream, anchor) in launched {
        // The agent already shows this source where it wants it.
        if defined.views.values().any(|view| view.spec.source == stream) {
            continue;
        }
        let names = counted
            .query_map(params![run, stream], |row| Ok((row.get::<_, String>(0)?, row.get::<_, usize>(1)?)))?
            .collect::<rusqlite::Result<BTreeMap<_, _>>>()?;
        let measured = |name: &&String| !ENDING.contains(&name.as_str());
        let often = |name: &&String| names[*name] >= INLINE_AUTOMATIC_WINDOWS_MIN;
        let metric = names.keys().filter(measured).filter(often).find(|name| !COUNTERS.contains(&name.as_str()) && *name != TOTAL);
        let (kind, title, fields) = if names.contains_key(DONE) && names.contains_key(TOTAL) {
            (InlineKind::Progress, "Progress".to_owned(), vec![DONE.to_owned(), TOTAL.to_owned()])
        } else if let Some(name) = metric {
            (InlineKind::Line, name.clone(), vec![name.clone()])
        } else {
            continue;
        };
        made.push((format!("auto:{stream}"), InlineSpec { source: stream, kind, title, fields, anchor: Some(anchor) }));
    }
    Ok(made)
}

fn drawn(db: &Connection, run: &str, id: String, spec: InlineSpec, revision: Option<i64>, shown: bool, now_ms: i64) -> Result<Option<View>> {
    let InlineSpec { source, kind, title, mut fields, anchor: Some(anchor) } = spec else { return Ok(None) };
    let held = readings(db, run, &source)?;
    let exit_failed = held.get(ENDING[0]).and_then(|windows| windows.last()).and_then(|window| window.whole.last).is_some_and(|code| code != 0.0);
    if fields.is_empty() {
        fields = held.keys().filter(|name| !ENDING.contains(&name.as_str())).take(INLINE_FIELDS_MAX).cloned().collect();
    }
    let mut units = units(db, run, &source)?;
    let (mut updated_ms, mut summaries) = (None, 0);
    let mut lines = Vec::with_capacity(fields.len());
    for name in &fields {
        let windows = held.get(name).map_or(&[][..], Vec::as_slice);
        summaries = summaries.max(windows.len());
        updated_ms = updated_ms.max(windows.last().map(|window| window.whole.at_ms));
        lines.push(series(name, windows, units.remove(name), kind));
    }
    let state = match status(db, run, &source, now_ms)? {
        Status::Failed => State::Failed,
        Status::Ended if exit_failed => State::Failed,
        Status::Ended => State::Done,
        Status::Quiet | Status::Doubt => State::Stale,
        Status::Moving if updated_ms.is_none() => State::Waiting,
        Status::Moving => State::Running,
    };
    let seq = db
        .prepare_cached(
            "SELECT e.seq FROM fact_metadata f JOIN events e USING(run,seq)
             WHERE f.run=? AND f.turn=? AND e.kind='tool.started' AND json_extract(e.payload,'$.tool_id')=?",
        )?
        .query_row(params![run, anchor.turn, anchor.tool], |row| row.get(0))
        .optional()?;
    Ok(Some(View { id, revision, source, kind, title, fields, anchor, seq, summaries, shown, state, updated_ms, series: lines }))
}

/// The newest views of `run`, in the order they were made.
pub(crate) fn read(db: &Connection, run: &str) -> Result<InlineViews> {
    read_at(db, run, super::retained_measurement::now_ms()?)
}

fn read_at(db: &Connection, run: &str, now_ms: i64) -> Result<InlineViews> {
    let defined = definitions(db, run)?;
    let revision = db.query_row(
        "SELECT COALESCE(max(seq),0) FROM events WHERE run=? AND kind='agent.ui.changed'", [run], |row| row.get(0),
    )?;
    let mut asked: Vec<(String, InlineSpec, Option<i64>, bool)> = automatic(db, run, &defined)?.into_iter()
        .map(|(id, spec)| { let shown = !defined.closed.contains(&id); (id, spec, None, shown) })
        .collect();
    let mut made: Vec<_> = defined.views.into_iter().map(|(id, view)| (id, view.spec, Some(view.revision), view.shown)).collect();
    made.sort_by_key(|(_, _, revision, _)| *revision);
    asked.append(&mut made);
    let omitted = asked.len().saturating_sub(INLINE_VIEWS_MAX);
    let mut views = Vec::with_capacity(asked.len() - omitted);
    for (id, spec, revision, shown) in asked.into_iter().skip(omitted) {
        views.extend(drawn(db, run, id, spec, revision, shown, now_ms)?);
    }
    Ok(InlineViews { run: run.to_owned(), revision, views, omitted })
}

#[cfg(test)]
#[path = "inline_view_tests.rs"]
mod tests;

#[cfg(test)]
#[test]
fn spreading_points_at_the_clock_limits_stays_in_range() {
    let points = spread(
        &[(i64::MIN, None), (i64::MIN, None), (i64::MAX, None)],
        None,
    );
    assert_eq!(points[0].at_ms, i64::MIN);
    assert_eq!(points[2].at_ms, i64::MAX);
}
