use super::*;
use crate::glyph_bridge::{self, Registration};
use crate::journal::append_test_fact;
use crate::surface::agent_ui::{OwnerAction, Policy, Terminals, owner};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry};
use crate::turn_steps::StepKey;
use serde_json::{Value, json};
use std::{io::Write, path::PathBuf};

const RUN: &str = "inline-views";
const TURN: &str = "t1";
const STREAM: &str = "train-0123456789ab";
const RUN_ID: &str = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";
const WINDOW_MS: i64 = 5_000;

struct Desk {
    db: Connection,
    dir: PathBuf,
    registry: ToolRegistry,
    terminals: Terminals,
    cause: i64,
    calls: usize,
}

impl Desk {
    fn open(name: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!("inline-view-{name}-{}", std::process::id()));
        drop(std::fs::remove_dir_all(&dir));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let file = dir.join("source.ndjson");
        std::fs::write(&file, "")?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        glyph_bridge::register(&tx, RUN, &Registration {
            stream: STREAM.into(), endpoint: file, window_ms: Some(WINDOW_MS.unsigned_abs()), stall_ms: Some(60_000),
        })?;
        tx.commit()?;
        let terminals = Terminals::default();
        Ok(Self { db, dir, registry: ToolRegistry::with_terminals(terminals.clone()), terminals, cause, calls: 0 })
    }

    fn write(&self, rows: &[String]) -> Result<()> {
        let mut file = std::fs::OpenOptions::new().append(true).open(self.dir.join("source.ndjson"))?;
        Ok(rows.iter().try_for_each(|row| writeln!(file, "{row}"))?)
    }

    fn pass(&mut self, at: i64) -> Result<()> {
        let tx = self.db.transaction()?;
        glyph_bridge::pass(&tx, at)?;
        Ok(tx.commit()?)
    }

    fn views(&self, at: i64) -> Result<Vec<Value>> {
        let Value::Array(views) = serde_json::to_value(read_at(&self.db, RUN, at)?)?["views"].take() else {
            anyhow::bail!("views_not_a_list")
        };
        Ok(views)
    }

    fn revision(&self) -> Result<i64> {
        Ok(read_at(&self.db, RUN, 0)?.revision)
    }

    /// What Core reads after one `ui` request, whose action may name no revision.
    fn ask(&mut self, policy: Policy, actor: &str, mut request: Value) -> Result<ToolDispatch> {
        let _owner = self.terminals.attach(RUN, policy)?;
        if request["action"] != "observe" { request["expected_revision"] = json!(self.revision()?); }
        self.calls += 1;
        let call_id = format!("c{}", self.calls);
        let tx = self.db.transaction()?;
        self.registry.step_definitions(&tx, &StepKey { run: RUN, turn: TURN, step: 0 }, actor)?;
        let arguments = json!({"request": request}).to_string();
        let step = StepContext { run: RUN, identity: TURN, step: 0, turn: TURN, actor, cause: self.cause };
        let answer = self.registry.dispatch(&tx, &step, &ToolCall { call_id: &call_id, name: "ui", arguments: &arguments })?;
        tx.commit()?;
        Ok(answer)
    }

    fn show(&mut self, id: &str, kind: &str, fields: Value) -> Result<ToolDispatch> {
        self.show_of(STREAM, id, kind, fields)
    }

    fn show_of(&mut self, stream: &str, id: &str, kind: &str, fields: Value) -> Result<ToolDispatch> {
        self.ask(Policy::MacPanels, "core", json!({"action": "inline_view", "id": id,
            "view": {"source": stream, "kind": kind, "title": "Loss", "fields": fields, "anchor": null}}))
    }

    /// The step that launched the source, as an approved script leaves it.
    fn launch(&self) -> Result<()> {
        self.db.pragma_update(None, "foreign_keys", false)?;
        self.db.execute(
            "INSERT INTO effect_delivery(run,id,operation,origin_seq) VALUES(?,'e1','0123456789abcdef',1)", [RUN])?;
        self.db.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
             VALUES(?,'t0',0,0,'launch','script_launch','{}',?,'e1')",
            params![RUN, crate::turn_steps::CALL_SETTLED])?;
        Ok(())
    }

    fn close(self) -> Result<()> {
        drop(self.db);
        Ok(std::fs::remove_dir_all(self.dir)?)
    }
}

