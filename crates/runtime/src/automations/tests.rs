//! Automations against a real journal: time is injected, every pass is the ticker's own, and a
//! restart is the journal opened again from disk.
use std::path::PathBuf;

use anyhow::{Context, Result, bail};
use rusqlite::{Connection, Transaction, params};
use serde_json::json;

use super::approval;
use crate::profile_agents::{ToolCatalog, store as profiles};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use crate::wakes::Pass;

mod endings;
mod side_grant;
mod signed_out;
mod provider_pause;
mod restart;
mod unreadable;
mod watches;
mod zone_outage;

#[expect(clippy::disallowed_types, reason = "tests read wire replies")]
type Wire = serde_json::Value;

const RUN: &str = "automation-run";
const TURN: &str = "turn-1";
/// 2027-01-04 (a Monday) 13:59:00 UTC, a minute before 9 AM in New York.
const BEFORE_NINE: i64 = 1_799_071_140_000;
const NINE: i64 = BEFORE_NINE + 60_000;
const HOUR: i64 = 3_600_000;
const DAY: i64 = 24 * HOUR;

/// How a stand-in supervisor leaves its command.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum End {
    Exit(i32),
    Signal(i32),
    Timeout,
    OutputTooLarge,
    Cancelled,
    /// The host could not start it: a status is missing, not zero.
    NotStarted,
    /// It exited with 1, and the disk had no room for the stream's last row.
    RowNotWritten,
    /// The supervisor was killed and recorded nothing.
    Lost,
    /// It recorded an exit, and the record was damaged since.
    Damaged,
}

impl End {
    fn record(self) -> Option<Wire> {
        let (ending, status, code) = match self {
            Self::Exit(status) => ("exited", Some(status), None),
            Self::Signal(signal) => ("signaled", Some(-signal), Some(format!("command_signal_{signal}"))),
            Self::Timeout => ("timeout", Some(-9), Some("command_timeout".to_owned())),
            Self::OutputTooLarge => ("output_too_large", Some(-9), Some("command_output_too_large".to_owned())),
            Self::Cancelled => ("cancelled", Some(-15), Some("command_cancelled".to_owned())),
            Self::NotStarted => ("not_started", None, Some("command_not_started".to_owned())),
            Self::RowNotWritten => ("exited", Some(1), None),
            Self::Lost | Self::Damaged => return None,
        };
        Some(json!({"ending": ending, "status": status, "code": code, "duration_ms": 9, "ended_ms": NINE}))
    }

    fn row(self, record: &Wire) -> Wire {
        const GLYPH_RUN: &str = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b";
        json!({
            "schema": "synth.trace-stream-event.v2", "run_id": GLYPH_RUN, "subject": GLYPH_RUN, "producer_id": "p",
            "epoch": "e", "seq": 1, "kind": "command:progress",
            "body": {"closed_by": "worker", "exit_status": record["status"], "duration_ms": record["duration_ms"],
                     "lifecycle": if self == Self::Exit(0) { "completed" } else { "failed" }},
        })
    }
}

struct Fixture {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

fn fixture(label: &str) -> Result<Fixture> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("automations-{label}-{}-{nanos}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, TURN, cause])?;
    let profile = json!({"protocol": 1, "core": "inkling-2-mini", "side": "inkling-2-mini", "wake": "manual"}).to_string();
    tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", params![RUN, profile])?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    profiles::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &profiles::ChangeActor::User)?;
    tx.commit()?;
    Ok(Fixture { dir, db, cause })
}

impl Fixture {
    fn restart(&mut self) -> Result<()> {
        self.db = crate::journal::open(&self.dir)?;
        Ok(())
    }

    fn pass(&mut self, at: i64) -> Result<Pass> {
        let tx = self.db.transaction()?;
        let pass = crate::wakes::ticker::journal_pass(&tx, at)?;
        tx.commit()?;
        Ok(pass)
    }

    /// The change an approved card makes, at an injected time.
    fn approved(&mut self, op: &str, id: &str, revision: u32, definition: &Wire, at: i64) -> Result<Result<Wire, Wire>> {
        let body = json!({
            "op": op, "actor": "core", "automation_id": id, "revision": revision, "label": id, "definition": definition,
        });
        let tx = self.db.transaction()?;
        let delivered = approval::deliver(&tx, RUN, &format!("card-{op}-{id}-{revision}"), &body.to_string(), at)?;
        tx.commit()?;
        Ok(match delivered {
            Ok(applied) => Ok(serde_json::from_str(applied.get())?),
            Err(refusal) => Err(serde_json::from_str(&refusal)?),
        })
    }

