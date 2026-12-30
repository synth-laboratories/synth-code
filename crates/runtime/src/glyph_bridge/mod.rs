//! The Glyph bridge (SIDE_AGENTS_SPEC.md §2.2, SYN-6431): the ticker follows each Glyph
//! source registered in a run and journals typed `glyph.event` facts. Lifecycle rows are
//! journaled one for one; metric samples fold into windowed summaries. Cursors, windows
//! and the facts commit in the ticker's transaction, so a restart resumes exactly.
pub(crate) mod detail;
mod follow;
mod observe;
pub(crate) mod register_op;
mod row;
pub(crate) mod view_intent_op; // SYN-6551

use anyhow::{Context, Result, ensure};
use engine_core::limits::{
    GLYPH_METRIC_NAMES_MAX, GLYPH_METRIC_WINDOW_SECONDS, GLYPH_PASS_ROWS_MAX, GLYPH_STALL_SECONDS,
    MONITOR_NAME_CHARS_MAX,
};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

use crate::command_result::{Channel, JobState};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, RowKind};
use detail::{Detail, Reading};
use row::{Class, Row};

pub(crate) use observe::{JUDGMENT_FIELD, judgment_backlog, observe};

/// The journal kind every bridge fact uses.
pub(crate) const EVENT_KIND: &str = "glyph.event";
pub(crate) const REGISTERED_KIND: &str = "glyph.source.registered";
const MS_PER_SECOND: u64 = 1_000;

/// Migration step `glyph_v1` (lane:glyph).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS glyph_sources(
    run TEXT NOT NULL, stream TEXT NOT NULL, endpoint TEXT NOT NULL,
    window_ms INTEGER NOT NULL, stall_ms INTEGER NOT NULL, seq INTEGER NOT NULL,
    state TEXT NOT NULL, progress_ms INTEGER, rejected INTEGER NOT NULL DEFAULT 0,
    dropped INTEGER NOT NULL DEFAULT 0, last_event INTEGER NOT NULL DEFAULT 0, judgment REAL,
    PRIMARY KEY(run,stream));
CREATE TABLE IF NOT EXISTS glyph_cursors(
    run TEXT NOT NULL, stream TEXT NOT NULL, file TEXT NOT NULL, offset INTEGER NOT NULL,
    PRIMARY KEY(run,stream,file));
CREATE TABLE IF NOT EXISTS glyph_windows(
    run TEXT NOT NULL, stream TEXT NOT NULL, name TEXT NOT NULL,
    opened_ms INTEGER, first REAL, last REAL, min REAL, max REAL,
    count INTEGER NOT NULL DEFAULT 0, unavailable INTEGER NOT NULL DEFAULT 0,
    pub_last REAL, pub_min REAL, pub_max REAL, pub_rate REAL,
    PRIMARY KEY(run,stream,name));
CREATE TABLE IF NOT EXISTS glyph_kind_counts(
    run TEXT NOT NULL, stream TEXT NOT NULL, kind TEXT NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY(run,stream,kind));";

/// Migration step `glyph_lifecycle_v1` (lane:advfail, SYN-6427): the `lifecycle` of the last
/// run-subject `*:progress` row each source read (e.g. `running`, `completed`, `failed`).
/// Additive and idempotent: an older journal gains the column once, with no lifecycle seen.
pub(crate) fn migrate_lifecycle(tx: &Transaction<'_>) -> Result<()> {
    let present: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('glyph_sources') WHERE name='lifecycle')",
        [],
        |r| r.get(0),
    )?;
    if !present {
        tx.execute_batch("ALTER TABLE glyph_sources ADD COLUMN lifecycle TEXT")?;
    }
    Ok(())
}

/// Migration step `glyph_units_v1`: the unit each metric last came with, for the views that print it.
pub(crate) fn migrate_units(tx: &Transaction<'_>) -> Result<()> {
    let present: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('glyph_windows') WHERE name='unit')",
        [],
        |r| r.get(0),
    )?;
    if !present {
        tx.execute_batch("ALTER TABLE glyph_windows ADD COLUMN unit TEXT")?;
    }
    Ok(())
}

