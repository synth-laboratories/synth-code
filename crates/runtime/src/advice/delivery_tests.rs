//! SYN-6423 advice-wake switch on a real journal: an advice turn is delivered by
//! the general wake path exactly once, coalesced per comparison, across restarts.
use super::delivery::{self, ADVICE_ROLE};
use super::{enqueue, facts, jobs::Claim};
use crate::run_facts::{ActorRef, CauseRef};
use crate::surface::native;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::OperationId;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

#[path = "delivery_tests/failed_review.rs"]
mod failed_review;
#[path = "delivery_tests/late_review.rs"]
mod late_review;

const RUN: &str = "advice-wake";
const WINDOW: std::time::Duration = std::time::Duration::from_millis(200);

/// Claims reserve provider turns; run each test in a child whose provider
/// interpreter is this binary, like the routing tests.
fn in_child(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .status()?;
    ensure!(status.success(), "{test} failed in its child");
    Ok(true)
}

fn dir(name: &str) -> Result<PathBuf> {
    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("sc-advice-wake-{name}-{}-{nonce}", std::process::id()));
    std::fs::create_dir(&dir)?;
    Ok(dir)
}

fn command(db: &mut Connection, command: serde_json::Value) -> Result<()> {
    let request = serde_json::from_value(json!({
        "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": command.clone()
    }))?;
    // Batchable commands (start) append directly; the rest go through the writer.
    let tx = db.transaction()?;
    match crate::journal::append_request(&tx, request) {
        Ok(_) => tx.commit()?,
        Err(_) => {
            drop(tx);
            let request = serde_json::from_value(json!({
                "version": crate::protocol::WIRE_VERSION, "run": RUN, "command": command
            }))?;
            crate::journal::apply_writer(db, request, &crate::surface::Feed::default())?;
        }
    }
    Ok(())
}

fn open(dir: &Path) -> Result<Connection> {
    crate::journal::open(dir)
}

/// The shipped Advisor entry alone. These tests count advice wakes only, so their
/// profile arms no other agent's policy wakes.
fn advisor_only() -> Result<Vec<crate::profile_agents::AgentEntry>> {
    let advisor: Vec<_> = crate::profile_agents::defaults()
        .map_err(|refusal| anyhow::anyhow!(refusal))?
        .into_iter()
        .filter(|agent| agent.name == "advisor")
        .collect();
    ensure!(advisor.len() == 1, "the shipped defaults carry one advisor entry");
    // These cases are about grade delivery; the launch setup wake (`source.monitorable`, which a
    // Hillclimb grade's source registration also commits) is proven in `routing_tests::advisor`.
    Ok(advisor
        .into_iter()
        .map(|mut agent| {
            agent.wake.signals.retain(|signal| signal.0 == "grade.recorded");
            agent
        })
        .collect())
}

fn started(dir: &Path) -> Result<Connection> {
    started_with_agents(dir, advisor_only()?)
}

fn started_without_finish_review(dir: &Path) -> Result<Connection> {
    let mut agents = advisor_only()?;
    for agent in &mut agents {
        agent.tools.retain(|tool| tool != "finish_review");
    }
    started_with_agents(dir, agents)
}

fn started_with_agents(dir: &Path, agents: Vec<crate::profile_agents::AgentEntry>) -> Result<Connection> {
    let mut db = open(dir)?;
    command(&mut db, json!({"op":"start"}))?;
    command(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false,
        "subagents":"on", "agents": agents
    }}))?;
    Ok(db)
}

fn rev(db: &Connection) -> Result<String> {
    Ok(db.query_row(
        "SELECT rev FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
        [RUN],
        |r| r.get(0),
    )?)
}

fn latest(tx: &rusqlite::Transaction<'_>) -> Result<i64> {
    Ok(tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?)
}

/// What `research` does for an automatic paired grade: grade, wake, enqueue.
fn paired_grade(db: &mut Connection, candidate: &str) -> Result<i64> {
    let rev = rev(db)?;
    let tx = db.transaction()?;
    // A paired grade's constraint is its cause: one constraint for every grade here.
    let cause = tx.query_row("SELECT min(seq) FROM events WHERE run=?", [RUN], |r| r.get::<_, i64>(0))?;
    let grade = native::append(
        &tx,
        RUN,
        native::PAIRED_GRADE,
        cause,
        json!({"id":format!("grade-{}", latest(&tx)?),"profile":rev,"pair":{"baseline_hash":"b",
               "candidate_hash":candidate,"metric":"m","split":"s","seed":1}}),
        ActorRef::Plugin("research"),
        None,
    )?;
    let wake = facts::wake_schedule(
        &tx,
        RUN,
        grade,
        &format!("wake-{grade}"),
        ActorRef::Engine,
        CauseRef::System("research_policy"),
        json!({"origin":"advice","role":ADVICE_ROLE,"profile":rev,"grade":grade}),
    )?;
    enqueue(&tx, RUN, grade, wake, &rev)?;
    tx.commit()?;
    Ok(grade)
}

