//! SYN-6431: the Glyph bridge on a real journal through `wakes::ticker::journal_pass` at
//! injected time. Fixtures are recorded Glyph v2 producer files from the synth_glyph
//! adopter corpus, each with the output of the real `glyph-fold` binary beside it.
use super::{initialize, request};
use crate::glyph_bridge::{self, Kind, Registration};
use crate::monitors::model::{Badge, Better, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source};
use crate::wakes::{self, Pass, SignalSource};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::io::Write;
use std::path::{Path, PathBuf};

const RUN: &str = "routing";
const OWNER: &str = "side";
const STREAM: &str = "rl";
const WINDOW_MS: u64 = 10_000;
const ARCHIVE: &str = include_str!("../glyph_bridge/fixtures/rlvr-three-actor-archive.ndjson");
const ARCHIVE_FOLD: &str = include_str!("../glyph_bridge/fixtures/rlvr-three-actor-archive.fold.json");
const METRICS: &str = include_str!("../glyph_bridge/fixtures/sft-275m-live.ndjson");
const HILLCLIMB: &str = include_str!(
    "../glyph_bridge/fixtures/hillclimb-gepa/producers/6558be20-f5e7-4503-93d2-1bd2968afa0c/64886276-a08e-4057-9ed8-89222f6d457e.ndjson"
);
const HILLCLIMB_PRODUCER: &str = "producers/6558be20-f5e7-4503-93d2-1bd2968afa0c/64886276-a08e-4057-9ed8-89222f6d457e.ndjson";
/// `synth_glyph.cli.project` of the fixture dir; `tests/test_glyph_bridge_hillclimb.py` pins it.
const HILLCLIMB_FOLD: &str = include_str!("../glyph_bridge/fixtures/hillclimb-gepa.fold.json");
const METRICS_FOLD: &str = include_str!("../glyph_bridge/fixtures/sft-275m-live.fold.json");

fn configured(db: Connection) -> Result<Connection> {
    let mut db = initialize(db)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    Ok(db)
}

fn scratch(tag: &str) -> Result<PathBuf> {
    let dir = std::env::temp_dir().join(format!("sc-glyph-{tag}-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    Ok(std::fs::canonicalize(&dir)?)
}

fn register(db: &mut Connection, endpoint: &Path) -> Result<()> {
    let tx = db.transaction()?;
    let registration = Registration {
        stream: STREAM.into(),
        endpoint: endpoint.to_path_buf(),
        window_ms: Some(WINDOW_MS),
        stall_ms: None,
    };
    glyph_bridge::register(&tx, RUN, &registration)?;
    tx.commit()?;
    Ok(())
}

fn pass(db: &mut Connection, observed_ms: i64) -> Result<Pass> {
    let tx = db.transaction()?;
    let pass = wakes::ticker::journal_pass(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn append(path: &Path, text: &str) -> Result<()> {
    std::fs::OpenOptions::new().create(true).append(true).open(path)?.write_all(text.as_bytes())?;
    Ok(())
}

fn events(db: &Connection) -> Result<Vec<Value>> {
    let mut statement = db.prepare("SELECT payload FROM events WHERE run=? AND kind='glyph.event' ORDER BY seq")?;
    let rows = statement.query_map([RUN], |r| r.get::<_, String>(0))?.collect::<Result<Vec<_>, _>>()?;
    rows.iter().map(|raw| Ok(serde_json::from_str(raw)?)).collect()
}

fn of_kind(events: &[Value], kind: Kind) -> Vec<&Value> {
    events.iter().filter(|e| e["kind"] == kind.as_str()).collect()
}

fn fold_records<'a>(fold: &'a Value, kind: &str) -> BTreeMap<&'a str, &'a Value> {
    fold["records"]
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, record)| record["kind"] == kind)
        .map(|(id, record)| (id.as_str(), record))
        .collect()
}

fn subjects<'a>(events: &[&'a Value]) -> BTreeSet<&'a str> {
    events.iter().filter_map(|e| e["ids"]["subject"].as_str()).collect()
}

/// Every lifecycle `glyph.event` fact matches Glyph's own fold of the same rows, one for one.
fn assert_lifecycle_matches(facts: &[Value], fold: &Value) -> Result<()> {
    let requests = fold_records(fold, "request");
    assert!(!requests.is_empty());
    assert_eq!(subjects(&of_kind(facts, Kind::Request)), requests.keys().copied().collect());
    let attempts = fold_records(fold, "attempt");
    assert_eq!(subjects(&of_kind(facts, Kind::AttemptStarted)), attempts.keys().copied().collect());
    let finished: BTreeMap<&str, &Value> =
        of_kind(facts, Kind::AttemptFinished).iter().map(|e| (e["ids"]["subject"].as_str().unwrap_or(""), &e["values"]["termination"])).collect();
    let ended: BTreeMap<&str, &Value> =
        attempts.iter().filter(|(_, r)| r["execution"] == "ended").map(|(id, r)| (*id, &r["termination"])).collect();
    assert_eq!(finished, ended, "attempt.finished terminations differ from the fold");
    let judged: BTreeMap<&str, f64> = of_kind(facts, Kind::Judgment)
        .iter()
        .map(|e| Ok((e["ids"]["subject"].as_str().context("judgment subject")?, e["values"]["value"].as_f64().context("judgment value")?)))
        .collect::<Result<_>>()?;
    let folded: BTreeMap<&str, f64> = fold_records(fold, "judgment")
        .iter()
        .map(|(id, r)| Ok((*id, r["body"]["value"]["value"].as_f64().context("fold judgment value")?)))
        .collect::<Result<_>>()?;
    assert_eq!(judged, folded);
    // One for one: exactly one fact per lifecycle record, none for state/run rows.
    let lifecycle = facts.iter().filter(|e| ![Kind::Metric.as_str(), Kind::SourceEnded.as_str()].contains(&e["kind"].as_str().unwrap_or(""))).count();
    assert_eq!(lifecycle, requests.len() + 2 * attempts.len() + folded.len());
    Ok(())
}