/// Migration step `glyph_detail_v1`: the readings of a metric's open window, and how many windows it has closed.
pub(crate) fn migrate_detail(tx: &Transaction<'_>) -> Result<()> {
    let present: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('glyph_windows') WHERE name='detail')",
        [],
        |r| r.get(0),
    )?;
    if !present {
        tx.execute_batch(
            "ALTER TABLE glyph_windows ADD COLUMN detail TEXT;
             ALTER TABLE glyph_windows ADD COLUMN closed INTEGER NOT NULL DEFAULT 0;",
        )?;
    }
    Ok(())
}

/// Run lifecycles a producer reports when its run failed or cannot say how it ended.
const FAILED_LIFECYCLES: [&str; 2] = [FAILED, IN_DOUBT];
const COMPLETED: &str = "completed";
const FAILED: &str = "failed";
/// The run stopped and nothing recorded how.
pub(crate) const IN_DOUBT: &str = "in_doubt";
/// Run lifecycles that end the run; a later non-terminal snapshot never replaces one.
const TERMINAL_LIFECYCLES: [&str; 4] = [COMPLETED, FAILED, IN_DOUBT, "cancelled"];

/// How `stream`'s run ended, as far as the bridge has read.
pub(crate) struct Closed {
    pub(crate) in_doubt: bool,
    /// When the bridge learned of it: the run ended no later than this.
    pub(crate) seen_ms: i64,
}

/// The run's ending once the bridge has read a terminal lifecycle, or found its worker gone.
pub(crate) fn closed(db: &rusqlite::Connection, run: &str, stream: &str) -> Result<Option<Closed>> {
    let read: Option<(Option<String>, Option<i64>)> = db
        .query_row(
            "SELECT lifecycle,progress_ms FROM glyph_sources WHERE run=? AND stream=?",
            params![run, stream],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((Some(lifecycle), Some(seen_ms))) = read else { return Ok(None) };
    Ok(TERMINAL_LIFECYCLES.contains(&lifecycle.as_str())
        .then_some(Closed { in_doubt: lifecycle == IN_DOUBT, seen_ms }))
}

/// Whether `stream`'s last run lifecycle is a failure (lane:advfail).
pub(crate) fn lifecycle_failed(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<bool> {
    let lifecycle: Option<String> = tx
        .query_row("SELECT lifecycle FROM glyph_sources WHERE run=? AND stream=?", params![run, stream], |r| r.get(0))
        .optional()?
        .flatten();
    Ok(lifecycle.is_some_and(|lifecycle| FAILED_LIFECYCLES.contains(&lifecycle.as_str())))
}

/// The closed `glyph.event` kinds.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) enum Kind {
    #[serde(rename = "request")]
    Request,
    #[serde(rename = "attempt.started")]
    AttemptStarted,
    #[serde(rename = "attempt.finished")]
    AttemptFinished,
    #[serde(rename = "judgment")]
    Judgment,
    #[serde(rename = "metric")]
    Metric,
    #[serde(rename = "source.ended")]
    SourceEnded,
    #[serde(rename = "source.stalled")]
    SourceStalled,
}

impl Kind {
    pub(crate) const ALL: [Self; 7] = [
        Self::Request,
        Self::AttemptStarted,
        Self::AttemptFinished,
        Self::Judgment,
        Self::Metric,
        Self::SourceEnded,
        Self::SourceStalled,
    ];

    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Request => "request",
            Self::AttemptStarted => "attempt.started",
            Self::AttemptFinished => "attempt.finished",
            Self::Judgment => "judgment",
            Self::Metric => "metric",
            Self::SourceEnded => "source.ended",
            Self::SourceStalled => "source.stalled",
        }
    }

    pub(crate) fn parse(raw: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|kind| kind.as_str() == raw)
    }
}