/// What `hillclimb` does for an admitted wake intent: no coalescing window.
fn hillclimb_grade(db: &mut Connection) -> Result<i64> {
    let rev = rev(db)?;
    let tx = db.transaction()?;
    let cause = latest(&tx)?;
    let grade = native::append(
        &tx,
        RUN,
        crate::wakes::condition::HILLCLIMB_GRADE,
        cause,
        json!({"operation":"grade","campaign":1,"candidate":1,"constraint":cause,"evaluator":"e",
               "cohort":"c","seed":1,"metric":"m","unit":"u","baseline_sha256":"b",
               "measurement":"m","pair":{}}),
        ActorRef::Plugin("hillclimb"),
        None,
    )?;
    let wake = facts::wake_schedule(
        &tx,
        RUN,
        grade,
        &format!("wake-{grade}"),
        ActorRef::Plugin("hillclimb"),
        CauseRef::System("hillclimb_wake_intent"),
        json!({"origin":"advice","role":ADVICE_ROLE,"profile":rev,"grade":grade,"intent":grade}),
    )?;
    tx.execute("INSERT INTO hillclimb_wakes VALUES(?,?,?,?)", params![RUN, grade, rev, wake])?;
    enqueue(&tx, RUN, grade, wake, &rev)?;
    tx.commit()?;
    Ok(grade)
}

fn tick(db: &mut Connection) -> Result<usize> {
    let tx = db.transaction()?;
    let pass = crate::wakes::tick(&tx, 0)?;
    tx.commit()?;
    Ok(pass.fired.len())
}

fn claim(db: &mut Connection) -> Result<Option<String>> {
    Ok(match crate::input_queue::claim(db)? {
        Some(Claim::Dispatch { id, .. }) => Some(id),
        Some(other) => {
            let blocked: Option<String> = db
                .query_row(
                    "SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='wake.blocked' ORDER BY seq DESC",
                    [RUN],
                    |r| r.get(0),
                )
                .optional()?;
            anyhow::bail!("unexpected claim {} blocked={blocked:?}", serde_json::to_string(&other)?)
        }
        None => None,
    })
}

fn count(db: &Connection, sql: &str) -> Result<i64> {
    Ok(db.query_row(sql, [RUN], |r| r.get(0))?)
}

fn queued_inputs(db: &Connection) -> Result<Vec<String>> {
    let mut statement =
        db.prepare("SELECT id FROM input_queue WHERE run=? AND status='queued' ORDER BY rowid")?;
    let ids = statement.query_map([RUN], |r| r.get(0))?.collect::<Result<Vec<_>, _>>()?;
    Ok(ids)
}

/// The coalescing window is wall clock (150 ms from the wake's `event_time`). A
/// loaded host can spend that between the grade and the claim, which made the
/// "inside the window" claim dispatch (SYN-6299: 2-3 of 20 parallel runs). Stamping
/// the ready rows' wakes an hour ahead keeps them inside the window whatever the
/// load; the "past the window" claims stay deterministic by sleeping `WINDOW`.
fn window_open(db: &Connection) -> Result<()> {
    let stamped = db.execute(
        "UPDATE event_time SET at=strftime('%Y-%m-%dT%H:%M:%fZ','now','+1 hour') \
         WHERE run=?1 AND seq IN (SELECT wake FROM advice WHERE run=?1 AND state=?2)",
        params![RUN, engine_core::lifecycle::Job::Ready.phase()],
    )?;
    ensure!(stamped == 1, "one ready advice wake to hold in its window, stamped {stamped}");
    Ok(())
}

fn advice_turns(db: &Connection) -> Result<i64> {
    count(db, "SELECT count(*) FROM turns t JOIN advice a USING(run,id) WHERE t.run=?")
}