fn row(seq: usize, kind: &str, body: Value) -> String {
    json!({"schema": "synth.trace-stream-event.v2", "run_id": RUN_ID, "producer_id": "p", "epoch": "e", "seq": seq,
           "kind": kind, "subject": RUN_ID, "body": body}).to_string()
}

fn measured(seq: usize, name: &str, value: Option<f64>) -> String {
    let value = value.map_or_else(|| json!({"kind": "unavailable", "reason": "not_logged"}),
        |value| json!({"kind": "measured", "value": value, "unit": "nats"}));
    row(seq, "measurement", json!({"name": name, "value": value}))
}

fn saved(answer: &ToolDispatch) -> bool {
    matches!(answer, ToolDispatch::Completed { .. })
}

#[test]
fn a_view_moves_with_its_source_and_stays_as_it_ended() -> Result<()> {
    let mut desk = Desk::open("replay")?;
    assert!(saved(&desk.show("loss", "line", json!(["loss"]))?));
    let state = |desk: &Desk, at| -> Result<Value> { Ok(desk.views(at)?[0]["state"].clone()) };
    assert_eq!(state(&desk, 500)?, "waiting", "nothing was measured yet");
    let mut at = 1_000;
    for (seq, value) in [Some(3.0), Some(2.5), None, Some(2.0)].into_iter().enumerate() {
        desk.write(&[measured(seq, "loss", value)])?;
        desk.pass(at)?;
        desk.pass(at + WINDOW_MS)?;
        assert_eq!(state(&desk, at + WINDOW_MS)?, "running");
        at += 2 * WINDOW_MS;
    }
    let line = desk.views(at)?[0]["series"][0].clone();
    assert_eq!((&line["unit"], &line["last"], &line["max"]), (&json!("nats"), &json!(2.0), &json!(3.0)));
    assert_eq!(line["readings"], 3, "a reading without a value is not counted");
    let lasts: Vec<_> = line["points"].as_array().into_iter().flatten().map(|point| point["last"].clone()).collect();
    assert_eq!(lasts, [json!(3.0), json!(2.5), Value::Null, json!(2.0)], "a reading without a value is a gap and not zero");
    // Nothing arrives for longer than the source may be quiet.
    assert_eq!(state(&desk, at + 60_000)?, "stale");
    desk.write(&[row(9, "finalize", json!({}))])?;
    desk.pass(at)?;
    let ended = desk.views(at)?;
    assert_eq!(ended[0]["state"], "done");
    // Another start, much later, without the producer's file.
    std::fs::remove_file(desk.dir.join("source.ndjson"))?;
    drop(std::mem::replace(&mut desk.db, Connection::open_in_memory()?));
    desk.db = crate::journal::open(&desk.dir)?;
    desk.pass(at + 900_000_000)?;
    assert_eq!(desk.views(at + 900_000_000)?, ended, "the view changed after a restart");
    desk.close()
}

#[test]
fn a_recorded_training_run_reads_the_same_live_and_from_its_end() -> Result<()> {
    let recorded = include_str!("../glyph_bridge/fixtures/sft-275m-live.ndjson");
    let rows: Vec<String> = recorded.lines().map(str::to_owned).collect();
    let mut desk = Desk::open("recorded")?;
    desk.write(&rows[..rows.len() / 2])?;
    desk.pass(1_000)?;
    desk.pass(1_000 + WINDOW_MS)?;
    assert!(saved(&desk.show("all", "table", json!([]))?));
    let half = desk.views(7_000)?;
    assert!(half[0]["series"].as_array().is_some_and(|names| !names.is_empty()), "{half:?}");
    // The second half, with its first row a second time and a row nobody can read.
    desk.write(&rows[rows.len() / 2..])?;
    desk.write(&[rows[rows.len() / 2].clone(), "{\"schema\":".to_owned()])?;
    desk.pass(20_000)?;
    desk.pass(20_000 + WINDOW_MS)?;
    let whole = desk.views(30_000)?;
    assert_eq!(whole, desk.views(30_000)?);
    let last = |name: &str| rows.iter().rev().filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .find(|row| row["body"]["name"] == name).map(|row| row["body"]["value"]["value"].as_f64());
    for series in whole[0]["series"].as_array().into_iter().flatten() {
        let name = series["name"].as_str().unwrap_or_default();
        assert_eq!(series["points"], json!([]), "a table needs no points");
        if name != rows.get(rows.len() / 2).and_then(|line| serde_json::from_str::<Value>(line).ok())
            .map_or(Value::Null, |row| row["body"]["name"].clone()) {
            assert_eq!(Some(series["last"].as_f64()), last(name), "{name}");
        }
    }
    desk.close()
}