    fn deploy(&mut self, id: &str, definition: &Wire, at: i64) -> Result<()> {
        self.approved("deploy", id, 1, definition, at)?.map_err(|refusal| anyhow::anyhow!("refused: {refusal}"))?;
        Ok(())
    }

    fn row(&self, id: &str, at: i64) -> Result<Wire> {
        let rows = serde_json::to_value(super::projection::rows(&self.db, RUN, at)?)?;
        rows.as_array().and_then(|rows| rows.iter().find(|row| row["id"] == id)).cloned().with_context(|| format!("no row {id}"))
    }

    fn control(&mut self, id: &str, revision: u32, action: &str, operation: &str, at: i64) -> Result<Wire> {
        let command = json!({"op": "automation.control", "automation_id": id, "revision": revision,
                             "action": action, "operation": operation});
        let request: crate::journal::Request =
            serde_json::from_value(json!({"version": 2, "run": RUN, "viewer": null, "command": command}))?;
        let crate::journal::Command::AutomationControl(control) = &request.command else { bail!("not a control") };
        let reply = super::control::apply(&mut self.db, &request, control, at)?;
        Ok(serde_json::to_value(reply)?)
    }

    fn link(&mut self, id: &str, panel: &str, operation: &str) -> Result<Wire> {
        let command = json!({"op": "automation.link", "automation_id": id, "label": id, "source_id": "reviews",
                             "view_id": "single-value", "panel_id": panel, "monitor": null, "operation": operation});
        let request: crate::journal::Request =
            serde_json::from_value(json!({"version": 2, "run": RUN, "viewer": null, "command": command}))?;
        let crate::journal::Command::AutomationLink(link) = &request.command else { bail!("not a link") };
        Ok(serde_json::to_value(super::control::link(&mut self.db, &request, link, NINE)?)?)
    }

    fn fact(&mut self, kind: &str, payload: Wire) -> Result<i64> {
        let tx = self.db.transaction()?;
        let seq = crate::journal::append_test_fact(&tx, RUN, kind, self.cause, payload)?;
        tx.commit()?;
        Ok(seq)
    }

    fn wakes(&self, role: &str) -> Result<i64> {
        Ok(self.db.query_row(
            "SELECT count(*) FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND e.kind='wake.fired' AND json_extract(e.payload,'$.key') GLOB 'automation:*'
               AND q.status='queued'",
            [RUN, role],
            |row| row.get(0),
        )?)
    }

    fn operation(&self, effect: &str) -> Result<String> {
        Ok(self.db.query_row("SELECT operation FROM effect_delivery WHERE run=? AND id=?", [RUN, effect], |row| row.get(0))?)
    }

    /// The effect authority launches `effect`, and its supervisor stands in for a real one: the
    /// files are those `command_supervisor.py` leaves, and the bridge reads them.
    fn command(&mut self, effect: &str, end: Option<End>) -> Result<()> {
        let operation = self.operation(effect)?;
        let root = crate::research_actions::state_directory(&self.db)?.join("research-effects").join(&operation);
        let glyph = root.join("glyph");
        std::fs::create_dir_all(glyph.join("producers"))?;
        std::fs::write(root.join("job.json"), json!({
            "schema": "synth-code.command-job.v1", "operation": operation, "writes": ["out"], "started_ms": 1,
        }).to_string())?;
        let tx = self.db.transaction()?;
        tx.execute("UPDATE effects SET phase='succeeded' WHERE run=? AND id=?", [RUN, effect])?;
        crate::glyph_bridge::register_op::follow_launched(
            &tx, RUN, &crate::command_run::stream_id_for_job(&operation), &glyph, engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
        )?;
        tx.commit()?;
        let Some(end) = end else { return Ok(()) };
        if let Some(record) = end.record() {
            std::fs::write(root.join("exit.json"), record.to_string())?;
            if end != End::RowNotWritten {
                std::fs::write(glyph.join("producers/p.ndjson"), end.row(&record).to_string() + "\n")?;
            }
        }
        if end == End::Damaged {
            std::fs::write(root.join("exit.json"), "{")?;
        }
        // Nobody holds the lease: the supervisor and its command are gone.
        Ok(std::fs::write(root.join("worker.lease"), "")?)
    }