/// Guards (SYN-6434): the advice turn steps as the enabled agent subscribed to
/// `grade.recorded` (reserving under the legacy actor names `side`), and its claim's
/// `wake.fired` carries the general `{key, role, trigger}` the TUI wire requires
/// (dropping them from `wake_fired_for_turn` fails the payload checks).
#[test]
fn advice_turn_steps_as_the_grade_subscriber_and_fires_a_keyed_wake() -> Result<()> {
    if in_child("advice::delivery_tests::advice_turn_steps_as_the_grade_subscriber_and_fires_a_keyed_wake")? {
        return Ok(());
    }
    let dir = dir("subscriber")?;
    let mut db = started(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    let id = format!("wake-{grade}");
    ensure!(claim(&mut db)? == Some(id.clone()));
    let role: String = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", params![RUN, id], |r| r.get(0))?;
    ensure!(role == "advisor", "the advice turn steps as the grade.recorded subscriber, got {role}");
    let tx = db.transaction()?;
    let key = crate::advice::comparison_key(&tx, RUN, grade, &rev(&tx)?)?;
    drop(tx);
    let payload: String = db.query_row(
        "SELECT payload FROM events WHERE run=? AND kind='wake.fired'",
        [RUN],
        |r| r.get(0),
    )?;
    let fired: serde_json::Value = serde_json::from_str(&payload)?;
    ensure!(fired["key"].as_str() == key.as_deref() && key.is_some(), "wake.fired key: {fired}");
    ensure!(fired["role"] == "advisor", "wake.fired role: {fired}");
    ensure!(
        fired["trigger"] == json!({"signal":{"kind":native::PAIRED_GRADE,"seq":grade}}),
        "wake.fired trigger: {fired}"
    );
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

fn measurement_job(candidate: &str, seed: &str) -> OperationId {
    OperationId(format!("{:x}", Sha256::digest(format!("job-{candidate}-{seed}"))))
}

fn record_measurement(db: &mut Connection, dir: &Path, candidate: &str, seed: &str) -> Result<i64> {
    let tx = db.transaction()?;
    let cause = latest(&tx)?;
    let step = crate::tool_registry::StepContext {
        run: RUN, identity: "grade", step: 0, turn: "core-turn", actor: "core", cause,
    };
    let job = measurement_job(candidate, seed);
    let glyph = crate::research_actions::mounted_glyph_path(dir, &job)?;
    let root = glyph.parent().context("command job root")?;
    if !root.join("job.json").exists() {
        std::fs::create_dir_all(glyph.join("producers"))?;
        crate::glyph_bridge::register_op::follow_launched(
            &tx, RUN, &crate::command_run::stream_id(&job), &glyph,
            engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
        )?;
        std::fs::write(root.join("job.json"), json!({
            "schema": "synth-code.command-job.v1", "operation": job.0, "writes": [],
        }).to_string())?;
        std::fs::write(root.join("exit.json"), r#"{"ending":"exited","status":0,"code":null,"duration_ms":9}"#)?;
    }
    let payload = json!({
        "metric": "iron achievements",
        "value": 1,
        "higher_is_better": true,
        "seeds": [seed],
        "candidate": candidate,
        "job": job.0,
    });
    ensure!(matches!(
        crate::grade_record::record(&tx, &step, &payload.to_string())?,
        crate::tool_registry::ToolDispatch::Completed { .. },
    ));
    let seq = tx.query_row(
        "SELECT MAX(seq) FROM native_domain_events WHERE run=?1 AND kind=?2",
        params![RUN, native::MEASUREMENT_GRADE],
        |row| row.get::<_, i64>(0),
    )?;
    tx.commit()?;
    Ok(seq)
}

#[test]
fn command_measurements_reserve_one_advisor_review_of_matched_candidates() -> Result<()> {
    let dir = dir("command-measurements")?;
    let mut db = started(&dir)?;
    ensure!(tick(&mut db)? == 0, "no measurements leave the Advisor quiet");
    record_measurement(&mut db, &dir, "baseline", "1")?;
    record_measurement(&mut db, &dir, "candidate-a", "2")?;
    record_measurement(&mut db, &dir, "candidate-a", "1")?;
    let candidate_a = record_measurement(&mut db, &dir, "candidate-a", "1")?;
    ensure!(tick(&mut db)? == 0, "unmatched seeds and a duplicate candidate cannot complete the comparison");
    let candidate_b = record_measurement(&mut db, &dir, "candidate-b", "1")?;
    ensure!(tick(&mut db)? == 1, "one wake after the second distinct matched candidate");
    record_measurement(&mut db, &dir, "candidate-b", "1")?;
    ensure!(tick(&mut db)? == 0, "duplicate scoring keeps the established review");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{candidate_b}")]);
    let (wake_seq, payload): (i64, String) = db.query_row(
        "SELECT a.wake,e.payload FROM advice a JOIN events e ON e.run=a.run AND e.seq=a.wake WHERE a.run=?",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let wake: serde_json::Value = serde_json::from_str(&payload)?;
    ensure!(wake["role"] == "advisor", "the grade subscriber owns the review");
    let observations = wake["measurements"]["observations"].as_array().context("comparison observations")?;
    ensure!(observations.iter().any(|row| row["seq"] == candidate_a));
    ensure!(observations.iter().any(|row| row["seq"] == candidate_b));
    let tx = db.transaction()?;
    let (prompt, _) = super::wake_delivery(
        &tx, RUN, &format!("wake-{candidate_b}"), "advisor", wake_seq, &rev(&tx)?, &payload, "",
    )?;
    ensure!(prompt.contains(&json!({
        "source":"native-experiment", "seq":candidate_b, "record":measurement_job("candidate-b","1").0
    }).to_string()));
    ensure!(prompt.contains("aggregate-only") && prompt.contains("rejection criterion"));
    ensure!(prompt.contains("promotion") && prompt.contains("held-out evidence"));
    ensure!(prompt.contains(&measurement_job("candidate-a", "1").0));
    ensure!(prompt.contains(&measurement_job("candidate-b", "1").0));
    drop(tx);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Replay the exact grade trigger at delivery, after the ticker has queued the
/// advice input and before claiming it. A result reread does not exercise this path.
#[test]
fn duplicate_measurement_wake_delivers_once_after_three_candidates() -> Result<()> {
    if in_child("advice::delivery_tests::duplicate_measurement_wake_delivers_once_after_three_candidates")? {
        return Ok(());
    }
    let dir = dir("duplicate-measurement-wake")?;
    let mut db = started(&dir)?;
    record_measurement(&mut db, &dir, "baseline", "1")?;
    record_measurement(&mut db, &dir, "candidate-a", "1")?;
    let trigger = record_measurement(&mut db, &dir, "candidate-b", "1")?;
    let third = record_measurement(&mut db, &dir, "candidate-c", "1")?;
    ensure!(trigger < third);
    ensure!(tick(&mut db)? == 1, "one comparison is ready after three candidates");

    let id = format!("wake-{trigger}");
    let (wake, key, condition): (i64, String, String) = db.query_row(
        "SELECT a.wake, d.wake_key, d.condition
         FROM advice a JOIN wake_deliveries d ON a.run=d.run AND a.grade=d.trigger_seq
         WHERE a.run=?1 AND a.grade=?2 AND d.role=?3 AND d.disposition='queued'",
        params![RUN, trigger, ADVICE_ROLE],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    ensure!(queued_inputs(&db)? == vec![id.clone()]);
    {
        let tx = db.transaction()?;
        let before = latest(&tx)?;
        ensure!(delivery::fire(&tx, RUN, &key, trigger)? == wake);
        ensure!(latest(&tx)? == before, "a duplicate delivery must append no event");
        tx.commit()?;
    }
    ensure!(queued_inputs(&db)? == vec![id.clone()], "replay added a second input");

    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(id));
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 1);
    ensure!(tick(&mut db)? == 0, "the claimed wake must stay consumed");
    ensure!(queued_inputs(&db)?.is_empty());
    let ledger: i64 = db.query_row(
        "SELECT count(*) FROM wake_deliveries
         WHERE run=?1 AND role=?2 AND condition=?3 AND trigger_seq=?4
           AND wake_key=?5 AND wake_seq=?6",
        params![RUN, ADVICE_ROLE, condition, trigger, key, wake],
        |row| row.get(0),
    )?;
    ensure!(ledger == 1, "claimed delivery must retain its exact trigger identity");
    for kind in ["wake.scheduled", "advice.claimed", "wake.fired"] {
        let facts: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
            params![RUN, kind],
            |row| row.get(0),
        )?;
        ensure!(facts == 1, "expected one {kind}, found {facts}");
    }
    let grades: i64 = db.query_row(
        "SELECT count(*) FROM native_domain_events WHERE run=?1 AND kind=?2",
        params![RUN, native::MEASUREMENT_GRADE],
        |row| row.get(0),
    )?;
    ensure!(grades == 4, "the baseline and three candidate grades must stay unchanged");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guards: coalescing (a second grade of one comparison supersedes the first's
/// row and settles its already-queued input in the same transaction: removing
/// `delivery::cancelled` leaves two queued inputs) and the 150 ms window (a claim
/// inside it holds: removing the `Hold` arm dispatches at once).
#[test]
fn same_comparison_twice_is_one_turn_and_one_superseded_fact() -> Result<()> {
    if in_child("advice::delivery_tests::same_comparison_twice_is_one_turn_and_one_superseded_fact")? {
        return Ok(());
    }
    let dir = dir("same")?;
    let mut db = started(&dir)?;
    let first = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1, "the first grade's wake fires");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{first}")]);
    window_open(&db)?;
    ensure!(claim(&mut db)?.is_none(), "a claim inside the window must hold");
    ensure!(delivery::window_deadline(&db)?.is_some(), "the window arms a deadline");
    let second = paired_grade(&mut db, "c")?;
    ensure!(queued_inputs(&db)?.is_empty(), "the superseded input stays queued");
    ensure!(
        count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.superseded'")? == 1,
        "one superseded fact"
    );
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(format!("wake-{second}")));
    ensure!(claim(&mut db)?.is_none(), "one comparison, one turn");
    ensure!(advice_turns(&db)? == 1);
    ensure!(
        count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'")? == 1,
        "the advice turn's claim journals the one wake.fired"
    );
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard: the comparison key separates candidates (keying on less makes the
/// second grade supersede the first, leaving one input).
#[test]
fn two_comparisons_are_two_turns() -> Result<()> {
    if in_child("advice::delivery_tests::two_comparisons_are_two_turns")? {
        return Ok(());
    }
    let dir = dir("two")?;
    let mut db = started(&dir)?;
    let first = paired_grade(&mut db, "c")?;
    let second = paired_grade(&mut db, "d")?;
    ensure!(tick(&mut db)? == 2);
    ensure!(queued_inputs(&db)? == vec![format!("wake-{first}"), format!("wake-{second}")]);
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(format!("wake-{first}")));
    // The side role is busy with the first turn; settle it so the second may start.
    db.execute("UPDATE jobs SET phase='completed' WHERE run=?1 AND id=?2", params![RUN, format!("wake-{first}")])?;
    ensure!(claim(&mut db)? == Some(format!("wake-{second}")));
    ensure!(advice_turns(&db)? == 2);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (decision H): `grade.recorded` fires for a hillclimb grade, and a
/// hillclimb row skips the coalescing window (no sleep before the claim).
#[test]
fn hillclimb_grade_is_one_turn() -> Result<()> {
    if in_child("advice::delivery_tests::hillclimb_grade_is_one_turn")? {
        return Ok(());
    }
    let dir = dir("hillclimb")?;
    let mut db = started(&dir)?;
    let grade = hillclimb_grade(&mut db)?;
    ensure!(tick(&mut db)? == 1, "a hillclimb grade fires its advice wake");
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")));
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 1);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guards: a restart after the fire pauses the row as today (`recover`), the
/// paused row's input is held, not settled (removing the pending `Hold` settles
/// it and `resume` delivers nothing), and `resume` delivers it exactly once.
#[test]
fn restart_after_a_fire_delivers_once_after_resume() -> Result<()> {
    if in_child("advice::delivery_tests::restart_after_a_fire_delivers_once_after_resume")? {
        return Ok(());
    }
    let dir = dir("after")?;
    let grade = {
        let mut db = started(&dir)?;
        let grade = paired_grade(&mut db, "c")?;
        ensure!(tick(&mut db)? == 1);
        grade
    };
    let mut db = open(&dir)?;
    super::recover(&mut db)?;
    ensure!(tick(&mut db)? == 0, "a fired wake fired again after restart");
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)?.is_none(), "a paused row's input must hold");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{grade}")], "held, not settled");
    super::resume(&mut db, RUN)?;
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")));
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 1);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (decision 4): `recover` leaves a row with a live wake Ready (removing the
/// `wake_live` skip pauses it and the claim below holds).
#[test]
fn restart_before_a_fire_delivers_once() -> Result<()> {
    if in_child("advice::delivery_tests::restart_before_a_fire_delivers_once")? {
        return Ok(());
    }
    let dir = dir("before")?;
    let grade = {
        let mut db = started(&dir)?;
        paired_grade(&mut db, "c")?
    };
    let mut db = open(&dir)?;
    super::recover(&mut db)?;
    ensure!(
        count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='advice.paused'")? == 0,
        "a row with a live wake was paused"
    );
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")));
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 1);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (decision 5): a fired advice-keyed wake with no ready row is dropped with
/// a typed `no_ready_row` disposition and queues nothing.
#[test]
fn fired_wake_without_a_ready_row_is_dropped() -> Result<()> {
    if in_child("advice::delivery_tests::fired_wake_without_a_ready_row_is_dropped")? {
        return Ok(());
    }
    let dir = dir("dropped")?;
    let mut db = started(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    db.execute("UPDATE advice SET state='completed' WHERE run=?", [RUN])?;
    ensure!(tick(&mut db)? == 1);
    let reason: String = db
        .query_row(
            "SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='wake.superseded'",
            [RUN],
            |r| r.get(0),
        )
        .context("no_ready_row disposition")?;
    ensure!(reason == "no_ready_row", "{reason}");
    ensure!(queued_inputs(&db)?.is_empty(), "a turn was queued for grade {grade}");
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 0);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guards (the coordinator's decision 2 replacement and trap 2): a provider pause
/// is not skipped for an advice input; `reserve` refuses it and the row is blocked
/// with its Block fact while the input stays queued (removing the `blocked` arm
/// returns `Err` or settles it). `resume` reschedules the row's wake, and the same
/// input delivers exactly once (matching the input by cause instead of by id makes
/// it `Ordinary`, and the claim fails with `wake_reservation_matches`).
#[test]
fn blocked_row_keeps_its_input_and_resume_delivers_once() -> Result<()> {
    if in_child("advice::delivery_tests::blocked_row_keeps_its_input_and_resume_delivers_once")? {
        return Ok(());
    }
    let dir = dir("blocked")?;
    let mut db = started(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    db.execute("INSERT INTO provider_pauses VALUES(?1,'inkling-2-mini',1)", [RUN])?;
    ensure!(
        matches!(crate::input_queue::claim(&mut db)?, Some(Claim::Retry { .. })),
        "a paused provider blocks the advice row"
    );
    let reason: String = db.query_row(
        "SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='wake.blocked'",
        [RUN],
        |r| r.get(0),
    )?;
    ensure!(reason.contains("provider_paused"), "{reason}");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{grade}")], "the input stays queued");
    ensure!(claim(&mut db)?.is_none(), "a blocked row's input holds");
    db.execute("DELETE FROM provider_pauses WHERE run=?", [RUN])?;
    ensure!(super::resume(&mut db, RUN)?.resumed == 1);
    // The rescheduled wake opens a fresh coalescing window, as before.
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")));
    ensure!(claim(&mut db)?.is_none());
    ensure!(advice_turns(&db)? == 1);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// A review whose account is signed out is not blocked: the sign-in starts it, once, without a resume.
#[test]
fn a_review_waits_for_its_account_and_the_sign_in_delivers_it_once() -> Result<()> {
    if in_child("advice::delivery_tests::a_review_waits_for_its_account_and_the_sign_in_delivers_it_once")? {
        return Ok(());
    }
    use crate::accounts::{Gate, Standing, settle};
    let dir = dir("signed-out")?;
    let mut db = started(&dir)?;
    let grade = fired_grade(&mut db)?;
    ensure!(settle(&mut db, &Standing::without(true, &["inkling-2-mini"]))? == Gate::Held { claim: true });
    ensure!(claim(&mut db)?.is_none(), "a review started without its account");
    ensure!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.blocked'")? == 0);
    ensure!(settle(&mut db, &Standing::everywhere())? == Gate::Open);
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")));
    ensure!(claim(&mut db)?.is_none());
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// A ticked paired grade whose window has passed: its advice input is claimable.
fn fired_grade(db: &mut Connection) -> Result<i64> {
    let grade = paired_grade(db, "c")?;
    ensure!(tick(db)? == 1, "the grade's wake fires");
    std::thread::sleep(WINDOW);
    Ok(grade)
}

fn blocked_reason(db: &Connection) -> Result<String> {
    Ok(db.query_row(
        "SELECT json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='wake.blocked'",
        [RUN],
        |r| r.get(0),
    )?)
}

/// Guard (Block arm): a non-dispatch reservation blocks the row with its Block fact and
/// keeps the input queued. A stale profile revision is the non-dispatch here,
/// so no provider pause is involved (removing the `blocked` arm dispatches or errs).
#[test]
fn superseded_profile_blocks_the_row_and_keeps_its_input() -> Result<()> {
    if in_child("advice::delivery_tests::superseded_profile_blocks_the_row_and_keeps_its_input")? {
        return Ok(());
    }
    let dir = dir("block")?;
    let mut db = started(&dir)?;
    let grade = fired_grade(&mut db)?;
    // The row's revision is no longer the active profile's (a reconfigure cancels ready
    // rows itself, so the stale revision is planted directly).
    db.execute("UPDATE advice SET revision='superseded-rev' WHERE run=?", [RUN])?;
    ensure!(
        matches!(crate::input_queue::claim(&mut db)?, Some(Claim::Retry { .. })),
        "a superseded profile blocks the advice row"
    );
    let reason = blocked_reason(&db)?;
    ensure!(reason == "profile_superseded", "{reason}");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{grade}")], "the input stays queued");
    ensure!(advice_turns(&db)? == 0);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (Settle arm): an input whose advice row has finished is settled as not
/// delivered, never left queued (folding `Settle` into `Hold` keeps it queued).
#[test]
fn finished_row_settles_its_queued_input() -> Result<()> {
    if in_child("advice::delivery_tests::finished_row_settles_its_queued_input")? {
        return Ok(());
    }
    let dir = dir("settle")?;
    let mut db = started(&dir)?;
    fired_grade(&mut db)?;
    db.execute("UPDATE advice SET state='completed' WHERE run=?", [RUN])?;
    ensure!(claim(&mut db)?.is_none());
    ensure!(queued_inputs(&db)?.is_empty(), "a finished row's input was left queued");
    ensure!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='input.not_delivered'")? == 1);
    ensure!(advice_turns(&db)? == 0);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (provider-pause bypass): an advice input is not skipped by the queue's
/// provider-pause check; it reaches `reserve`, whose `provider_paused` refusal blocks
/// the row (adding the queue's pause skip to the `Deliver` arm returns `None` instead).
#[test]
fn provider_pause_blocks_the_advice_row_instead_of_skipping_it() -> Result<()> {
    if in_child("advice::delivery_tests::provider_pause_blocks_the_advice_row_instead_of_skipping_it")? {
        return Ok(());
    }
    let dir = dir("pause")?;
    let mut db = started(&dir)?;
    fired_grade(&mut db)?;
    db.execute("INSERT INTO provider_pauses VALUES(?1,'inkling-2-mini',1)", [RUN])?;
    ensure!(
        matches!(crate::input_queue::claim(&mut db)?, Some(Claim::Retry { .. })),
        "a paused provider must block the advice row, not skip its input"
    );
    let reason = blocked_reason(&db)?;
    ensure!(reason.contains("provider_paused"), "{reason}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (re-arm by comparison key, moved): advice wakes are not re-armed when their
/// turn settles (the wake stays fired; no `no_ready_row` drop follows); the next grade
/// of the comparison makes the same keyed wake Live again and delivers (registering
/// without resetting a fired wake's state leaves it fired and delivers nothing).
#[test]
fn next_grade_of_a_comparison_rearms_its_settled_wake() -> Result<()> {
    if in_child("advice::delivery_tests::next_grade_of_a_comparison_rearms_its_settled_wake")? {
        return Ok(());
    }
    let dir = dir("rearm")?;
    let mut db = started(&dir)?;
    let first = fired_grade(&mut db)?;
    ensure!(claim(&mut db)? == Some(format!("wake-{first}")));
    db.execute("UPDATE jobs SET phase='completed' WHERE run=?1 AND id=?2", params![RUN, format!("wake-{first}")])?;
    db.execute("UPDATE turns SET result='{}' WHERE run=?1 AND id=?2", params![RUN, format!("wake-{first}")])?;
    ensure!(tick(&mut db)? == 0, "a settled advice wake fired again");
    ensure!(count(&db, "SELECT count(*) FROM wakes WHERE run=? AND key LIKE 'advice:%' AND state='fired'")? == 1, "the wake stays fired");
    let second = paired_grade(&mut db, "c")?;
    ensure!(count(&db, "SELECT count(*) FROM wakes WHERE run=? AND key LIKE 'advice:%'")? == 1, "one keyed wake per comparison");
    ensure!(tick(&mut db)? == 1, "the next grade re-arms the comparison's wake");
    std::thread::sleep(WINDOW);
    ensure!(claim(&mut db)? == Some(format!("wake-{second}")));
    ensure!(advice_turns(&db)? == 2);
    ensure!(
        count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='wake.superseded'")? == 0,
        "no dropped advice wake"
    );
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard: `schedule_wake` refuses a key in the reserved advice namespace, typed, before
/// any role check (removing the check admits it or refuses it as `wake_role_unknown`).
#[test]
fn schedule_wake_refuses_the_reserved_advice_prefix() -> Result<()> {
    let dir = dir("reserved")?;
    let mut db = started(&dir)?;
    let tx = db.transaction()?;
    let key = format!("advice:{}", json!(["rev", 1]));
    ensure!(crate::advice::is_comparison_key(&key), "the test key is in the advice namespace");
    let refused = crate::wakes::schedule::refusal(&tx, RUN, "core", &key)?;
    ensure!(
        refused == Some(crate::domain_refusal::DomainRefusalCode::WakeKeyReserved),
        "{refused:?}"
    );
    ensure!(crate::wakes::schedule::refusal(&tx, RUN, "core", "advice-digest")?.is_none(), "only the prefix is reserved");
    drop(tx);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guard (roles.rs worker limit from `[temper.limits]`): a workspace `worker_slots = 2`
/// leaves non-core roles one slot, so with one running worker the advice reservation is
/// refused for capacity and nothing is claimed (the hard-coded 7 admits it).
#[test]
fn workspace_worker_slots_limit_non_core_reservations() -> Result<()> {
    if in_child("advice::delivery_tests::workspace_worker_slots_limit_non_core_reservations")? {
        return Ok(());
    }
    let dir = dir("slots")?;
    let mut db = started(&dir)?;
    crate::temper_config::write_workspace_override(
        &dir,
        "worker_slots = 8               # concurrent turns across all roles      (enforced: input_queue.rs)\ncore_reserved_slots = 1        # always kept free for core              (enforced: input_queue.rs)\nmonitor_reserved_slots = 1",
        "worker_slots = 3               # concurrent turns across all roles      (enforced: input_queue.rs)\ncore_reserved_slots = 1        # always kept free for core              (enforced: input_queue.rs)\nmonitor_reserved_slots = 1",
    )?;
    let grade = fired_grade(&mut db)?;
    db.execute("INSERT INTO jobs VALUES(?1,'busy-worker',1,'rev','p','running')", [RUN])?;
    ensure!(claim(&mut db)?.is_none(), "a full worker pool must refuse the advice turn");
    ensure!(queued_inputs(&db)? == vec![format!("wake-{grade}")], "the input waits for a slot");
    db.execute("DELETE FROM jobs WHERE run=?1 AND id='busy-worker'", [RUN])?;
    ensure!(claim(&mut db)? == Some(format!("wake-{grade}")), "a free slot delivers");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guards (SYN-6469): a profile agent's advice turn is never asked for the legacy
/// decision JSON (appending `PROMPT` for every role in `wake_delivery` fails the
/// context check), and if it still answers in that shape (the live trial's reply,
/// `visual` an object) the row fails with the typed `advice_decision_unrouted`
/// fault, never a silent Done (restoring the prose-is-Done fallback fails it).
/// The legacy shape delivers nothing on the agent path: no inbox, no steering.
#[test]
fn agent_advice_turn_gets_no_json_prompt_and_a_legacy_reply_is_a_typed_fault() -> Result<()> {
    if in_child(
        "advice::delivery_tests::agent_advice_turn_gets_no_json_prompt_and_a_legacy_reply_is_a_typed_fault",
    )? {
        return Ok(());
    }
    let dir = dir("unrouted")?;
    let mut db = started_without_finish_review(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    let id = format!("wake-{grade}");
    ensure!(claim(&mut db)? == Some(id.clone()));
    let asked = count(
        &db,
        "SELECT count(*) FROM blobs b JOIN run_blobs r USING(sha256) \
         WHERE r.run=? AND instr(CAST(b.body AS TEXT), 'Return only JSON')>0",
    )?;
    ensure!(asked == 0, "the profile Advisor's turn context asks for the legacy decision JSON");

    let reply = json!({"messages":[{"text": super::agent_reply::TRIAL_REPLY}]});
    let tx = db.transaction()?;
    let seq = latest(&tx)?;
    super::settle(&tx, RUN, &id, seq, &reply)?;
    tx.commit()?;
    let (state, reason, detail): (String, Option<String>, Option<String>) = db.query_row(
        "SELECT json_extract(payload,'$.state'),json_extract(payload,'$.reason'),json_extract(payload,'$.detail') \
         FROM events WHERE run=? AND kind='advice.completed'",
        [RUN],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    ensure!(
        state == "failed" && reason.as_deref() == Some("advice_decision_unrouted"),
        "a legacy-shaped agent reply must fail typed, got state={state} reason={reason:?}"
    );
    ensure!(
        detail.as_deref().is_some_and(|d| d.contains("steer: present") && d.contains("notify: false")),
        "fault names the dropped steer and the sent notify value: {detail:?}"
    );
    ensure!(count(&db, "SELECT count(*) FROM inbox WHERE run=?")? == 0, "no inbox row");
    ensure!(count(&db, "SELECT count(*) FROM steering WHERE run=?")? == 0, "no steering row");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// The agent path's other arm: prose completes the row as Done.
#[test]
fn agent_advice_prose_reply_completes_the_row() -> Result<()> {
    if in_child("advice::delivery_tests::agent_advice_prose_reply_completes_the_row")? {
        return Ok(());
    }
    let dir = dir("prose")?;
    let mut db = started_without_finish_review(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    let id = format!("wake-{grade}");
    ensure!(claim(&mut db)? == Some(id.clone()));
    let reply = json!({"messages":[{"text":"Queued: don't promote; add held-out worlds."}]});
    let tx = db.transaction()?;
    let seq = latest(&tx)?;
    super::settle(&tx, RUN, &id, seq, &reply)?;
    tx.commit()?;
    let state: String = db.query_row(
        "SELECT json_extract(payload,'$.state') FROM events WHERE run=? AND kind='advice.completed'",
        [RUN],
        |r| r.get(0),
    )?;
    ensure!(state == "done", "prose completes the row, got {state}");
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

/// Guards (SYN-6624): with `finish_review` granted in the default advisor profile, ending a grade
/// review in prose without calling `finish_review` settles as `advisor_review_incomplete`.
#[test]
fn agent_advice_prose_reply_with_finish_review_is_incomplete() -> Result<()> {
    if in_child("advice::delivery_tests::agent_advice_prose_reply_with_finish_review_is_incomplete")? {
        return Ok(());
    }
    let dir = dir("prose-incomplete")?;
    let mut db = started(&dir)?;
    let grade = paired_grade(&mut db, "c")?;
    ensure!(tick(&mut db)? == 1);
    std::thread::sleep(WINDOW);
    let id = format!("wake-{grade}");
    ensure!(claim(&mut db)? == Some(id.clone()));
    let reply = json!({"messages":[{"text":"Queued: don't promote; add held-out worlds."}]});
    let tx = db.transaction()?;
    let seq = latest(&tx)?;
    super::settle(&tx, RUN, &id, seq, &reply)?;
    tx.commit()?;
    let (state, reason): (String, Option<String>) = db.query_row(
        "SELECT json_extract(payload,'$.state'),json_extract(payload,'$.reason') FROM events WHERE run=? AND kind='advice.completed'",
        [RUN],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    ensure!(
        state == "failed" && reason.as_deref() == Some("advisor_review_incomplete"),
        "expected advisor_review_incomplete, got state={state} reason={reason:?}"
    );
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn recurring_plateaus_require_new_candidates_and_stop_at_four_reviews() -> Result<()> {
    let dir = dir("plateaus")?;
    let mut db = started(&dir)?;
    record_measurement(&mut db,&dir,"baseline","1")?;
    for i in 1..=51 {
        record_measurement(&mut db,&dir,&format!("candidate-{i}"),"1")?;
        let count: usize = db.query_row("SELECT count(*) FROM advice WHERE run=?",[RUN],|r|r.get(0))?;
        let expected = if i < 2 { 0 } else { (1+(i-2)/12).min(4) };
        assert_eq!(count,expected,"candidate {i}");
        db.execute("UPDATE advice SET state='done' WHERE run=?",[RUN])?;
    }
    drop(db);
    std::fs::remove_dir_all(dir)?;
    Ok(())
}