#[test]
fn many_points_keep_their_lowest_highest_and_last_value() {
    let points: Vec<Point> = (0..10_000_i32).map(|n| {
        let value = match n { 4_321 => 90.0, 7_000 => -90.0, _ => f64::from(n % 7) };
        Point { at_ms: i64::from(n), last: Some(value), min: Some(value), max: Some(value), readings: 3 }
    }).collect();
    let windows: Vec<Window> = points.iter().map(|point| Window { whole: *point, kept: Vec::new() }).collect();
    let line = series("loss", &windows, None, InlineKind::Line);
    assert!(line.points.len() <= INLINE_POINTS_MAX, "{}", line.points.len());
    assert_eq!((line.readings, line.last, line.min, line.max), (30_000, Some(f64::from(9_999 % 7)), Some(-90.0), Some(90.0)));
    let edge = |pick: fn(f64, f64) -> f64, of: fn(&Point) -> Option<f64>| line.points.iter().filter_map(of).reduce(pick);
    assert_eq!((edge(f64::max, |point| point.max), edge(f64::min, |point| point.min)), (Some(90.0), Some(-90.0)));
    assert_eq!((line.points.first(), line.points.last()), (points.first(), points.last()));
    assert!(line.points.windows(2).all(|pair| pair[0].at_ms < pair[1].at_ms));
}

/// The values of the first line, each with its time.
fn drawn_points(view: &Value) -> Vec<(i64, Option<f64>)> {
    view["series"][0]["points"].as_array().into_iter().flatten()
        .map(|point| (point["at_ms"].as_i64().unwrap_or_default(), point["last"].as_f64())).collect()
}

#[test]
fn a_short_run_shows_every_reading_also_the_ones_of_this_second() -> Result<()> {
    let mut desk = Desk::open("shape")?;
    assert!(saved(&desk.show("loss", "line", json!(["loss"]))?));
    // Two readings a second, one of them without a value. The bridge looks once a second.
    let value = |n: usize| (n != 20).then(|| 3.0 / (n + 1) as f64);
    let mut before = 0;
    for second in 0..24_usize {
        desk.write(&[measured(2 * second, "loss", value(2 * second)), measured(2 * second + 1, "loss", value(2 * second + 1))])?;
        let at = 1_000 * (second as i64 + 1);
        desk.pass(at)?;
        let now = drawn_points(&desk.views(at)?[0]).len();
        assert!(now > before, "second {second}: the picture stands still");
        before = now;
    }
    desk.write(&[row(48, "finalize", json!({}))])?;
    desk.pass(25_000)?;
    let ended = desk.views(25_000)?;
    let points = drawn_points(&ended[0]);
    assert_eq!(points.len(), 48);
    for (n, (_, drawn)) in points.iter().enumerate() {
        match (drawn, value(n)) {
            (Some(drawn), Some(written)) => assert!((drawn - written).abs() < 1e-12, "reading {n}: {drawn} for {written}"),
            (drawn, written) => assert_eq!(*drawn, written, "reading {n}"),
        }
    }
    assert!(points.windows(2).all(|pair| pair[1].0 - pair[0].0 == 500), "{points:?}");
    std::fs::remove_file(desk.dir.join("source.ndjson"))?;
    desk.db = crate::journal::open(&desk.dir)?;
    assert_eq!(desk.views(25_000)?, ended);
    desk.close()
}