    fn call(&mut self, actor: &str, call_id: &str, arguments: &Wire) -> Result<ToolDispatch> {
        let cause = self.cause;
        let tx = self.db.transaction()?;
        let dispatch = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(
            &tx,
            &StepContext { run: RUN, identity: "automation-run/turn-1", step: 0, turn: TURN, actor, cause },
            &ToolCall { call_id, name: super::tool::TOOL_NAME, arguments: &arguments.to_string() },
        )?;
        tx.commit()?;
        Ok(dispatch)
    }
}

fn wake(role: &str) -> Wire {
    json!({"type": "wake", "role": role, "note": "look at the results"})
}

fn job(name: &str) -> Wire {
    json!({"argv": ["make", name], "command": null, "cwd": ".", "timeout_seconds": 60, "writes": ["out"], "network": "off"})
}

fn nine(missed: &str) -> Wire {
    json!({"type": "schedule", "cron": "0 9 * * *", "time_zone": "America/New_York", "missed": missed, "then": wake("manager")})
}

fn code(refusal: &Wire) -> &str {
    refusal["code"].as_str().unwrap_or_default()
}

fn refusal_code(result: Result<Wire>) -> Result<String> {
    let Err(error) = result else { bail!("the control was accepted") };
    let refusal = error.downcast_ref::<crate::fault::Refusal>().context("untyped refusal")?;
    Ok(serde_json::to_value(refusal)?["code"].as_str().unwrap_or_default().to_owned())
}

#[test]
fn core_asks_and_nothing_exists_until_the_owner_approves_the_card() -> Result<()> {
    let mut journal = fixture("card")?;
    let ask = json!({"action": "deploy", "automation_id": "morning", "label": "Morning check", "definition": nine("run_once")});
    let (effect_id, digest) = match journal.call("core", "c1", &ask)? {
        ToolDispatch::AwaitingApproval { effect_id, digest } => (effect_id, digest),
        ToolDispatch::RefusedWith { refusal, .. } => bail!("refused: {}: {}", refusal.code, refusal.cause),
        _ => bail!("an automation was created without an approval card"),
    };
    let body: String = journal.db.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, effect_id.as_str()], |row| row.get(0))?;
    let card: Wire = serde_json::from_str(&body)?;
    assert_eq!((card["op"].as_str(), card["revision"].as_u64()), (Some("deploy"), Some(1)));
    assert_eq!(card["definition"], nine("run_once"));
    assert!(super::projection::rows(&journal.db, RUN, NINE)?.is_empty());
    journal.pass(NINE + 400 * DAY)?;
    assert_eq!(journal.wakes("manager")?, 0);
    // The same call again is the same card, never a second one.
    let ToolDispatch::AwaitingApproval { effect_id: again, .. } = journal.call("core", "c1", &ask)? else { bail!("no card") };
    assert_eq!(again, effect_id);

    let tx = journal.db.transaction()?;
    crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
    tx.commit()?;
    let crate::effect_delivery::Step::Perform(pending) =
        crate::effect_delivery::execute(&mut journal.db, RUN, &effect_id, &|| {})?
    else {
        bail!("the approved card did not dispatch");
    };
    let db = &mut journal.db;
    let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
    let row = journal.row("morning", 0)?;
    assert_eq!((row["state"].as_str(), row["owner_role"].as_str()), (Some("waiting"), Some("core")));
    assert_eq!(row["history"][0]["cause"], json!({"type": "approval"}));

    // A change needs a card too, and another agent cannot ask at all.
    for action in ["pause", "remove"] {
        let ask = json!({"action": action, "automation_id": "morning", "label": null, "definition": null});
        assert!(matches!(journal.call("core", action, &ask)?, ToolDispatch::AwaitingApproval { .. }), "{action}");
    }
    assert_eq!(journal.row("morning", 0)?["state"], "waiting");
    assert!(matches!(journal.call("advisor", "c9", &ask)?, ToolDispatch::Refused { .. }));
    Ok(())
}