/// Whether a `glyph.event` payload matches the signal `glyph:<stream>[/kind]`.
pub(crate) fn signal_matches(payload: &str, stream: &str, kind: Option<Kind>) -> Result<bool> {
    let payload: Value = serde_json::from_str(payload).context("glyph_event_payload_invalid")?;
    let same_stream = payload.get("source").and_then(Value::as_str) == Some(stream);
    let same_kind = kind.is_none_or(|kind| payload.get("kind").and_then(Value::as_str) == Some(kind.as_str()));
    Ok(same_stream && same_kind)
}

/// Following state of a registered source.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum State {
    Following,
    Stalled,
    /// Nothing more will come, whether the run went well or not; the lifecycle says which.
    Ended,
}

impl State {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Following => "following",
            Self::Stalled => "stalled",
            Self::Ended => "ended",
        }
    }

    fn parse(raw: &str) -> Result<Self> {
        [Self::Following, Self::Stalled, Self::Ended]
            .into_iter()
            .find(|state| state.as_str() == raw)
            .with_context(|| format!("glyph_source_state_invalid: {raw}"))
    }
}

/// A Glyph source to follow. `window_ms`/`stall_ms` are profile data; absent means the
/// `limits.toml` default.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Registration {
    pub(crate) stream: String,
    pub(crate) endpoint: PathBuf,
    #[serde(default)]
    pub(crate) window_ms: Option<u64>,
    #[serde(default)]
    pub(crate) stall_ms: Option<u64>,
}

/// Register a Glyph source in `run`; the next ticker pass starts following it.
pub(crate) fn register(tx: &Transaction<'_>, run: &str, registration: &Registration) -> Result<i64> {
    let stream = registration.stream.as_str();
    ensure!(
        !stream.is_empty() && !stream.contains('/') && stream.chars().count() <= MONITOR_NAME_CHARS_MAX,
        "glyph_source_stream_invalid: {stream}"
    );
    let window_ms = registration.window_ms.unwrap_or(GLYPH_METRIC_WINDOW_SECONDS * MS_PER_SECOND);
    let stall_ms = registration.stall_ms.unwrap_or(GLYPH_STALL_SECONDS * MS_PER_SECOND);
    ensure!(window_ms > 0 && stall_ms > 0, "glyph_source_interval_zero: {stream}");
    let exists: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM glyph_sources WHERE run=? AND stream=?)",
        params![run, stream],
        |r| r.get(0),
    )?;
    ensure!(!exists, "glyph_source_already_registered: {stream}");
    let endpoint = registration.endpoint.to_str().context("glyph_source_endpoint_not_utf8")?;
    let cause: i64 = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [run], |r| r.get(0))?;
    let seq = append_explicit(
        tx,
        run,
        REGISTERED_KIND,
        cause,
        json!({"source": stream, "endpoint": endpoint, "window_ms": window_ms, "stall_ms": stall_ms}),
        metadata(stream),
    )?;
    tx.execute(
        "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state) VALUES(?,?,?,?,?,?,?)",
        params![run, stream, endpoint, window_ms, stall_ms, seq, State::Following.as_str()],
    )?;
    Ok(seq)
}

fn metadata(stream: &str) -> FactMetadata<'_> {
    FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("glyph_bridge"),
        subject: SubjectId::Source(stream),
        turn: None,
        kind_version: 1,
    }
}

struct Followed {
    run: String,
    stream: String,
    endpoint: String,
    window_ms: u64,
    stall_ms: u64,
    cause: i64,
    state: State,
    progress_ms: Option<i64>,
}