#[test]
fn lifecycle_facts_match_the_glyph_fold() -> Result<()> {
    let dir = scratch("parity")?;
    let file = dir.join("archive.ndjson");
    append(&file, ARCHIVE)?;
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &file)?;
    pass(&mut db, 1_000)?;
    assert_lifecycle_matches(&events(&db)?, &serde_json::from_str(ARCHIVE_FOLD)?)?;
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn metric_windows_match_the_glyph_fold() -> Result<()> {
    let dir = scratch("metrics")?;
    let file = dir.join("sft.ndjson");
    append(&file, METRICS)?;
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &file)?;
    pass(&mut db, 0)?;
    assert!(of_kind(&events(&db)?, Kind::Metric).is_empty(), "a window closed before its interval");
    pass(&mut db, i64::try_from(WINDOW_MS)?)?;
    let facts = events(&db)?;
    let fold: Value = serde_json::from_str(METRICS_FOLD)?;
    let mut expected: BTreeMap<String, (u64, f64, f64)> = BTreeMap::new();
    for record in fold_records(&fold, "measurement").values() {
        let Some(value) = record["body"]["value"]["value"].as_f64() else { continue };
        let name = record["body"]["name"].as_str().context("fold measurement name")?.to_owned();
        let entry = expected.entry(name).or_insert((0, f64::INFINITY, f64::NEG_INFINITY));
        *entry = (entry.0 + 1, entry.1.min(value), entry.2.max(value));
    }
    let actual: BTreeMap<String, (u64, f64, f64)> = of_kind(&facts, Kind::Metric)
        .iter()
        .map(|e| {
            let v = &e["values"];
            Ok((
                e["ids"]["name"].as_str().context("metric name")?.to_owned(),
                (v["count"].as_u64().context("count")?, v["min"].as_f64().context("min")?, v["max"].as_f64().context("max")?),
            ))
        })
        .collect::<Result<_>>()?;
    assert!(!expected.is_empty());
    assert_eq!(actual, expected);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

fn new_best_monitor(db: &mut Connection) -> Result<()> {
    let spec = MonitorSpec {
        source: Source::Glyph { stream: STREAM.into() },
        condition: Condition::NewBest { field: "judgment".into(), better: Better::Higher },
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms: 0,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    };
    let tx = db.transaction()?;
    let monitor = Monitor { id: "rl-best".into(), owner_role: OWNER.into(), spec };
    crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    tx.commit()?;
    Ok(())
}