#[test]
fn a_definition_this_build_cannot_run_is_refused_by_name() -> Result<()> {
    let mut journal = fixture("refuse")?;
    let own_turn = json!({"type": "event", "on": {"type": "turn_settled", "role": "manager"}, "then": wake("manager")});
    let probe = json!({"type": "check", "source": {"type": "probe", "command": "date"}, "condition": {"type": "changed"},
                       "every": {"type": "interval", "ms": 1000}, "cooldown_ms": 0, "then": wake("manager")});
    let mut zone = nine("skip");
    zone["time_zone"] = json!("Mars/Olympus");
    let mut cron = nine("skip");
    cron["cron"] = json!("0 0 31 2 *");
    let mut role = nine("skip");
    role["then"] = wake("nobody");
    let mut command = nine("skip");
    command["then"] = json!({"type": "run_command", "job": {"argv": ["ls"], "command": null, "cwd": "/etc",
        "timeout_seconds": 5, "writes": [], "network": "off"}});
    let mut pattern = nine("skip");
    pattern["then"] = json!({"type": "run_command", "job": {"argv": ["latexmk"], "command": null, "cwd": ".",
        "timeout_seconds": 5, "writes": ["pdflatex*.fls"], "network": "off"}});
    let circle = json!({"type": "dag", "then": {"type": "none"}, "steps": [
        {"id": "a", "needs": ["b"], "job": job("a"), "attempts_max": 1}, {"id": "b", "needs": ["a"], "job": job("b"), "attempts_max": 1}]});
    let stuck = json!({"type": "state_machine", "initial": "a", "limit": 5,
        "states": [{"name": "a", "terminal": false}, {"name": "b", "terminal": true}, {"name": "lost", "terminal": true}],
        "transitions": [{"from": "a", "on": {"type": "job_settled", "outcome": "any"}, "to": "b", "then": {"type": "none"}}]});
    let panel = json!({"type": "panel", "source": "s", "view": "v", "panel_id": "p", "check": null});
    for (definition, expected) in [
        (own_turn, "automation_would_repeat_itself"),
        (probe, "automation_check_source_unsupported"),
        (zone, "automation_time_zone_invalid"),
        (cron, "automation_schedule_invalid"),
        (role, "automation_target_unknown"),
        (command, "automation_command_invalid"),
        (pattern, "automation_command_invalid"),
        (circle, "automation_steps_invalid"),
        (stuck, "automation_states_invalid"),
        (panel, "automation_panel_owner_only"),
    ] {
        let ask = json!({"action": "deploy", "automation_id": "x", "label": "X", "definition": definition});
        let ToolDispatch::RefusedWith { refusal, .. } = journal.call("core", expected, &ask)? else { bail!("accepted {expected}") };
        assert_eq!(refusal.code, expected, "{}", refusal.cause);
        // A card approved anyway (an older build's, say) is checked again.
        let Err(refused) = journal.approved("deploy", "x", 1, &ask["definition"], NINE)? else { bail!("stored {expected}") };
        assert_eq!(code(&refused), expected);
    }
    assert!(super::projection::rows(&journal.db, RUN, NINE)?.is_empty());
    Ok(())
}

#[test]
fn a_schedule_acts_once_for_each_due_time() -> Result<()> {
    let mut journal = fixture("schedule")?;
    journal.deploy("morning", &nine("run_once"), BEFORE_NINE)?;
    assert_eq!(journal.pass(BEFORE_NINE)?.next_due_ms, Some(NINE));
    assert_eq!(journal.wakes("manager")?, 0);

    journal.pass(NINE)?;
    journal.restart()?;
    journal.pass(NINE)?;
    // The clock moves back an hour and reaches nine again.
    journal.pass(NINE - HOUR)?;
    journal.pass(NINE + 1_000)?;
    assert_eq!(journal.wakes("manager")?, 1);
    let row = journal.row("morning", NINE + 1_000)?;
    assert_eq!(row["next_run_ms"], NINE + DAY);
    assert_eq!((row["last_run"]["outcome"].as_str(), row["last_run"]["missed"].as_u64()), (Some("queued"), Some(0)));
    assert_eq!(row["history"][0]["cause"], json!({"type": "due", "at_ms": NINE}));

    // Four mornings pass with the computer asleep: one action, for the last of them.
    journal.pass(NINE + 4 * DAY + HOUR)?;
    assert_eq!(journal.wakes("manager")?, 2);
    let row = journal.row("morning", NINE + 4 * DAY + HOUR)?;
    assert_eq!(row["history"][0]["cause"]["at_ms"], NINE + 4 * DAY);
    assert_eq!(row["last_run"]["missed"], 4);
    assert_eq!(row["next_run_ms"], NINE + 5 * DAY);
    Ok(())
}