/// The bridge's share of a ticker pass: observation before wakes.
pub(crate) fn pass(tx: &Transaction<'_>, observed_ms: i64) -> Result<()> {
    let sources: Vec<(String, String)> = tx
        .prepare("SELECT run,stream FROM glyph_sources WHERE state<>? ORDER BY run,stream")?
        .query_map([State::Ended.as_str()], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    for (run, stream) in sources {
        let row = set_aside::Row::new(RowKind::GlyphSource, &run, &stream);
        set_aside::guard(tx, row, observed_ms, || follow_source(tx, &followed(tx, &run, &stream)?, observed_ms))?;
    }
    Ok(())
}

fn followed(tx: &Transaction<'_>, run: &str, stream: &str) -> Result<Followed> {
    let (endpoint, window_ms, stall_ms, cause, progress_ms, state) = tx.query_row(
        "SELECT endpoint,window_ms,stall_ms,seq,progress_ms,state FROM glyph_sources WHERE run=?1 AND stream=?2",
        params![run, stream],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get::<_, String>(5)?)),
    )?;
    let state = State::parse(&state)?;
    Ok(Followed { run: run.to_owned(), stream: stream.to_owned(), endpoint, window_ms, stall_ms, cause, state, progress_ms })
}

fn follow_source(tx: &Transaction<'_>, source: &Followed, observed_ms: i64) -> Result<()> {
    let mut budget = GLYPH_PASS_ROWS_MAX;
    let mut ended = false;
    let mut progressed = false;
    // Asked before the rows are read: once its writers are gone, nothing can add to them.
    let channel = crate::command_result::channel(tx, &source.run, &source.stream)?;
    let script_closed = script_closed(tx, source)?;
    // Every pass, not only at the end: a killed supervisor writes no terminal row.
    if crate::command_run::is_job_stream(&source.stream) {
        crate::evaluated_grade::collect(tx, &source.run, &source.stream, source.cause)?;
    }
    let files = follow::files(Path::new(&source.endpoint))
        .with_context(|| format!("glyph_source_unreadable: {}", source.stream))?;
    for file in files {
        let key = file.to_string_lossy().into_owned();
        let offset: i64 = tx
            .query_row(
                "SELECT offset FROM glyph_cursors WHERE run=? AND stream=? AND file=?",
                params![source.run, source.stream, key],
                |r| r.get(0),
            )
            .optional()?
            .unwrap_or(0);
        let lines = follow::lines(&file, u64::try_from(offset).unwrap_or(0), budget)
            .with_context(|| format!("glyph_source_unreadable: {key}"))?;
        let Some((_, next)) = lines.last() else { continue };
        let next = i64::try_from(*next).context("glyph_cursor_overflow")?;
        budget -= lines.len();
        progressed = true;
        for (line, _) in &lines {
            ended |= ingest(tx, source, line, observed_ms)?;
        }
        tx.execute(
            "INSERT INTO glyph_cursors(run,stream,file,offset) VALUES(?,?,?,?)
             ON CONFLICT(run,stream,file) DO UPDATE SET offset=excluded.offset",
            params![source.run, source.stream, key, next],
        )?;
        if budget == 0 {
            break;
        }
    }
    let mut lost = None;
    if !ended && budget > 0 {
        match channel {
            Channel::Open => ended = script_closed,
            // The supervisor recorded the exit and could not write its last row.
            Channel::Closed { ended: exit, status, duration_ms } => {
                command_exit(tx, source, status.map(|status| status as f64), duration_ms as f64, observed_ms)?;
                let lifecycle = if exit.state == JobState::Done { COMPLETED } else { FAILED };
                set_lifecycle(tx, source, lifecycle)?;
                ended = true;
            }
            Channel::Lost(doubt) => {
                set_lifecycle(tx, source, IN_DOUBT)?;
                (ended, lost) = (true, Some(doubt));
            }
        }
    }
    close_windows(tx, source, observed_ms, ended)?;
    if ended {
        let values = lost.map_or_else(|| json!({}), |doubt| json!({"reason": doubt.code()}));
        journal(tx, source, Kind::SourceEnded, json!({}), values, observed_ms)?;
        set_state(tx, source, State::Ended, observed_ms)?;
    } else if progressed {
        set_state(tx, source, State::Following, observed_ms)?;
    } else if source.state == State::Following {
        let since = source.progress_ms.unwrap_or(observed_ms);
        if since == observed_ms {
            set_state(tx, source, State::Following, observed_ms)?;
        } else if u64::try_from(observed_ms - since).unwrap_or(0) >= source.stall_ms {
            journal(tx, source, Kind::SourceStalled, json!({}), json!({"quiet_ms": observed_ms - since}), observed_ms)?;
            tx.execute(
                "UPDATE glyph_sources SET state=? WHERE run=? AND stream=?",
                params![State::Stalled.as_str(), source.run, source.stream],
            )?;
        }
    }
    Ok(())
}