#[test]
fn glyph_signal_wake_and_new_best_monitor_fire() -> Result<()> {
    let dir = scratch("consumers")?;
    let file = dir.join("archive.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &file)?;
    let signal = crate::profile_agents::WakeSignal("glyph:rl/judgment".into()).parse("side")
        .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    assert_eq!(signal, SignalSource::Glyph { stream: STREAM.into(), kind: Some(Kind::Judgment) });
    let other = SignalSource::Glyph { stream: "other".into(), kind: None };
    {
        let tx = db.transaction()?;
        wakes::register(&tx, RUN, OWNER, "glyph-judged", &wakes::Condition::Signal { source: signal })?;
        wakes::register(&tx, RUN, OWNER, "glyph-other", &wakes::Condition::Signal { source: other })?;
        tx.commit()?;
    }
    new_best_monitor(&mut db)?;
    // Before any judgment: request and attempt rows fire neither consumer.
    let lines: Vec<&str> = ARCHIVE.lines().collect();
    let judgments: Vec<usize> =
        lines.iter().enumerate().filter(|(_, l)| l.contains(r#""kind":"judgment""#)).map(|(i, _)| i).collect();
    let chunk = |range: std::ops::Range<usize>| lines[range].join("\n") + "\n";
    append(&file, &chunk(0..judgments[0]))?;
    assert!(pass(&mut db, 1_000)?.fired.is_empty(), "fired before any judgment");
    // The first judgment (5.0) wakes the signal; the monitor records its first best.
    append(&file, &chunk(judgments[0]..judgments[0] + 1))?;
    let fired = pass(&mut db, 2_000)?;
    let keys: Vec<&str> = fired.fired.iter().map(|f| f.key.as_str()).collect();
    assert_eq!(keys, ["glyph-judged"]);
    // 0.0 then 6.0: the latest judgment beats 5.0, so new_best fires.
    append(&file, &chunk(judgments[0] + 1..judgments[2] + 1))?;
    let fired = pass(&mut db, 3_000)?;
    assert!(fired.fired.iter().any(|f| f.key == "monitor:rl-best"), "new_best did not fire: {:?}", fired.fired);
    assert!(fired.fired.iter().all(|f| f.key != "glyph-other"), "another stream's signal fired");
    // read_journal(kinds=["glyph.event"]) returns the bridge's facts.
    let rows: i64 = db.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?", [RUN, glyph_bridge::EVENT_KIND], |r| r.get(0))?;
    assert!(rows > 0);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn signal_grammar_refuses_unknown_glyph_kinds() {
    let parse = |raw: &str| crate::profile_agents::WakeSignal(raw.into()).parse("side");
    assert_eq!(parse("glyph:rl").ok(), Some(SignalSource::Glyph { stream: "rl".into(), kind: None }));
    assert!(parse("glyph:rl/step").is_err(), "an open glyph kind was accepted");
    assert!(parse("glyph:").is_err(), "an empty stream was accepted");
}

fn lifecycle_keys(db: &Connection) -> Result<Vec<(String, String)>> {
    Ok(events(db)?
        .iter()
        .filter(|e| e["kind"] != Kind::Metric.as_str())
        .map(|e| (e["kind"].as_str().unwrap_or("").to_owned(), e["ids"]["subject"].as_str().unwrap_or("").to_owned()))
        .collect())
}

#[test]
fn restart_neither_drops_nor_duplicates() -> Result<()> {
    let dir = scratch("restart")?;
    let reference_file = dir.join("reference.ndjson");
    append(&reference_file, ARCHIVE)?;
    let mut reference = configured(Connection::open_in_memory()?)?;
    register(&mut reference, &reference_file)?;
    pass(&mut reference, 1_000)?;
    let expected = lifecycle_keys(&reference)?;

    let file = dir.join("live.ndjson");
    let journal = dir.join("journal.sqlite");
    let split = ARCHIVE.len() / 2;
    {
        let mut db = configured(Connection::open(&journal)?)?;
        register(&mut db, &file)?;
        // A torn tail: half a line is on disk when the pass runs.
        assert_ne!(ARCHIVE.as_bytes()[split - 1], b'\n', "the split must tear a line");
        append(&file, &ARCHIVE[..split])?;
        pass(&mut db, 1_000)?;
        // Mid-stream: some lifecycle facts are journaled, not all of them.
        let before = lifecycle_keys(&db)?.len();
        assert!(before > 0 && before < expected.len(), "restart not mid-stream: {before}/{}", expected.len());
    }
    append(&file, &ARCHIVE[split..])?;
    let mut db = initialize(Connection::open(&journal)?)?;
    pass(&mut db, 2_000)?;
    pass(&mut db, 3_000)?;
    assert_eq!(lifecycle_keys(&db)?, expected);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

fn monitor(db: &mut Connection, id: &str, stream: &str, field: &str, better: Better) -> Result<()> {
    let spec = MonitorSpec {
        source: Source::Glyph { stream: stream.into() },
        condition: Condition::NewBest { field: field.into(), better },
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms: 0,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    };
    let tx = db.transaction()?;
    let monitor = Monitor { id: id.into(), owner_role: OWNER.into(), spec };
    crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    tx.commit()?;
    Ok(())
}

fn signal_wake(db: &mut Connection, key: &str, raw: &str) -> Result<()> {
    let source = crate::profile_agents::WakeSignal(raw.into()).parse(OWNER).map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    let tx = db.transaction()?;
    wakes::register(&tx, RUN, OWNER, key, &wakes::Condition::Signal { source })?;
    tx.commit()?;
    Ok(())
}

const RESTART_METRIC_STREAM: &str = "m";
const RESTART_METRIC_ROWS: usize = 20;

/// What a consumer saw of one Glyph run: wakes in firing order, woken inputs, lifecycle
/// facts and the metric samples the closed windows summarized.
#[derive(Debug, PartialEq)]
struct Consumed {
    fired: Vec<String>,
    woken: i64,
    lifecycle: Vec<(String, String)>,
    metric_samples: u64,
}

/// How `consume` feeds the second half of the stream.
#[derive(Clone, Copy, PartialEq)]
enum Feed {
    /// No restart; passes between the judgments.
    Uninterrupted,
    /// Restart mid-stream; passes between the judgments.
    Restarted,
    /// Restart mid-stream while the producer keeps writing: the first pass after the reboot
    /// reads the whole backlog (0.0, 6.0, then worse judgments) at once.
    Backlog,
}

/// The archive (stream `rl`, a judgment signal wake and a `new_best` monitor) plus a
/// metric stream (`m`, one open window), fed in two halves that tear a line; unless
/// `Uninterrupted`, the journal is closed and reopened between the halves, mid-stream.
fn consume(dir: &Path, feed: Feed) -> Result<(Consumed, Value)> {
    let journal = dir.join("journal.sqlite");
    let archive = dir.join("archive.ndjson");
    let metrics = dir.join("metrics.ndjson");
    let lines: Vec<&str> = ARCHIVE.lines().collect();
    let first_judgment = lines.iter().position(|l| l.contains(r#""kind":"judgment""#)).context("judgment row")?;
    // Tear the line after the first judgment: its first half is on disk before the restart.
    let head: usize = lines[..=first_judgment].iter().map(|l| l.len() + 1).sum();
    let split = head + lines[first_judgment + 1].len() / 2;
    let sample = METRICS.lines().find(|l| l.contains(r#""name":"loss""#)).context("loss row")?;
    let metric_text = std::iter::repeat_n(sample, RESTART_METRIC_ROWS).collect::<Vec<_>>().join("\n") + "\n";
    let metric_split = metric_text.len() / 2 + 1;
    let mut fired = Vec::new();
    let mut db = configured(Connection::open(&journal)?)?;
    register(&mut db, &archive)?;
    let tx = db.transaction()?;
    let registration = Registration { stream: RESTART_METRIC_STREAM.into(), endpoint: metrics.clone(), window_ms: Some(WINDOW_MS), stall_ms: None };
    glyph_bridge::register(&tx, RUN, &registration)?;
    tx.commit()?;
    signal_wake(&mut db, "glyph-judged", "glyph:rl/judgment")?;
    new_best_monitor(&mut db)?;
    append(&archive, &ARCHIVE[..split])?;
    append(&metrics, &metric_text[..metric_split])?;
    fired.extend(pass(&mut db, 1_000)?.fired.into_iter().map(|f| f.key));
    assert_eq!(fired, ["glyph-judged"], "the first judgment wakes the signal once, before the restart");
    if feed != Feed::Uninterrupted {
        drop(db);
        db = initialize(Connection::open(&journal)?)?;
    }
    // After the restart: through the 6.0 judgment (a new best), then the rest (none better).
    let judgments: Vec<usize> = lines.iter().enumerate().filter(|(_, l)| l.contains(r#""kind":"judgment""#)).map(|(i, _)| i).collect();
    assert!(judgments.len() > 3, "the archive needs judgments after the best");
    let best_end = match feed {
        Feed::Backlog => ARCHIVE.len(),
        Feed::Uninterrupted | Feed::Restarted => lines[..=judgments[2]].iter().map(|l| l.len() + 1).sum(),
    };
    append(&archive, &ARCHIVE[split..best_end])?;
    append(&metrics, &metric_text[metric_split..])?;
    fired.extend(pass(&mut db, 2_000)?.fired.into_iter().map(|f| f.key));
    append(&archive, &ARCHIVE[best_end..])?;
    for at in [3_000, 3_000 + i64::try_from(WINDOW_MS)?] {
        fired.extend(pass(&mut db, at)?.fired.into_iter().map(|f| f.key));
    }
    let metric_samples = of_kind(&events(&db)?, Kind::Metric)
        .iter()
        .filter(|e| e["source"] == RESTART_METRIC_STREAM)
        .map(|e| e["values"]["count"].as_u64().unwrap_or(0))
        .sum();
    let facts: Vec<Value> = events(&db)?.into_iter().filter(|e| e["source"] == STREAM).collect();
    let lifecycle = facts
        .iter()
        .filter(|e| e["kind"] != Kind::Metric.as_str())
        .map(|e| (e["kind"].as_str().unwrap_or("").to_owned(), e["ids"]["subject"].as_str().unwrap_or("").to_owned()))
        .collect();
    let consumed = Consumed { fired, woken: woken_inputs(&db)?, lifecycle, metric_samples };
    Ok((consumed, Value::Array(facts)))
}

#[test]
fn restart_mid_stream_replays_no_wake_and_leaves_no_gap() -> Result<()> {
    // Guards: the cursor upsert in `follow_source` (without it a pass re-reads from byte 0 and
    // duplicates facts and fires), the torn-tail check in `follow::lines` (without it the
    // half line before the restart is rejected and its fact is lost), and the backlog replay
    // in `monitors::tick` (without it the catch-up pass sees only the latest judgment, 5.0,
    // and the 6.0 best never fires).
    let reference_dir = scratch("restart-reference")?;
    let live_dir = scratch("restart-live")?;
    let backlog_dir = scratch("restart-backlog")?;
    let (reference, _) = consume(&reference_dir, Feed::Uninterrupted)?;
    let (restarted, facts) = consume(&live_dir, Feed::Restarted)?;
    let (backlogged, _) = consume(&backlog_dir, Feed::Backlog)?;
    assert_eq!(backlogged.fired.iter().filter(|k| *k == "monitor:rl-best").count(), 1, "the backlog's new_best: {:?}", backlogged.fired);
    assert_eq!(backlogged, reference, "the catch-up pass saw other than an uninterrupted daemon");
    // Absolute: every lifecycle row is journaled exactly once, matching Glyph's own fold.
    let Value::Array(facts) = facts else { anyhow::bail!("facts") };
    assert_lifecycle_matches(&facts, &serde_json::from_str(ARCHIVE_FOLD)?)?;
    assert_eq!(restarted.metric_samples, u64::try_from(RESTART_METRIC_ROWS)?, "the open window lost or repeated samples");
    assert_eq!(restarted.fired.iter().filter(|k| *k == "glyph-judged").count(), 1, "the signal wake replayed: {:?}", restarted.fired);
    assert_eq!(restarted.fired.iter().filter(|k| *k == "monitor:rl-best").count(), 1, "new_best fired other than once: {:?}", restarted.fired);
    let rejected: i64 = {
        let db = Connection::open(live_dir.join("journal.sqlite"))?;
        db.query_row("SELECT sum(rejected) FROM glyph_sources WHERE run=?", [RUN], |r| r.get(0))?
    };
    assert_eq!(rejected, 0, "the torn line was read before it was whole");
    // Relative: the restarted daemon saw exactly what an uninterrupted one did.
    assert_eq!(restarted, reference);
    drop(std::fs::remove_dir_all(&reference_dir));
    drop(std::fs::remove_dir_all(&live_dir));
    drop(std::fs::remove_dir_all(&backlog_dir));
    Ok(())
}

/// A backlog past `rust_monitor_backlog_rows_max` through the real ticker (lane:glyphdur2):
/// rising judgments in one catch-up pass. The oldest MAX rows replay (one `new_best` fire and
/// one woken input each), then the current observation fires; the skipped rows are one typed
/// `monitor.backlog.truncated` fact. Guard: the journaling loop in `wakes::ticker::journal_pass`.
#[test]
fn a_backlog_past_the_bound_replays_the_oldest_rows_and_journals_the_truncation() -> Result<()> {
    use engine_core::limits::MONITOR_BACKLOG_ROWS_MAX;
    const SKIPPED: usize = 3;
    let dir = scratch("backlog-bound")?;
    let file = dir.join("archive.ndjson");
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &file)?;
    new_best_monitor(&mut db)?;
    let template = ARCHIVE.lines().find(|l| l.contains(r#""kind":"judgment""#)).context("judgment row")?;
    assert!(template.contains(r#""value":5.0"#));
    let judged = |value: usize| template.replace(r#""value":5.0"#, &format!(r#""value":{value}.0"#)) + "\n";
    append(&file, &judged(1))?;
    pass(&mut db, 1_000)?;
    let woken_before = woken_inputs(&db)?;
    // MAX + SKIPPED backlog rows plus the current one, all rising, in one pass.
    let rows = MONITOR_BACKLOG_ROWS_MAX + SKIPPED + 1;
    append(&file, &(2..2 + rows).map(judged).collect::<String>())?;
    let fired = pass(&mut db, 2_000)?;
    let bests = fired.fired.iter().filter(|f| f.key == "monitor:rl-best").count();
    assert_eq!(bests, MONITOR_BACKLOG_ROWS_MAX + 1, "replayed other than the bound");
    assert_eq!(woken_inputs(&db)? - woken_before, i64::try_from(bests)?);
    let truncated: Vec<Value> = {
        let mut statement = db.prepare("SELECT payload FROM events WHERE run=? AND kind='monitor.backlog.truncated'")?;
        let rows = statement.query_map([RUN], |r| r.get::<_, String>(0))?.collect::<Result<Vec<_>, _>>()?;
        rows.iter().map(|raw| Ok(serde_json::from_str(raw)?)).collect::<Result<_>>()?
    };
    assert_eq!(truncated.len(), 1, "the truncation was not journaled once: {truncated:?}");
    assert_eq!(truncated[0]["monitor_id"], "rl-best");
    assert_eq!(truncated[0]["field"], "judgment");
    assert_eq!(truncated[0]["replayed"], MONITOR_BACKLOG_ROWS_MAX);
    assert_eq!(truncated[0]["skipped"], SKIPPED);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn high_rate_metrics_stay_bounded() -> Result<()> {
    let dir = scratch("bounded")?;
    let file = dir.join("hot.ndjson");
    let sample = METRICS.lines().find(|l| l.contains(r#""name":"loss""#)).context("loss row")?;
    let rows = 3 * engine_core::limits::GLYPH_PASS_ROWS_MAX;
    append(&file, &(std::iter::repeat_n(sample, rows).collect::<Vec<_>>().join("\n") + "\n"))?;
    let mut extra_names = String::new();
    // `loss` plus NAMES_MAX more names: exactly one name past the cap.
    for index in 0..engine_core::limits::GLYPH_METRIC_NAMES_MAX {
        extra_names.push_str(&sample.replace(r#""name":"loss""#, &format!(r#""name":"m{index}""#)));
        extra_names.push('\n');
    }
    append(&file, &extra_names)?;
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &file)?;
    let mut at = 0;
    let mut per_pass = Vec::new();
    for _ in 0..5 {
        let before = events(&db)?.len();
        pass(&mut db, at)?;
        per_pass.push(events(&db)?.len() - before);
        at += 1_000;
    }
    pass(&mut db, at + i64::try_from(WINDOW_MS)?)?;
    let metrics = of_kind(&events(&db)?, Kind::Metric).len();
    assert!(metrics <= engine_core::limits::GLYPH_METRIC_NAMES_MAX, "{metrics} metric facts for {rows} rows");
    let loss: u64 = of_kind(&events(&db)?, Kind::Metric).iter().filter(|e| e["ids"]["name"] == "loss").map(|e| e["values"]["count"].as_u64().unwrap_or(0)).sum();
    assert_eq!(loss, u64::try_from(rows)?, "the window lost or repeated samples across the per-pass row bound");
    let dropped: i64 = db.query_row("SELECT dropped FROM glyph_sources WHERE run=? AND stream=?", [RUN, STREAM], |r| r.get(0))?;
    assert_eq!(dropped, 1, "a metric name past the cap was not counted as dropped");
    assert!(per_pass.iter().all(|n| *n == 0), "metric facts mirrored raw rows: {per_pass:?}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

fn refused_code(result: Result<Value>) -> String {
    match result {
        Ok(reply) => format!("accepted: {reply}"),
        Err(error) => error.to_string(),
    }
}

fn woken_inputs(db: &Connection) -> Result<i64> {
    let prefix = format!("{}%", wakes::WOKEN_INPUT_PREFIX);
    Ok(db.query_row("SELECT count(*) FROM input_queue WHERE run=? AND id LIKE ?", [RUN, prefix.as_str()], |r| r.get(0))?)
}

#[test]
fn glyph_register_op_refuses_unknown_and_duplicate_sources_typed() -> Result<()> {
    let dir = scratch("op-guards")?;
    let file = dir.join("producer.ndjson");
    append(&file, "")?;
    let mut db = configured(Connection::open_in_memory()?)?;
    // Guard: removing the absolute-path check registers a cwd-relative endpoint. `.` always
    // exists, so only the absolute check can refuse it.
    let relative = request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":"."}));
    assert_eq!(refused_code(relative), "invalid_glyph_registration");
    // Guard: removing the exists check registers a path no producer wrote.
    let missing = dir.join("missing.ndjson");
    let unknown = request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":missing}));
    assert_eq!(refused_code(unknown), "invalid_glyph_registration");
    // Guard: removing the stream check accepts a stream the signal grammar cannot name.
    let slashed = request(&mut db, json!({"op":"glyph.register","stream":"a/b","path":file}));
    assert_eq!(refused_code(slashed), "invalid_glyph_registration");
    // Guard: removing the empty check registers a stream no signal can name.
    let empty = request(&mut db, json!({"op":"glyph.register","stream":"","path":file}));
    assert_eq!(refused_code(empty), "invalid_glyph_registration");
    // Guard: removing the length check registers a stream longer than any monitor name.
    let long = "s".repeat(engine_core::limits::MONITOR_NAME_CHARS_MAX + 1);
    let long = request(&mut db, json!({"op":"glyph.register","stream":long,"path":file}));
    assert_eq!(refused_code(long), "invalid_glyph_registration");
    request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":file}))?;
    // Guard: removing the duplicate check falls through to an untyped bridge error.
    let duplicate = request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":file}));
    assert_eq!(refused_code(duplicate), "glyph_source_already_registered");
    // lane:scriptlaunch: the same stream on another endpoint is a typed conflict, never "already".
    let moved = request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":dir}));
    assert_eq!(refused_code(moved), "glyph_source_path_conflict");
    // Guard: removing deny_unknown_fields silently drops a field the op does not honour.
    let extra = request(&mut db, json!({"op":"glyph.register","stream":"x","path":file,"window_ms":1}));
    assert!(extra.is_err(), "unknown fields must not decode");
    let registered: i64 =
        db.query_row("SELECT count(*) FROM glyph_sources WHERE run=?", [RUN], |r| r.get(0))?;
    assert_eq!(registered, 1);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn glyph_register_op_feeds_the_ticker_and_wakes_a_new_best_monitor() -> Result<()> {
    let dir = scratch("op-e2e")?;
    let file = dir.join("producer.ndjson");
    append(&file, "")?;
    let mut db = configured(Connection::open_in_memory()?)?;
    let receipt = request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":file}))?;
    assert_eq!(receipt["stream"], STREAM);
    new_best_monitor(&mut db)?;
    let lines: Vec<&str> = ARCHIVE.lines().collect();
    let judgments: Vec<usize> =
        lines.iter().enumerate().filter(|(_, l)| l.contains(r#""kind":"judgment""#)).map(|(i, _)| i).collect();
    let chunk = |range: std::ops::Range<usize>| lines[range].join("\n") + "\n";
    // The producer file grows over time; each pass picks up only what was appended.
    assert!(pass(&mut db, 1_000)?.fired.is_empty());
    assert!(events(&db)?.is_empty(), "facts before the producer wrote");
    append(&file, &chunk(0..judgments[0] + 1))?;
    pass(&mut db, 2_000)?;
    assert_eq!(of_kind(&events(&db)?, Kind::Judgment).len(), 1);
    let before = woken_inputs(&db)?;
    append(&file, &chunk(judgments[0] + 1..judgments[2] + 1))?;
    let fired = pass(&mut db, 3_000)?;
    assert!(fired.fired.iter().any(|f| f.key == "monitor:rl-best"), "new_best did not fire: {:?}", fired.fired);
    assert_eq!(woken_inputs(&db)? - before, 1, "the new_best fire queued no woken input");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

const MOUNT_OPERATION: &str = "4f1c0a9e2b7d36c58e1a0f9b2c4d6e8f0a1b3c5d7e9f1a2b4c6d8e0f2a4b6c8d";

fn mount_output(source: &str, glyph_path: &Path) -> Result<Box<serde_json::value::RawValue>> {
    Ok(serde_json::value::to_raw_value(&json!({
        "run_id": "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b", "source": source, "view": "glyph-job",
        "layout_revision": 3, "mounted_ms": 1_000, "request_sha256": "a".repeat(64),
        "view_spec_sha256": "b".repeat(64), "glyph_path": glyph_path,
    }))?)
}

fn mount(db: &mut Connection, source: &str, glyph_path: &Path) -> Result<()> {
    record(db, MOUNT_OPERATION, &mount_output(source, glyph_path)?)
}

fn record(db: &mut Connection, operation: &str, output: &serde_json::value::RawValue) -> Result<()> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let operation = engine_core::lifecycle::OperationId(operation.into());
    crate::research_actions::record_mount(&tx, RUN, "pack-call-mount", cause, &operation, output)?;
    tx.commit()?;
    Ok(())
}

#[test]
fn glyph_mount_registers_the_producer_path_the_ticker_follows() -> Result<()> {
    let state = scratch("mount")?;
    let mut db = configured(Connection::open(state.join("journal.db"))?)?;
    let glyph = crate::research_actions::mounted_glyph_path(&state, &engine_core::lifecycle::OperationId(MOUNT_OPERATION.into()))?;
    std::fs::create_dir_all(glyph.join("producers/rl"))?;
    // Guard: a mount output naming any path but the dispatched effect's Glyph root refuses.
    let elsewhere = state.join("elsewhere");
    std::fs::create_dir_all(&elsewhere)?;
    assert_eq!(refused_code(mount(&mut db, "craftax-1", &elsewhere).map(|()| Value::Null)), "glyph_mount_path_invalid");
    // The mount's own feed may register first; the mount then follows the same source.
    request(&mut db, json!({"op":"glyph.register","stream":"craftax-1","path":glyph}))?;
    mount(&mut db, "craftax-1", &glyph)?;
    // Guard: a stream already bound to another endpoint is not silently re-pointed.
    request(&mut db, json!({"op":"glyph.register","stream":"craftax-2","path":elsewhere}))?;
    assert_eq!(refused_code(mount(&mut db, "craftax-2", &glyph).map(|()| Value::Null)), "glyph_source_path_conflict");
    mount(&mut db, "craftax-3", &glyph)?;
    let mounted: String = db.query_row(
        "SELECT payload FROM events WHERE run=? AND kind='view.mounted' AND payload LIKE '%craftax-3%'", [RUN], |r| r.get(0))?;
    let mounted: Value = serde_json::from_str(&mounted)?;
    assert_eq!(mounted["glyph_path"], glyph.to_str().context("utf8")?);
    let endpoint: String = db.query_row(
        "SELECT endpoint FROM glyph_sources WHERE run=? AND stream='craftax-3'", [RUN], |r| r.get(0))?;
    assert_eq!(Path::new(&endpoint), glyph);
    assert!(events(&db)?.is_empty(), "facts before the producer wrote");
    append(&glyph.join("producers/rl/producer.ndjson"), ARCHIVE)?;
    pass(&mut db, 2_000)?;
    let followed = events(&db)?;
    assert!(!of_kind(&followed, Kind::Judgment).is_empty(), "mounted producer journaled no judgment");
    assert!(followed.iter().any(|e| e.to_string().contains("craftax-3")), "craftax-3 not followed: {followed:?}");
    drop(std::fs::remove_dir_all(&state));
    Ok(())
}

/// A mount result an older daemon retained: every field but `glyph_path`.
fn unreported_output(source: &str) -> Result<Box<serde_json::value::RawValue>> {
    let mut output: Value = serde_json::from_str(mount_output(source, Path::new("/"))?.get())?;
    output.as_object_mut().context("mount output object")?.remove("glyph_path");
    Ok(serde_json::value::to_raw_value(&output)?)
}

fn mounted_payload(db: &Connection, source: &str) -> Result<Value> {
    let raw: String = db.query_row(
        "SELECT payload FROM events WHERE run=? AND kind='view.mounted' AND json_extract(payload,'$.source')=?",
        [RUN, source],
        |r| r.get(0),
    )?;
    Ok(serde_json::from_str(&raw)?)
}

fn followed_endpoint(db: &Connection, source: &str) -> Result<Option<String>> {
    use rusqlite::OptionalExtension;
    Ok(db
        .query_row("SELECT endpoint FROM glyph_sources WHERE run=? AND stream=?", [RUN, source], |r| r.get(0))
        .optional()?)
}

#[test]
fn a_mount_result_without_glyph_path_still_loads_with_named_absence() -> Result<()> {
    // Guard: making `Mounted.glyph_path` required again refuses every result an older
    // daemon retained (decode error), so the delivery that replays it fails.
    let state = scratch("mount-legacy")?;
    let mut db = configured(Connection::open(state.join("journal.db"))?)?;
    // The dispatched effect wrote a Glyph root: the derived path is followed.
    let glyph = crate::research_actions::mounted_glyph_path(&state, &engine_core::lifecycle::OperationId(MOUNT_OPERATION.into()))?;
    std::fs::create_dir_all(&glyph)?;
    record(&mut db, MOUNT_OPERATION, &unreported_output("legacy-followed")?)?;
    assert_eq!(mounted_payload(&db, "legacy-followed")?["glyph_path"], glyph.to_str().context("utf8")?);
    assert_eq!(followed_endpoint(&db, "legacy-followed")?.map(PathBuf::from), Some(glyph));
    // No Glyph root for this operation: journaled with a null path, nothing followed.
    let absent = "5".repeat(64);
    record(&mut db, &absent, &unreported_output("legacy-absent")?)?;
    assert_eq!(mounted_payload(&db, "legacy-absent")?["glyph_path"], Value::Null);
    assert_eq!(followed_endpoint(&db, "legacy-absent")?, None);
    pass(&mut db, 1_000)?;
    drop(db);
    drop(std::fs::remove_dir_all(&state));
    Ok(())
}

/// The journal's kinds since `after`, with their row counts.
fn growth(db: &Connection, after: i64) -> Result<BTreeMap<String, usize>> {
    let mut statement = db.prepare("SELECT kind, count(*) FROM events WHERE run=? AND seq>? GROUP BY kind")?;
    let rows = statement.query_map(rusqlite::params![RUN, after], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
    rows.map(|row| { let (kind, count) = row?; Ok((kind, usize::try_from(count)?)) }).collect()
}

#[test]
fn a_high_rate_stream_grows_the_journal_by_windowed_summaries_only() -> Result<()> {
    // Guard: closing every window on every pass (dropping the interval predicate in
    // `close_windows`) journals one summary per pass and breaks the bound.
    // 20k samples over two minutes of passes: 10k metric rows a minute.
    const SAMPLES: usize = 20_000;
    const PASSES: usize = 200;
    const PASS_MS: i64 = 600;
    const ROWS_PER_MINUTE: i64 = 10_000;
    const LOSS_START: f64 = 3.0;
    const LOSS_STEP: f64 = 0.01;
    const SAMPLE_VALUE: &str = r#""value":2.4639639854431152"#;
    let dir = scratch("growth")?;
    let file = dir.join("hot.ndjson");
    append(&file, "")?;
    let sample = METRICS.lines().find(|l| l.contains(r#""name":"loss""#)).context("loss row")?;
    assert!(sample.contains(SAMPLE_VALUE), "fixture loss value moved");
    let mut db = configured(Connection::open_in_memory()?)?;
    // The profile/limits default window: registration names none.
    request(&mut db, json!({"op":"glyph.register","stream":STREAM,"path":file}))?;
    // Consumers: a signal on the stream's metric facts and a falling-loss new_best monitor.
    signal_wake(&mut db, "glyph-metric", "glyph:rl/metric")?;
    monitor(&mut db, "loss-best", STREAM, "loss", Better::Lower)?;
    let window_ms = i64::try_from(engine_core::limits::GLYPH_METRIC_WINDOW_SECONDS * 1_000)?;
    assert!(PASS_MS < window_ms, "pass cadence must sit inside one window");
    let rate = i64::try_from(SAMPLES)? * 60_000 / (i64::try_from(PASSES)? * PASS_MS);
    assert!(rate >= ROWS_PER_MINUTE, "{rate} rows/min");
    let start: i64 = db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let mut at = 0;
    let mut last_value = f64::NAN;
    let mut fires: Vec<(usize, String)> = Vec::new();
    let mut summary_passes = Vec::new();
    for index in 0..=PASSES {
        if index < PASSES {
            // Loss falls every pass, so every closed window is a new best.
            last_value = LOSS_START - LOSS_STEP * index as f64;
            let row = sample.replace(SAMPLE_VALUE, &format!(r#""value":{last_value}"#));
            append(&file, &(std::iter::repeat_n(row.as_str(), SAMPLES / PASSES).collect::<Vec<_>>().join("\n") + "\n"))?;
        } else {
            // One more pass after the last window is due, so every sample is summarized.
            at += window_ms;
        }
        let before = of_kind(&events(&db)?, Kind::Metric).len();
        fires.extend(pass(&mut db, at)?.fired.into_iter().map(|f| (index, f.key)));
        if of_kind(&events(&db)?, Kind::Metric).len() > before {
            summary_passes.push(index);
        }
        at += PASS_MS;
    }
    at -= PASS_MS;
    let grown = growth(&db, start)?;
    let windows = usize::try_from(at / window_ms)? + 1;
    let bridged = grown.get(glyph_bridge::EVENT_KIND).copied().unwrap_or(0);
    assert!(bridged <= windows, "{SAMPLES} samples journaled {bridged} glyph facts; at most {windows} windows elapsed: {grown:?}");
    // Nothing else the stream causes scales with it: every other kind stays under the pass count.
    assert!(grown.iter().all(|(kind, n)| kind == glyph_bridge::EVENT_KIND || *n < PASSES), "{grown:?}");
    let facts = events(&db)?;
    let summaries = of_kind(&facts, Kind::Metric);
    assert_eq!(summaries.len(), bridged, "glyph facts other than metric summaries were journaled");
    let counted: u64 = summaries.iter().map(|e| e["values"]["count"].as_u64().unwrap_or(0)).sum();
    assert_eq!(counted, u64::try_from(SAMPLES)?, "summaries lost or repeated samples");
    // Wakes stay correct under the load: they follow the summaries, never the raw rows.
    let signal: Vec<usize> = fires.iter().filter(|(_, k)| k == "glyph-metric").map(|(i, _)| *i).collect();
    assert_eq!(signal, summary_passes[..1], "the metric signal fired other than once, on the first summary");
    let best: Vec<usize> = fires.iter().filter(|(_, k)| k == "monitor:loss-best").map(|(i, _)| *i).collect();
    assert!(best.iter().all(|i| summary_passes.contains(i)), "new_best fired on a pass that closed no window: {best:?} vs {summary_passes:?}");
    // The first summary sets the best; every later one is lower, so each fires once.
    assert!(!best.is_empty() && best.len() + 1 >= summary_passes.len() && best.len() <= windows, "{best:?} vs {summary_passes:?}");
    assert!(fires.iter().all(|(_, k)| k == "glyph-metric" || k == "monitor:loss-best"), "{fires:?}");
    let published: f64 = db.query_row(
        "SELECT pub_last FROM glyph_windows WHERE run=? AND stream=? AND name='loss'", [RUN, STREAM], |r| r.get(0))?;
    assert!((published - last_value).abs() < f64::EPSILON, "the monitor field {published} is not the last sample {last_value}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn hillclimb_glyph_dir_facts_match_the_glyph_fold() -> Result<()> {
    // A Hillclimb Glyph directory: the GEPA observer's run/progress rows (skipped) and the
    // rollout lifecycle, sealed by the run's finalize.
    let dir = scratch("hillclimb")?;
    let producer = dir.join(HILLCLIMB_PRODUCER);
    std::fs::create_dir_all(producer.parent().context("producer dir")?)?;
    append(&producer, HILLCLIMB)?;
    let mut db = configured(Connection::open_in_memory()?)?;
    register(&mut db, &dir)?;
    pass(&mut db, 1_000)?;
    let facts = events(&db)?;
    let fold: Value = serde_json::from_str(HILLCLIMB_FOLD)?;
    assert!(!fold_records(&fold, "judgment").is_empty(), "a vacuous parity fixture");
    assert_lifecycle_matches(&facts, &fold)?;
    // Measurements fold into one summary per name, closed when the run ended.
    let measured: Vec<f64> = fold_records(&fold, "measurement")
        .values()
        .map(|r| r["body"]["value"]["value"].as_f64().context("fold measurement value"))
        .collect::<Result<_>>()?;
    let metric = of_kind(&facts, Kind::Metric);
    assert_eq!(metric.len(), 1);
    let values = &metric[0]["values"];
    assert_eq!(values["count"].as_u64(), Some(u64::try_from(measured.len())?));
    assert_eq!(values["min"].as_f64(), measured.iter().copied().reduce(f64::min));
    assert_eq!(values["max"].as_f64(), measured.iter().copied().reduce(f64::max));
    let sealed = fold["records"][fold["run_id"].as_str().context("run id")?]["finality"] == "sealed";
    assert_eq!(of_kind(&facts, Kind::SourceEnded).len(), usize::from(sealed));
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

// SYN-6629: the DSPy pack is beta-only; its compile fixtures stay with it.
#[cfg(not(feature = "public-edition"))]
#[path = "dspy_glyph.rs"]
mod dspy_glyph;

// SYN-6630: the gepa-ai pack is beta-only; its run fixtures stay with it.
#[cfg(not(feature = "public-edition"))]
#[path = "gepa_ai_glyph.rs"]
mod gepa_ai_glyph;


/// Use an independently recorded actor from the adopted Glyph corpus.
fn machinery_actor_prefix() -> Result<(String, String, String)> {
    let lines = ARCHIVE.lines().skip(11).take(5).collect::<Vec<_>>();
    let [state, request, attempt, finish, judgment] = lines.as_slice() else {
        anyhow::bail!("missing alternate actor fixture");
    };
    let kinds = [*state, *request, *attempt, *finish, *judgment]
        .map(|line| serde_json::from_str::<Value>(line).map(|value| value["kind"].clone()));
    for (kind, expected) in kinds.into_iter().zip(["state", "request", "attempt", "finish", "judgment"]) {
        assert_eq!(kind?, expected);
    }
    Ok((format!("{state}\n{request}\n{attempt}\n"), format!("{finish}\n"), format!("{judgment}\n")))
}

#[test]
fn manager_machinery_running_stream_fault_and_control_use_native_ticker() -> Result<()> {
    let (prefix, _, _) = machinery_actor_prefix()?;
    for healthy in [false, true] {
        let dir = scratch(if healthy { "moving-control" } else { "moving-fault" })?;
        let file = dir.join("alternate-actor.ndjson");
        let mut db = configured(Connection::open_in_memory()?)?;
        append(&file, &prefix)?;
        let tx = db.transaction()?;
        glyph_bridge::register(&tx, RUN, &Registration {
            stream: STREAM.into(),
            endpoint: file.clone(),
            window_ms: Some(100),
            stall_ms: Some(1_000),
        })?;
        tx.commit()?;
        pass(&mut db, 1_000)?;
        assert_eq!(of_kind(&events(&db)?, Kind::AttemptStarted).len(), 1);
        if healthy {
            let attempt: Value = serde_json::from_str(prefix.lines().last().context("attempt row")?)?;
            let mut measurement = attempt.clone();
            measurement["kind"] = json!("measurement");
            measurement["seq"] = json!(3);
            measurement["body"] = json!({"name":"test_score","value":{"kind":"measured","value":0.8}});
            append(&file, &format!("{measurement}\n"))?;
            pass(&mut db, 1_900)?;
        }
        pass(&mut db, 2_001)?;
        let facts = events(&db)?;
        assert!(of_kind(&facts, Kind::AttemptFinished).is_empty());
        assert_eq!(of_kind(&facts, Kind::SourceStalled).len(), usize::from(!healthy));
        assert_eq!(of_kind(&facts, Kind::Metric).len(), usize::from(healthy));
        std::fs::remove_dir_all(&dir)?;
    }
    Ok(())
}

#[test]
fn manager_machinery_finished_grade_fault_and_control_use_native_fold() -> Result<()> {
    let (prefix, finish, judgment) = machinery_actor_prefix()?;
    for healthy in [false, true] {
        let dir = scratch(if healthy { "grade-control" } else { "grade-fault" })?;
        let file = dir.join("alternate-actor.ndjson");
        let mut db = configured(Connection::open_in_memory()?)?;
        append(&file, &prefix)?;
        append(&file, &finish)?;
        register(&mut db, &file)?;
        pass(&mut db, 1_000)?;
        let facts = events(&db)?;
        assert!(of_kind(&facts, Kind::Judgment).is_empty());
        let finished = of_kind(&facts, Kind::AttemptFinished);
        let [attempt] = finished.as_slice() else { anyhow::bail!("expected one finished attempt"); };
        assert_eq!(attempt["values"]["termination"], "completed");
        if healthy {
            append(&file, &judgment)?;
        }
        pass(&mut db, 62_000)?;
        let facts = events(&db)?;
        let grades = of_kind(&facts, Kind::Judgment);
        assert_eq!(grades.len(), usize::from(healthy));
        if let [grade] = grades.as_slice() {
            assert_eq!(grade["ids"]["attempt"], attempt["ids"]["subject"]);
            assert!(grade["values"]["value"].is_number());
        }
        std::fs::remove_dir_all(&dir)?;
    }
    Ok(())
}