#[test]
fn an_hour_of_a_fast_metric_keeps_few_readings_in_the_journal() -> Result<()> {
    let mut desk = Desk::open("hour")?;
    assert!(saved(&desk.show("loss", "line", json!(["loss"]))?));
    let mut size = Vec::new();
    for second in 0..7_200_usize {
        desk.write(&[measured(2 * second, "loss", Some(1.0 / (second + 1) as f64)), measured(2 * second + 1, "loss", Some(1.5 / (second + 1) as f64))])?;
        desk.pass(1_000 * (second as i64 + 1))?;
        if (second + 1) % 3_600 == 0 {
            size.push(desk.db.query_row(
                "SELECT count(*),sum(length(payload)),COALESCE(sum(length(json_extract(payload,'$.readings'))),0),
                        COALESCE(sum(json_array_length(payload,'$.readings')),0) FROM events WHERE kind='glyph.event'",
                [], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?, row.get::<_, i64>(2)?, row.get::<_, i64>(3)?)))?);
        }
    }
    println!("events, bytes, bytes of readings, readings after 1 h and 2 h: {size:?}");
    let [first, second] = size[..] else { anyhow::bail!("two hours") };
    assert!(first.3 <= 450 && first.2 <= 20_000, "{first:?}");
    assert_eq!((first.2, first.3), (second.2, second.3), "the second hour kept more readings");
    let view = desk.views(7_200_000)?.remove(0);
    assert!(drawn_points(&view).len() <= INLINE_POINTS_MAX);
    // What tells a client to read the view of a long run less often: one summary for each window, not one for each point.
    // The last one may still be open.
    assert!(view["summaries"].as_i64().is_some_and(|count| (second.0..=second.0 + 1).contains(&count)), "{}", view["summaries"]);
    desk.close()
}

#[test]
fn a_long_script_gets_one_view_at_its_own_step() -> Result<()> {
    let mut desk = Desk::open("automatic")?;
    desk.launch()?;
    desk.write(&[measured(0, "loss", Some(3.0)), measured(1, "epoch", Some(1.0))])?;
    desk.pass(1_000)?;
    desk.pass(1_000 + WINDOW_MS)?;
    assert!(desk.views(7_000)?.is_empty(), "one reading is no chart");
    desk.write(&[measured(2, "loss", Some(2.0)), measured(3, "epoch", Some(2.0))])?;
    desk.pass(10_000)?;
    desk.pass(10_000 + WINDOW_MS)?;
    let made = desk.views(16_000)?;
    assert_eq!(made.len(), 1);
    assert_eq!((&made[0]["id"], &made[0]["kind"], &made[0]["fields"], &made[0]["revision"], &made[0]["anchor"]),
        (&json!(format!("auto:{STREAM}")), &json!("line"), &json!(["loss"]), &Value::Null, &json!({"turn": "t0", "tool": "launch"})));
    // The person closes it, and that holds.
    let expected_revision = desk.revision()?;
    owner(&mut desk.db, RUN, OwnerAction::ShowInline { expected_revision, id: format!("auto:{STREAM}"), shown: false })?;
    assert_eq!(desk.views(16_000)?[0]["shown"], false);
    // A script that says how far it is shows that before anything else.
    desk.write(&[measured(4, "completed", Some(3.0)), measured(5, "total", Some(8.0))])?;
    desk.pass(20_000)?;
    desk.pass(20_000 + WINDOW_MS)?;
    let counted = desk.views(26_000)?;
    assert_eq!((&counted[0]["kind"], &counted[0]["series"][0]["last"], &counted[0]["series"][1]["last"]), (&json!("progress"), &json!(3.0), &json!(8.0)));
    // The agent shows the source itself, so the step has no second view of it.
    assert!(saved(&desk.show("mine", "metric", json!(["loss"]))?));
    let ids: Vec<_> = desk.views(26_000)?.into_iter().map(|view| view["id"].clone()).collect();
    assert_eq!(ids, ["mine"]);
    desk.close()
}

#[test]
fn a_job_says_how_far_it_is_and_a_lost_one_is_stale() -> Result<()> {
    let mut desk = Desk::open("job")?;
    assert!(saved(&desk.show("box", "progress", json!(["completed", "total"]))?));
    desk.write(&[row(0, "synth-code:job_status", json!({"progress": null})),
        row(1, "synth-code:job_status", json!({"progress": {"completed": 2, "total": 4}}))])?;
    desk.pass(1_000)?;
    desk.pass(1_000 + WINDOW_MS)?;
    let view = desk.views(7_000)?.remove(0);
    assert_eq!((&view["state"], &view["series"][0]["last"], &view["series"][1]["last"]), (&json!("running"), &json!(2.0), &json!(4.0)));
    desk.db.execute("UPDATE glyph_sources SET lifecycle=? WHERE run=?", params![glyph_bridge::IN_DOUBT, RUN])?;
    assert_eq!(desk.views(7_000)?[0]["state"], "stale");
    desk.db.execute("UPDATE glyph_sources SET lifecycle='failed' WHERE run=?", [RUN])?;
    assert_eq!(desk.views(7_000)?[0]["state"], "failed");
    desk.close()
}