/// Whether the supervisor of a launched script wrote its receipt, which it does after the last row.
fn script_closed(tx: &Transaction<'_>, source: &Followed) -> Result<bool> {
    if !crate::surface::native::is_script_launch(tx, &source.run, &source.stream)? {
        return Ok(false);
    }
    let Some(root) = Path::new(&source.endpoint).parent() else { return Ok(false) };
    root.join(crate::script_result::EXIT_RECORD).try_exists()
        .with_context(|| format!("glyph_source_unreadable: {}", source.stream))
}

/// A command's terminal samples. The job's last grades come first, so the wake its ending
/// causes carries both.
fn command_exit(
    tx: &Transaction<'_>, source: &Followed, status: Option<f64>, duration_ms: f64, observed_ms: i64,
) -> Result<()> {
    crate::evaluated_grade::collect(tx, &source.run, &source.stream, source.cause)?;
    if status == Some(0.0) {
        crate::command_result::collect_comparison(tx, &source.run, &source.stream)?;
    }
    sample(tx, source, "exit_status", status, observed_ms)?;
    sample(tx, source, "duration_ms", Some(duration_ms), observed_ms)?;
    close_windows(tx, source, observed_ms, true)
}

/// Keep what the run last said of itself. A terminal lifecycle is never replaced by another kind.
fn set_lifecycle(tx: &Transaction<'_>, source: &Followed, lifecycle: &str) -> Result<()> {
    tx.execute(
        "UPDATE glyph_sources SET lifecycle=?1 WHERE run=?2 AND stream=?3
         AND (?1 IN (?4,?5,?6,?7) OR lifecycle IS NULL OR lifecycle NOT IN (?4,?5,?6,?7))",
        params![lifecycle, source.run, source.stream,
            TERMINAL_LIFECYCLES[0], TERMINAL_LIFECYCLES[1], TERMINAL_LIFECYCLES[2], TERMINAL_LIFECYCLES[3]],
    )?;
    Ok(())
}

fn set_state(tx: &Transaction<'_>, source: &Followed, state: State, observed_ms: i64) -> Result<()> {
    tx.execute(
        "UPDATE glyph_sources SET state=?,progress_ms=? WHERE run=? AND stream=?",
        params![state.as_str(), observed_ms, source.run, source.stream],
    )?;
    Ok(())
}