#[test]
fn a_schedule_that_skips_missed_times_says_so_and_goes_on() -> Result<()> {
    let mut journal = fixture("skip")?;
    journal.deploy("morning", &nine("skip"), BEFORE_NINE)?;
    journal.pass(NINE + 2 * DAY + HOUR)?;
    assert_eq!(journal.wakes("manager")?, 0);
    let row = journal.row("morning", NINE + 2 * DAY + HOUR)?;
    assert_eq!((row["last_run"]["outcome"].as_str(), row["last_run"]["missed"].as_u64()), (Some("skipped"), Some(3)));
    journal.pass(NINE + 3 * DAY)?;
    assert_eq!(journal.wakes("manager")?, 1);
    // A schedule nothing acts on reads stale, not waiting.
    assert_eq!(journal.row("morning", NINE + 5 * DAY)?["state"], "stale");
    Ok(())
}

#[test]
fn an_event_is_acted_on_once_and_only_after_the_approval() -> Result<()> {
    let mut journal = fixture("event")?;
    journal.fact("job.failed", json!({"job": "before"}))?;
    let on_failure = json!({"type": "event", "on": {"type": "job_settled", "outcome": "failed"}, "then": wake("manager")});
    journal.deploy("failures", &on_failure, NINE)?;
    journal.pass(NINE)?;
    assert_eq!(journal.wakes("manager")?, 0);
    journal.fact("job.launch.settled", json!({"job": "fine"}))?;
    let seq = journal.fact("job.failed", json!({"job": "broken"}))?;
    journal.pass(NINE + 1)?;
    journal.pass(NINE + 2)?;
    // Even with the cursor lost, the same event is not acted on again.
    journal.db.execute("UPDATE automations_v1 SET cursor=0", [])?;
    journal.restart()?;
    journal.db.execute("DELETE FROM events WHERE kind='no.such.kind'", [])?;
    journal.pass(NINE + 3)?;
    let caused: Vec<i64> = journal
        .db
        .prepare("SELECT json_extract(cause,'$.seq') FROM automation_history_v1 WHERE event='\"transitioned\"' ORDER BY seq")?
        .query_map([], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(caused.iter().filter(|cause| **cause == seq).count(), 1);
    Ok(())
}

#[test]
fn a_state_machine_moves_on_its_events_and_ends() -> Result<()> {
    let mut journal = fixture("machine")?;
    let event = |outcome: &str| json!({"type": "job_settled", "outcome": outcome});
    let machine = json!({"type": "state_machine", "initial": "building", "limit": 4,
        "states": [{"name": "building", "terminal": false}, {"name": "testing", "terminal": false}, {"name": "ready", "terminal": true}],
        "transitions": [
            {"from": "building", "on": event("completed"), "to": "testing", "then": {"type": "run_command", "job": job("test")}},
            {"from": "testing", "on": event("completed"), "to": "ready", "then": wake("manager")},
            {"from": "testing", "on": event("failed"), "to": "building", "then": {"type": "none"}}]});
    journal.deploy("release", &machine, NINE)?;
    journal.fact("job.launch.settled", json!({"job": "build"}))?;
    let launches = journal.pass(NINE + 1)?.launches;
    let [launch] = launches.as_slice() else { bail!("expected one command, got {launches:?}") };
    let row = journal.row("release", NINE + 1)?;
    assert_eq!((row["machine"]["current"].as_str(), row["state"].as_str()), (Some("testing"), Some("running")));

    // Its own command ends, which is the event the next state waits for.
    journal.command(&launch.effect, None)?;
    journal.pass(NINE + 2)?;
    assert_eq!(journal.row("release", NINE + 2)?["machine"]["current"], "testing");
    journal.command(&launch.effect, Some(End::Exit(0)))?;
    journal.restart()?;
    journal.pass(NINE + 3)?;
    journal.pass(NINE + 4)?;
    let row = journal.row("release", NINE + 4)?;
    assert_eq!((row["machine"]["current"].as_str(), row["state"].as_str()), (Some("ready"), Some("done")));
    assert_eq!(row["machine"]["transitions_used"], 2);
    assert_eq!(journal.wakes("manager")?, 1);
    Ok(())
}

#[test]
fn a_state_machine_stops_at_its_limit() -> Result<()> {
    let mut journal = fixture("limit")?;
    let edge = |from: &str, to: &str| json!({"from": from, "to": to, "on": {"type": "job_settled", "outcome": "any"}, "then": {"type": "none"}});
    let machine = json!({"type": "state_machine", "initial": "a", "limit": 3,
        "states": [{"name": "a", "terminal": false}, {"name": "b", "terminal": false}], "transitions": [edge("a", "b"), edge("b", "a")]});
    journal.deploy("loop", &machine, NINE)?;
    for _ in 0..6 {
        journal.fact("job.failed", json!({"job": "x"}))?;
    }
    journal.pass(NINE + 1)?;
    let row = journal.row("loop", NINE + 1)?;
    assert_eq!((row["state"].as_str(), row["machine"]["transitions_used"].as_u64()), (Some("failed"), Some(3)));
    assert_eq!(row["state_reason"]["code"], "transition_limit_reached");
    Ok(())
}

fn dag() -> Wire {
    json!({"type": "dag", "then": wake("manager"), "steps": [
        {"id": "fetch", "needs": [], "job": job("fetch"), "attempts_max": 2},
        {"id": "train", "needs": ["fetch"], "job": job("train"), "attempts_max": 1},
        {"id": "report", "needs": ["train"], "job": job("report"), "attempts_max": 1}]})
}

fn only(pass: &Pass) -> Result<String> {
    let [launch] = pass.launches.as_slice() else { bail!("expected one command, got {:?}", pass.launches) };
    Ok(launch.effect.clone())
}

#[test]
fn a_dag_runs_each_step_after_its_needs_and_retries_a_failed_one() -> Result<()> {
    let mut journal = fixture("dag")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    // Still unlaunched after a restart: the same command, not another.
    journal.restart()?;
    assert_eq!(only(&journal.pass(NINE + 1)?)?, first);
    journal.command(&first, Some(End::Exit(1)))?;
    let retry = only(&journal.pass(NINE + 2)?)?;
    assert_ne!(retry, first);
    let row = journal.row("nightly", NINE + 2)?;
    assert_eq!((row["steps"][0]["state"].as_str(), row["steps"][0]["attempt"].as_u64()), (Some("running"), Some(2)));
    assert_eq!(row["steps"][1]["state"], "waiting");
    for at in 3..6 {
        let effect = only(&journal.pass(NINE + at)?)?;
        journal.command(&effect, Some(End::Exit(0)))?;
    }
    journal.pass(NINE + 7)?;
    journal.pass(NINE + 8)?;
    let row = journal.row("nightly", NINE + 8)?;
    assert_eq!(row["state"], "done");
    assert!(row["steps"].as_array().is_some_and(|steps| steps.iter().all(|step| step["state"] == "done")), "{row}");
    assert_eq!(journal.wakes("manager")?, 1);
    Ok(())
}

#[test]
fn a_command_not_yet_started_waits_while_paused_and_is_called_off_when_cancelled() -> Result<()> {
    let mut journal = fixture("dag-held")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    journal.control("nightly", 1, "pause", "p", NINE + 1)?;
    assert!(journal.pass(NINE + 2)?.launches.is_empty());
    journal.control("nightly", 1, "resume", "r", NINE + 3)?;
    assert_eq!(only(&journal.pass(NINE + 4)?)?, first);
    journal.control("nightly", 1, "cancel", "c", NINE + 5)?;
    assert!(journal.pass(NINE + 6)?.launches.is_empty());
    let phase: String = journal.db.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, first.as_str()], |row| row.get(0))?;
    assert_eq!(phase, "denied");
    let row = journal.row("nightly", NINE + 6)?;
    assert_eq!(row["state"], "cancelled");
    assert!(row["steps"].as_array().is_some_and(|steps| steps.iter().all(|step| step["state"] == "cancelled")), "{row}");
    Ok(())
}

