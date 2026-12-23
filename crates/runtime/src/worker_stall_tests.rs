use super::*;
use crate::{fault::Stage, turn_live::LiveRetryStatus};
use serde_json::{Value, json};
use std::path::PathBuf;

const RUN: &str = "stall-run";
const TURN: &str = "worker-turn";
const START_MS: i64 = 1_800_000_000_000;
const LIMIT_MS: i64 = LIMIT.as_secs() as i64 * 1_000;

struct Fixture {
    dir: PathBuf,
    db: Connection,
    reservation: i64,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.dir));
    }
}

fn fixture(role: &str) -> Result<Fixture> {
    let dir = std::env::temp_dir().join(format!(
        "worker-stall-{role}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let mut fixture = Fixture { dir, db, reservation: 0 };
    fixture.reservation = fixture.fact("turn.reserved", ActorRef::Engine, json!({"id": TURN, "role": role}), START_MS)?;
    fixture.db.execute("INSERT INTO turns VALUES(?,?,?,?,NULL)", params![RUN, TURN, role, fixture.reservation])?;
    fixture.db.execute(
        "INSERT INTO jobs VALUES(?,?,?,NULL,'inkling-2-mini',?)",
        params![RUN, TURN, fixture.reservation, JobPhase::Running.as_str()],
    )?;
    Ok(fixture)
}

impl Fixture {
    /// A fact of the worker's turn, written at `at_ms`.
    fn fact(&mut self, kind: &str, actor: ActorRef<'_>, payload: Value, at_ms: i64) -> Result<i64> {
        let tx = self.db.transaction()?;
        let cause = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
        let seq = append_explicit(&tx, RUN, kind, cause, payload, FactMetadata {
            actor, cause: CauseRef::Turn(TURN), subject: SubjectId::Turn(TURN), turn: Some(TURN), kind_version: 1,
        })?;
        tx.execute(
            "UPDATE event_time SET at=strftime('%Y-%m-%dT%H:%M:%fZ',?3/1000.0,'unixepoch') WHERE run=?1 AND seq=?2",
            params![RUN, seq, at_ms],
        )?;
        tx.commit()?;
        Ok(seq)
    }

    fn check(&mut self, quiet: Option<Quiet>, observed_ms: i64) -> Result<bool> {
        let tx = self.db.transaction()?;
        let stalled = check(&tx, &Suspect { run: RUN.into(), turn: TURN.into(), quiet }, observed_ms)?;
        tx.commit()?;
        Ok(stalled)
    }

    fn facts(&self, kind: &str) -> Result<Vec<Value>> {
        let payloads = self
            .db
            .prepare("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq")?
            .query_map([RUN, kind], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        payloads.iter().map(|payload| Ok(serde_json::from_str(payload)?)).collect()
    }

    fn phase(&self, phase: JobPhase) -> Result<()> {
        self.db.execute("UPDATE jobs SET phase=? WHERE run=? AND id=?", params![phase.as_str(), RUN, TURN])?;
        Ok(())
    }

    fn step(&self, state: StepState) -> Result<()> {
        self.db.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
             VALUES(?,?,0,'digest','key',?,?)",
            params![RUN, TURN, state.as_str(), self.reservation],
        )?;
        Ok(())
    }
}

fn quiet(silent_ms: i64, output: bool, retry: Option<LiveRetryStatus>) -> Result<Option<Quiet>> {
    Ok(Some(Quiet {
        run: RUN.into(),
        turn: TURN.into(),
        silent: Duration::from_millis(u64::try_from(silent_ms)?),
        output,
        retry,
    }))
}

#[test]
fn a_silent_model_step_stalls_once_and_ends_with_the_next_fact() -> Result<()> {
    let mut run = fixture("reviewer-1")?;
    run.step(StepState::Requested)?;
    let sent = run.fact("step.requested", ActorRef::Engine, json!({"step": 0}), START_MS + 1_000)?;
    let just_before = START_MS + 1_000 + LIMIT_MS - 1;
    assert!(!run.check(quiet(LIMIT_MS + 1, false, None)?, just_before)?);
    assert!(run.facts(STALLED)?.is_empty());

    let late = START_MS + 1_000 + LIMIT_MS;
    assert!(run.check(quiet(LIMIT_MS + 1_000, false, None)?, late)?);
    // Later passes see the same silence and write nothing.
    assert!(run.check(quiet(LIMIT_MS + 11_000, false, None)?, late + 10_000)?);
    assert_eq!(
        run.facts(STALLED)?,
        [json!({
            "role": "reviewer-1", "silent_ms": LIMIT_MS,
            "last_sign": {"kind": "fact", "fact": "step.requested", "seq": sent},
            "reason": {"kind": "model_silent", "step": 0},
        })]
    );

    run.fact("step.answered", ActorRef::Engine, json!({"step": 0}), late + 12_000)?;
    assert!(!run.check(quiet(LIMIT_MS + 21_000, false, None)?, late + 20_000)?);
    assert!(!run.check(quiet(LIMIT_MS + 31_000, false, None)?, late + 30_000)?);
    let resumed = run.facts(RESUMED)?;
    assert_eq!((resumed.len(), &resumed[0]["role"]), (1, &json!("reviewer-1")));
    let turn: String = run.db.query_row(
        "SELECT f.turn FROM fact_metadata f JOIN events e USING(run,seq) WHERE e.kind=?", [STALLED], |row| row.get(0),
    )?;
    assert_eq!(turn, TURN, "the event does not name the turn that Stop needs");
    // A second silence is a second event.
    let again = late + 12_000 + LIMIT_MS;
    assert!(run.check(quiet(2 * LIMIT_MS, false, None)?, again)?);
    assert_eq!(run.facts(STALLED)?.len(), 2);
    Ok(())
}

#[test]
fn an_open_tool_call_is_never_a_stall() -> Result<()> {
    let mut run = fixture("reviewer-1")?;
    let hours = START_MS + 40 * LIMIT_MS;
    run.step(StepState::Answered)?;
    run.db.execute(
        "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state)
         VALUES(?,?,0,0,'c1','run_command','{}',?)",
        params![RUN, TURN, CallState::Pending.as_str()],
    )?;
    assert!(!run.check(quiet(40 * LIMIT_MS, false, None)?, hours)?);
    assert!(run.facts(STALLED)?.is_empty(), "a long healthy call was reported as a stall");
    // The same silence with the call settled is one.
    run.db.execute("UPDATE turn_step_calls SET state=?", [CallState::Settled.as_str()])?;
    assert!(run.check(quiet(40 * LIMIT_MS, false, None)?, hours)?);
    assert_eq!(run.facts(STALLED)?[0]["reason"], json!({"kind": "unknown"}));
    Ok(())
}

#[test]
fn output_is_a_sign_of_life_and_a_retry_is_the_reason() -> Result<()> {
    let mut run = fixture("manager")?;
    let late = START_MS + 3 * LIMIT_MS;
    assert!(!run.check(quiet(5_000, true, None)?, late)?, "a streaming worker was reported as a stall");
    let retry = LiveRetryStatus {
        state: None, cause: "provider said: secret text".into(), code: FaultCode::ServerOverloaded,
        stage: Stage::Provider, status: Some(529), attempt: Some(4), limit: None,
        retry_after_seconds: None, retry_at: None,
    };
    assert!(run.check(quiet(LIMIT_MS, true, Some(retry))?, late)?);
    let stalled = run.facts(STALLED)?.remove(0);
    assert_eq!(stalled["last_sign"], json!({"kind": "output"}));
    assert_eq!(stalled["reason"], json!({"kind": "provider_retry", "code": "server_overloaded", "label": "Provider overloaded", "status": 529}));
    assert!(!stalled.to_string().contains("secret text"), "the provider's own words are in the fact");
    Ok(())
}

#[test]
fn the_owners_steer_is_no_sign_of_the_worker() -> Result<()> {
    let mut run = fixture("reviewer-1")?;
    run.fact("input.steered", ActorRef::Owner, json!({}), START_MS + LIMIT_MS - 1)?;
    assert!(run.check(quiet(LIMIT_MS, false, None)?, START_MS + LIMIT_MS)?);
    Ok(())
}

#[test]
fn a_computer_that_slept_does_not_stall_its_workers() -> Result<()> {
    let mut run = fixture("reviewer-1")?;
    // The wall clock moved an hour while this process's clock moved five seconds.
    assert!(!run.check(quiet(5_000, false, None)?, START_MS + 3_600_000)?);
    assert!(run.facts(STALLED)?.is_empty());
    Ok(())
}

#[test]
fn only_a_running_worker_stalls() -> Result<()> {
    let late = START_MS + 2 * LIMIT_MS;
    let mut core = fixture(CORE)?;
    assert!(!core.check(quiet(2 * LIMIT_MS, false, None)?, late)?);
    assert!(core.facts(STALLED)?.is_empty());

    let mut run = fixture("reviewer-1")?;
    assert!(run.check(quiet(2 * LIMIT_MS, false, None)?, late)?);
    // Waiting for the owner ends the stall; the end of the turn needs no second event.
    run.phase(JobPhase::AwaitingApproval)?;
    assert!(!run.check(None, late)?);
    assert_eq!(run.facts(RESUMED)?.len(), 1);

    let mut run = fixture("reviewer-1")?;
    assert!(run.check(quiet(2 * LIMIT_MS, false, None)?, late)?);
    run.phase(JobPhase::Complete)?;
    assert!(!run.check(None, late)?);
    assert!(run.facts(RESUMED)?.is_empty());
    Ok(())
}

#[test]
fn a_pass_looks_at_long_silences_and_at_what_it_reported() -> Result<()> {
    let row = |turn: &str, silent: Duration| Quiet {
        run: RUN.into(), turn: turn.into(), silent, output: false, retry: None,
    };
    let told = BTreeSet::from([(RUN.to_owned(), "told".to_owned()), (RUN.to_owned(), "gone".to_owned())]);
    let rows = vec![row("busy", Duration::ZERO), row("told", Duration::ZERO), row("silent", LIMIT)];
    let found: Vec<(String, bool)> =
        suspects(rows, &told).into_iter().map(|suspect| (suspect.turn, suspect.quiet.is_some())).collect();
    assert_eq!(found, [("told".to_owned(), true), ("silent".to_owned(), true), ("gone".to_owned(), false)]);
    Ok(())
}

#[test]
fn a_worker_that_cannot_be_judged_hides_no_other_stall() -> Result<()> {
    let late = START_MS + 2 * LIMIT_MS;
    let mut run = fixture("reviewer-1")?;
    run.db.execute(
        "INSERT INTO turns VALUES(?1,'bad-turn','reviewer-2',?2,NULL)",
        params![RUN, run.reservation],
    )?;
    run.db.execute(
        "INSERT INTO jobs VALUES(?1,'bad-turn',?2,NULL,'inkling-2-mini','teleported')",
        params![RUN, run.reservation],
    )?;
    let suspects = ["bad-turn", TURN].map(|turn| -> Result<Suspect> {
        let quiet = quiet(2 * LIMIT_MS, false, None)?.map(|quiet| Quiet { turn: turn.into(), ..quiet });
        Ok(Suspect { run: RUN.into(), turn: turn.into(), quiet })
    });
    let suspects = suspects.into_iter().collect::<Result<Vec<_>>>()?;
    for _ in 0..2 {
        let tx = run.db.transaction()?;
        assert_eq!(check_each(&tx, &suspects, late)?, BTreeSet::from([(RUN.to_owned(), TURN.to_owned())]));
        tx.commit()?;
    }
    assert_eq!(run.facts(STALLED)?.len(), 1);
    assert_eq!(run.facts(set_aside::SET_ASIDE)?.len(), 1);
    Ok(())
}

/// The stall as the state view shows it at the head of the journal. The key is there with and without one.
fn shown(run: &Fixture) -> Result<Value> {
    let head = run.db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |row| row.get(0))?;
    let (rows, _) = crate::state_view::agent_snapshot(&run.db, RUN, head)?;
    let rows = serde_json::to_value(rows)?;
    let row = rows.as_array().and_then(|rows| rows.iter().find(|row| row["turn"] == TURN));
    row.and_then(|row| row["progress"].get("stall")).cloned().context("the view has no stall field")
}

/// Events of Core, which push the worker's own out of a client's history page.
fn others(run: &mut Fixture, count: i64) -> Result<()> {
    let tx = run.db.transaction()?;
    for _ in 0..count {
        append_explicit(&tx, RUN, "step.requested", run.reservation, json!({"step": 0}), FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn("core-turn"), subject: SubjectId::Turn("core-turn"),
            turn: Some("core-turn"), kind_version: 1,
        })?;
    }
    tx.commit()?;
    Ok(())
}