/// One line; returns whether it ended the source.
fn ingest(tx: &Transaction<'_>, source: &Followed, line: &[u8], observed_ms: i64) -> Result<bool> {
    let row = match Row::parse(line) {
        Ok(row) => row,
        Err(_) => {
            tx.execute(
                "UPDATE glyph_sources SET rejected=rejected+1 WHERE run=? AND stream=?",
                params![source.run, source.stream],
            )?;
            return Ok(false);
        }
    };
    match row.classify() {
        Class::Lifecycle { kind, ids, values } => {
            if kind == Kind::Judgment
                && let Some(value) = values.get("value").and_then(Value::as_f64)
            {
                tx.execute(
                    "UPDATE glyph_sources SET judgment=? WHERE run=? AND stream=?",
                    params![value, source.run, source.stream],
                )?;
            }
            journal(tx, source, kind, ids, values, observed_ms)?;
        }
        Class::Metric { name, value, unit } => {
            sample(tx, source, &name, value, observed_ms)?;
            if let Some(unit) = unit {
                tx.execute(
                    "UPDATE glyph_windows SET unit=?1 WHERE run=?2 AND stream=?3 AND name=?4 AND unit IS NOT ?1",
                    params![unit, source.run, source.stream, name],
                )?;
            }
        }
        Class::Counted { completed, total } => {
            sample(tx, source, "completed", Some(completed), observed_ms)?;
            sample(tx, source, "total", Some(total), observed_ms)?;
        }
        // lane:advfail: the run's lifecycle, kept for `observe` (failed/in_doubt read Failed).
        // lane:scriptlaunch (SYN-6629): a run's producers (a launched script and the worker that
        // closes it after a kill) are read in directory order, not write order, so a terminal
        // lifecycle is never replaced by a non-terminal one read later in the same pass.
        Class::Progress { lifecycle } => {
            // The supervisor's last row ends a command, however it ended: only a clean one is
            // also finalized.
            let exit = source.stream.starts_with(crate::command_run::STREAM_PREFIX).then(|| row.command_exit()).flatten();
            if let Some((status, duration_ms)) = exit {
                command_exit(tx, source, Some(f64::from(status)), f64::from(duration_ms), observed_ms)?;
            }
            set_lifecycle(tx, source, &lifecycle)?;
            return Ok(exit.is_some());
        }
        Class::Ended => return Ok(true),
        Class::Skipped => {}
    }
    Ok(false)
}

fn sample(tx: &Transaction<'_>, source: &Followed, name: &str, value: Option<f64>, observed_ms: i64) -> Result<()> {
    let held: Option<(bool, Option<String>, usize)> = tx
        .prepare_cached("SELECT opened_ms IS NOT NULL,detail,closed FROM glyph_windows WHERE run=? AND stream=? AND name=?")?
        .query_row(params![source.run, source.stream, name], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
        .optional()?;
    if held.is_none() {
        let names: i64 = tx.query_row(
            "SELECT count(*) FROM glyph_windows WHERE run=? AND stream=?",
            params![source.run, source.stream],
            |r| r.get(0),
        )?;
        if usize::try_from(names).unwrap_or(usize::MAX) >= GLYPH_METRIC_NAMES_MAX {
            tx.execute(
                "UPDATE glyph_sources SET dropped=dropped+1 WHERE run=? AND stream=?",
                params![source.run, source.stream],
            )?;
            return Ok(());
        }
        tx.execute(
            "INSERT INTO glyph_windows(run,stream,name) VALUES(?,?,?)",
            params![source.run, source.stream, name],
        )?;
    }
    let detail = match held {
        Some((true, detail, _)) => detail.map(|detail| serde_json::from_str(&detail)).transpose().context("glyph_window_detail_unreadable")?,
        Some((false, _, closed)) => Detail::open(closed),
        None => Detail::open(0),
    };
    if let Some(mut detail) = detail {
        detail.add(observed_ms, value);
        tx.prepare_cached("UPDATE glyph_windows SET detail=? WHERE run=? AND stream=? AND name=?")?
            .execute(params![serde_json::to_string(&detail)?, source.run, source.stream, name])?;
    }
    match value {
        Some(value) => tx.execute(
            "UPDATE glyph_windows SET opened_ms=COALESCE(opened_ms,?1), first=COALESCE(first,?2), last=?2,
             min=min(COALESCE(min,?2),?2), max=max(COALESCE(max,?2),?2), count=count+1
             WHERE run=?3 AND stream=?4 AND name=?5",
            params![observed_ms, value, source.run, source.stream, name],
        )?,
        None => tx.execute(
            "UPDATE glyph_windows SET opened_ms=COALESCE(opened_ms,?1), unavailable=unavailable+1
             WHERE run=?2 AND stream=?3 AND name=?4",
            params![observed_ms, source.run, source.stream, name],
        )?,
    };
    Ok(())
}

/// Journal one `metric` summary per window that is due (or every open window at end).
fn close_windows(tx: &Transaction<'_>, source: &Followed, observed_ms: i64, all: bool) -> Result<()> {
    type Window = (String, i64, Option<f64>, Option<f64>, Option<f64>, Option<f64>, i64, i64, Option<String>);
    let due: Vec<Window> = {
        let mut statement = tx.prepare(
            "SELECT name,opened_ms,first,last,min,max,count,unavailable,detail FROM glyph_windows
             WHERE run=? AND stream=? AND opened_ms IS NOT NULL AND (? OR ?-opened_ms>=?) ORDER BY name",
        )?;
        let window_ms = i64::try_from(source.window_ms).unwrap_or(i64::MAX);
        let rows = statement.query_map(params![source.run, source.stream, all, observed_ms, window_ms], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?, r.get(7)?, r.get(8)?))
        })?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    for (name, opened_ms, first, last, min, max, count, unavailable, detail) in due {
        let elapsed_ms = observed_ms.saturating_sub(opened_ms).max(1);
        let rate = first.zip(last).map(|(first, last)| (last - first) * MS_PER_SECOND as f64 / elapsed_ms as f64);
        let values = json!({
            "last": last, "min": min, "max": max, "rate": rate, "count": count,
            "unavailable": unavailable, "window_ms": elapsed_ms,
        });
        journal_with(tx, source, Kind::Metric, json!({"name": name}), values, observed_ms, &detail::kept(detail.as_deref())?)?;
        tx.execute(
            "UPDATE glyph_windows SET opened_ms=NULL,first=NULL,last=NULL,min=NULL,max=NULL,count=0,unavailable=0,
             detail=NULL,closed=closed+1,pub_last=COALESCE(?1,pub_last),pub_min=COALESCE(?2,pub_min),pub_max=COALESCE(?3,pub_max),
             pub_rate=COALESCE(?4,pub_rate) WHERE run=?5 AND stream=?6 AND name=?7",
            params![last, min, max, rate, source.run, source.stream, name],
        )?;
    }
    Ok(())
}