#[test]
fn a_settled_job_ends_its_view_though_its_stream_never_says_so() -> Result<()> {
    let mut desk = Desk::open("settled")?;
    let (job, stream) = ("a1b2".repeat(16), format!("job-{}", "a1b2".repeat(8)));
    let file = desk.dir.join("job.ndjson");
    std::fs::write(&file, format!("{}\n", row(0, "synth-code:job_status", json!({"progress": {"completed": 4, "total": 4}}))))?;
    let request = serde_json::from_value(json!({"stream": stream, "path": file}))?;
    glyph_bridge::register_op::handle(&mut desk.db, RUN, &request)?;
    let window: i64 = desk.db.query_row("SELECT window_ms FROM glyph_sources WHERE stream=?", [&stream], |row| row.get(0))?;
    assert_eq!(window, 15_000);
    assert!(saved(&desk.show_of(&stream, "box", "progress", json!(["completed", "total"]))?));
    desk.pass(1_000)?;
    desk.pass(1_000 + window)?;
    assert_eq!(desk.views(17_000)?[0]["state"], "running");
    let tx = desk.db.transaction()?;
    append_test_fact(&tx, RUN, "job.launch.settled", desk.cause, json!({"job": job}))?;
    tx.commit()?;
    let view = desk.views(9_000_000)?.remove(0);
    assert_eq!((&view["state"], &view["series"][0]["last"]), (&json!("done"), &json!(4.0)));
    desk.close()
}

#[test]
fn an_agent_defines_a_view_and_only_the_person_closes_it() -> Result<()> {
    let mut desk = Desk::open("agent")?;
    assert!(saved(&desk.show("loss", "line", json!(["loss"]))?));
    let first = desk.views(0)?.remove(0);
    assert_eq!(first["anchor"], json!({"turn": TURN, "tool": "c1"}), "it stands at the call that made it");
    for (kind, fields) in [("progress", json!(["a"])), ("line", json!([])), ("line", json!(["a", "a"])), ("metric", json!(["a", "b", "c", "d"])),
        ("bars", json!(["a\nb"])), ("line", json!(["\u{202e}evil"]))] {
        let answer = desk.show("bad", kind, fields.clone())?;
        assert!(matches!(&answer, ToolDispatch::RefusedWith { code: ToolRefusalCode::ToolArgumentsInvalid, refusal }
            if refusal.cause.starts_with("view.fields")), "{kind} {fields}");
    }
    let refused = |answer: ToolDispatch| match answer { ToolDispatch::Refused { code } => Some(code), _ => None };
    let unknown = json!({"action": "inline_view", "id": "x",
        "view": {"source": "nobody", "kind": "table", "title": "All", "fields": [], "anchor": null}});
    assert_eq!(refused(desk.ask(Policy::On, "core", unknown)?), Some(ToolRefusalCode::UiTargetUnknown));
    // An agent cannot close what the person sees, nor take the name of a view the runtime made.
    for request in [json!({"action": "inline_shown", "id": "loss", "shown": false}),
        json!({"action": "inline_view", "id": "auto:x", "view": null})] {
        assert!(refused(desk.ask(Policy::On, "core", request)?).is_some());
    }
    let expected_revision = desk.revision()?;
    owner(&mut desk.db, RUN, OwnerAction::ShowInline { expected_revision, id: "loss".into(), shown: false })?;
    assert_eq!(desk.views(0)?[0]["shown"], false);
    // A new definition of a closed view does not open it, and a removed view is gone.
    assert!(saved(&desk.show("loss", "metric", json!(["loss"]))?));
    let second = desk.views(0)?.remove(0);
    assert_eq!((&second["kind"], &second["shown"]), (&json!("metric"), &json!(false)));
    assert!(saved(&desk.ask(Policy::On, "core", json!({"action": "inline_view", "id": "loss", "view": null}))?));
    assert!(desk.views(0)?.is_empty());
    desk.close()
}