fn stalled(role: &str) -> Result<Fixture> {
    let mut run = fixture(role)?;
    assert_eq!(shown(&run)?, Value::Null, "a worker that never stalled");
    run.step(StepState::Requested)?;
    assert!(run.check(quiet(LIMIT_MS, false, None)?, START_MS + LIMIT_MS)?);
    Ok(run)
}

#[test]
fn the_view_shows_a_stall_older_than_any_history_page_until_the_next_sign() -> Result<()> {
    for role in ["manager", "reviewer-1"] {
        let mut run = stalled(role)?;
        others(&mut run, 450)?;
        // What the owner does is no sign of the worker.
        run.fact("input.steered", ActorRef::Owner, json!({}), START_MS + LIMIT_MS + 1)?;
        let (seq, at): (i64, String) = run.db.query_row(
            "SELECT seq,at FROM events JOIN event_time USING(run,seq) WHERE kind=?", [STALLED],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        assert_eq!(shown(&run)?, json!({
            "stalled_seq": seq, "at": at, "silent_ms": LIMIT_MS,
            "last_sign": {"kind": "fact", "fact": "turn.reserved", "seq": run.reservation},
            "reason": {"kind": "model_silent", "step": 0},
        }), "{role}");

        run.fact("step.answered", ActorRef::Engine, json!({"step": 0}), START_MS + LIMIT_MS + 2)?;
        assert_eq!(shown(&run)?, Value::Null, "{role}: the next event of the worker");
        assert!(!run.check(quiet(0, false, None)?, START_MS + LIMIT_MS + 3)?);
        assert_eq!((run.facts(RESUMED)?.len(), shown(&run)?), (1, Value::Null));
    }
    Ok(())
}

#[test]
fn the_view_shows_no_stall_of_a_turn_that_ended_or_waits_for_the_owner() -> Result<()> {
    let run = stalled("reviewer-1")?;
    assert_ne!(shown(&run)?, Value::Null);
    for phase in [JobPhase::AwaitingApproval, JobPhase::Stopping, JobPhase::Complete, JobPhase::Cancelled] {
        run.phase(phase)?;
        assert_eq!(shown(&run)?, Value::Null, "{}", phase.as_str());
    }
    Ok(())
}

#[test]
fn a_restarted_runtime_shows_the_stall_and_its_end_without_agent_resumed() -> Result<()> {
    let mut run = stalled("reviewer-1")?;
    let before = shown(&run)?;
    run.db = Connection::open_in_memory()?; // closes the old process's journal
    run.db = crate::journal::open(&run.dir)?;
    assert_eq!((shown(&run)?, before["stalled_seq"].is_i64()), (before, true));
    // The new process never reported this worker, so it does not look at it again.
    run.fact("step.answered", ActorRef::Engine, json!({"step": 0}), START_MS + LIMIT_MS + 1)?;
    assert!(suspects(quiet(0, false, None)?.into_iter().collect(), &BTreeSet::new()).is_empty());
    assert_eq!((run.facts(RESUMED)?.len(), shown(&run)?), (0, Value::Null));
    Ok(())
}

#[test]
fn the_view_shows_a_providers_retry_with_its_label() -> Result<()> {
    let mut run = fixture("manager")?;
    let retry = LiveRetryStatus {
        state: None, cause: "provider said: secret text".into(), code: FaultCode::ServerOverloaded,
        stage: Stage::Provider, status: Some(529), attempt: Some(4), limit: None,
        retry_after_seconds: None, retry_at: None,
    };
    assert!(run.check(quiet(LIMIT_MS, true, Some(retry))?, START_MS + 3 * LIMIT_MS)?);
    let recorded = run.facts(STALLED)?.remove(0);
    let view = shown(&run)?;
    for field in ["silent_ms", "last_sign", "reason"] {
        assert_eq!(view[field], recorded[field], "{field}");
    }
    let mut later = recorded;
    later["reason"] = json!({"kind": "provider_retry", "code": "from_a_later_version", "label": "New"});
    run.fact(STALLED, ActorRef::Engine, later, START_MS + 4 * LIMIT_MS)?;
    assert_eq!(shown(&run)?["reason"], json!({"kind": "unknown"}));
    Ok(())
}

#[test]
fn the_views_read_starts_at_the_turns_newest_fact() -> Result<()> {
    let run = stalled("reviewer-1")?;
    let plan = run
        .db
        .prepare(&format!("EXPLAIN QUERY PLAN {SHOWN_STALL}"))?
        .query_map(params![RUN, TURN, i64::MAX, STALLED], |row| row.get::<_, String>(3))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    assert!(plan[0].starts_with("SEARCH f USING") && plan[0].contains("(run=? AND turn=? AND seq<?)"), "{plan:?}");
    assert!(!plan.iter().any(|step| step.starts_with("SCAN") || step.contains("TEMP B-TREE")), "{plan:?}");
    Ok(())
}