fn journal(tx: &Transaction<'_>, source: &Followed, kind: Kind, ids: Value, values: Value, observed_ms: i64) -> Result<()> {
    journal_with(tx, source, kind, ids, values, observed_ms, &[])
}

/// READINGS stand beside `values`, which wakes and agents read: they are for the views alone.
fn journal_with(
    tx: &Transaction<'_>, source: &Followed, kind: Kind, ids: Value, values: Value, observed_ms: i64, readings: &[Reading],
) -> Result<()> {
    let mut payload = json!({
        "source": source.stream, "kind": kind.as_str(), "ids": ids, "values": values, "observed_at": observed_ms,
    });
    if !readings.is_empty() {
        payload["readings"] = readings.iter().map(|(at_ms, value)| json!([observed_ms - at_ms, value])).collect();
    }
    let seq = append_explicit(tx, &source.run, EVENT_KIND, source.cause, payload, metadata(&source.stream))?;
    tx.execute(
        "UPDATE glyph_sources SET last_event=? WHERE run=? AND stream=?",
        params![seq, source.run, source.stream],
    )?;
    tx.execute(
        "INSERT INTO glyph_kind_counts(run,stream,kind,count) VALUES(?,?,?,1)
         ON CONFLICT(run,stream,kind) DO UPDATE SET count=count+1",
        params![source.run, source.stream, kind.as_str()],
    )?;
    crate::surface::native::record_script_launch_event(
        tx,
        &source.run,
        &source.stream,
        seq,
        kind.as_str(),
        &ids,
        &values,
        observed_ms,
    )?;
    Ok(())
}

#[cfg(test)]
#[path = "lifecycle_tests.rs"]
mod lifecycle_tests; // lane:advfail