#[test]
fn a_step_that_fails_for_good_blocks_what_needs_it() -> Result<()> {
    let mut journal = fixture("dag-fails")?;
    journal.deploy("nightly", &dag(), NINE)?;
    for at in 0..2 {
        let effect = only(&journal.pass(NINE + at)?)?;
        journal.command(&effect, Some(End::Exit(1)))?;
    }
    assert!(journal.pass(NINE + 3)?.launches.is_empty());
    let row = journal.row("nightly", NINE + 3)?;
    let states: Vec<_> = (0..3).map(|index| row["steps"][index]["state"].as_str()).collect();
    assert_eq!(states, [Some("failed"), Some("blocked"), Some("blocked")]);
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("step_failed")));
    assert_eq!(row["state_reason"]["cause"], "fetch");
    assert_eq!(journal.wakes("manager")?, 0);
    Ok(())
}

#[test]
fn an_agent_removed_after_the_approval_is_not_woken() -> Result<()> {
    let mut journal = fixture("revoked")?;
    journal.deploy("morning", &nine("run_once"), BEFORE_NINE)?;
    // The owner has since taken the target out of the agent set.
    journal.db.execute("UPDATE automations_v1 SET definition=replace(definition,'\"manager\"','\"retired\"')", [])?;
    journal.pass(NINE)?;
    let row = journal.row("morning", NINE)?;
    assert_eq!((row["last_run"]["outcome"].as_str(), row["last_run"]["reason"].as_str()), (Some("blocked"), Some("wake_role_unknown")));
    assert_eq!(row["next_run_ms"], NINE + DAY);
    Ok(())
}

#[test]
fn an_owner_control_is_applied_once_under_its_key() -> Result<()> {
    let mut journal = fixture("control")?;
    journal.deploy("morning", &nine("run_once"), BEFORE_NINE)?;
    let paused = journal.control("morning", 1, "pause", "op1", BEFORE_NINE)?;
    assert_eq!(paused["state"], "paused");
    assert_eq!(journal.control("morning", 1, "pause", "op1", BEFORE_NINE + 5)?, paused);
    assert_eq!(refusal_code(journal.control("morning", 1, "resume", "op1", NINE))?, "automation_operation_conflict");
    assert_eq!(refusal_code(journal.control("morning", 1, "pause", "op2", NINE))?, "automation_already_paused");
    assert_eq!(refusal_code(journal.control("morning", 2, "resume", "op3", NINE))?, "automation_revision_changed");
    journal.pass(NINE + HOUR)?;
    assert_eq!(journal.wakes("manager")?, 0);
    // Due times that passed while it was paused are not made up.
    journal.control("morning", 1, "resume", "op4", NINE + HOUR)?;
    journal.pass(NINE + HOUR)?;
    assert_eq!(journal.wakes("manager")?, 0);
    assert_eq!(journal.control("morning", 1, "run_now", "op5", NINE + HOUR)?["state"], "waiting");
    assert_eq!(journal.wakes("manager")?, 1);
    // Removing it takes back the wake no turn has started.
    journal.control("morning", 1, "remove", "op6", NINE + HOUR)?;
    assert_eq!(journal.wakes("manager")?, 0);
    assert!(super::projection::rows(&journal.db, RUN, NINE + HOUR)?.is_empty());
    assert_eq!(refusal_code(journal.control("morning", 1, "pause", "op7", NINE))?, "automation_not_found");
    assert_eq!(refusal_code(journal.control("gone", 1, "pause", "op8", NINE))?, "automation_not_found");
    Ok(())
}

#[test]
fn a_panel_is_linked_once_and_each_refused_link_names_its_own_cause() -> Result<()> {
    let mut journal = fixture("link")?;
    let linked = journal.link("reviews", "live-reviews", "op1")?;
    assert_eq!((linked["action"].as_str(), linked["automation_id"].as_str()), (Some("link"), Some("reviews")));
    assert_eq!(journal.link("reviews", "live-reviews", "op1")?, linked);
    for (id, panel, operation, expected) in [
        ("reviews", "another-panel", "op1", "automation_operation_conflict"),
        ("reviews", "another-panel", "op2", "automation_id_in_use"),
        ("reviews-again", "live-reviews", "op3", "automation_panel_already_linked"),
    ] {
        assert_eq!(refusal_code(journal.link(id, panel, operation))?, expected);
    }
    assert_eq!(super::projection::rows(&journal.db, RUN, NINE)?.len(), 1);
    journal.link("alerts", "live-alerts", "op4")?;
    // Removing the row releases its panel and its id.
    journal.control("reviews", 1, "remove", "op5", NINE)?;
    assert_eq!(journal.link("reviews-again", "live-reviews", "op6")?["revision"], 1);
    assert_eq!(journal.link("reviews", "third-panel", "op7")?["revision"], 2);
    Ok(())
}

#[test]
fn an_approval_for_an_older_revision_changes_nothing() -> Result<()> {
    let mut journal = fixture("revision")?;
    journal.deploy("morning", &nine("run_once"), BEFORE_NINE)?;
    journal.approved("revise", "morning", 2, &nine("skip"), BEFORE_NINE)?.map_err(|refusal| anyhow::anyhow!("{refusal}"))?;
    let Err(refusal) = journal.approved("revise", "morning", 2, &nine("run_once"), BEFORE_NINE)? else { bail!("applied twice") };
    assert_eq!(code(&refusal), "automation_revision_changed");
    let Err(refusal) = journal.approved("deploy", "morning", 1, &nine("run_once"), BEFORE_NINE)? else { bail!("deployed over") };
    assert_eq!(code(&refusal), "automation_already_exists");
    assert_eq!(journal.row("morning", BEFORE_NINE)?["definition"]["missed"], "skip");
    Ok(())
}

fn transaction_count(tx: &Transaction<'_>, table: &str) -> Result<i64> {
    Ok(tx.query_row(&format!("SELECT count(*) FROM {table} WHERE run=?"), [RUN], |row| row.get(0))?)
}

#[test]
fn a_check_acts_through_its_automation_and_no_agent_can_change_it() -> Result<()> {
    let mut journal = fixture("check")?;
    let mut check = json!({"type": "check", "source": {"type": "journal", "kind": "job.failed"},
        "condition": {"type": "count", "kind": "events", "at_least": 1}, "every": {"type": "on_commit"},
        "cooldown_ms": 0, "then": wake("manager")});
    journal.deploy("failures", &check, NINE)?;
    journal.pass(NINE)?;
    assert_eq!((journal.row("failures", NINE)?["state"].as_str(), journal.wakes("manager")?), (Some("running"), 0));
    journal.fact("job.failed", json!({"job": "broken"}))?;
    journal.pass(NINE + 1)?;
    journal.pass(NINE + 2)?;
    let row = journal.row("failures", NINE + 2)?;
    assert_eq!((row["last_run"]["outcome"].as_str(), journal.wakes("manager")?), (Some("queued"), 1), "{row}");
    assert_eq!(row["history"][0]["cause"]["kind"], "monitor.fired");

    let tx = journal.db.transaction()?;
    let refused = crate::monitors::tools::monitor_delete(
        &tx, RUN, "manager", crate::monitors::tools::Manage::Any, serde_json::from_value(json!({"id": "automation:failures"}))?,
    )?;
    assert_eq!(serde_json::to_value(refused)?["status"], "refused");
    assert_eq!(transaction_count(&tx, "monitors_v1")?, 1);
    tx.commit()?;

    check["cooldown_ms"] = json!(5_000);
    journal.approved("revise", "failures", 2, &check, NINE + 3)?.map_err(|refusal| anyhow::anyhow!("{refusal}"))?;
    journal.control("failures", 2, "remove", "gone", NINE + 4)?;
    let tx = journal.db.transaction()?;
    assert_eq!(transaction_count(&tx, "monitors_v1")?, 0);
    Ok(())
}

#[test]
fn an_automation_on_a_stream_that_stopped_moving_reads_stale() -> Result<()> {
    let mut journal = fixture("silent")?;
    let on_build = json!({"type": "event", "on": {"type": "source_fact", "source": "builds", "kind": "attempt.finished"}, "then": wake("manager")});
    journal.deploy("builds", &on_build, NINE)?;
    assert_eq!(journal.row("builds", NINE)?["state"], "waiting");
    journal.db.execute(
        "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state) VALUES(?1,'builds','/none',1000,1000,1,'stalled')",
        [RUN],
    )?;
    let row = journal.row("builds", NINE)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("stale"), Some("source_silent")));
    Ok(())
}

#[test]
fn the_tool_schema_is_one_json_object_with_the_monitor_shapes() -> Result<()> {
    let tool = serde_json::to_value(super::tool::definition()?)?;
    for shape in ["job", "then", "event", "source", "condition", "every"] {
        assert!(tool["parameters"]["$defs"][shape].is_object(), "{shape}");
    }
    Ok(())
}
