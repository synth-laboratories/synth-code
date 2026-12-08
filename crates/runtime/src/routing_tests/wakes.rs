//! SYN-6423: the general wake journal fires deadlines and signals at injected,
//! driver-observed time; keys replace, run end clears, restarts fire exactly once.
use super::{initialize, request};
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::wakes::{self, Condition, Pass, SignalSource, Trigger};
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::json;

#[expect(
    clippy::disallowed_types,
    reason = "tests read tool replies and fixtures at the JSON wire boundary"
)]
type WireJson = serde_json::Value;

const RUN: &str = "routing";
const ROLE: &str = "watcher";

fn fixture(db: Connection) -> Result<Connection> {
    let mut db = initialize(db)?;
    request(&mut db, json!({"op":"start"}))?;
    Ok(db)
}

fn register(db: &mut Connection, key: &str, condition: &Condition) -> Result<()> {
    let tx = db.transaction()?;
    wakes::register(&tx, RUN, ROLE, key, condition)?;
    tx.commit()?;
    Ok(())
}

fn tick(db: &mut Connection, observed_ms: i64) -> Result<Pass> {
    let tx = db.transaction()?;
    let pass = wakes::tick(&tx, observed_ms)?;
    tx.commit()?;
    Ok(pass)
}

fn emit(db: &mut Connection, kind: &str, payload: WireJson) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let seq = append_explicit(
        &tx,
        RUN,
        kind,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake_test"),
            subject: SubjectId::Run(RUN),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(seq)
}

fn fired_facts(db: &Connection) -> Result<Vec<WireJson>> {
    let mut statement =
        db.prepare("SELECT payload FROM events WHERE run=? AND kind='wake.fired' ORDER BY seq")?;
    let rows = statement
        .query_map([RUN], |r| r.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    rows.iter().map(|raw| Ok(serde_json::from_str(raw)?)).collect()
}

#[test]
fn deadline_fires_at_observed_time_not_before() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "check", &Condition::Deadline { at_ms: 1_000 })?;
    let early = tick(&mut db, 999)?;
    assert!(early.fired.is_empty(), "a deadline fired before observed time reached it");
    assert_eq!(early.next_due_ms, Some(1_000));
    let due = tick(&mut db, 1_000)?;
    assert_eq!(due.fired.len(), 1);
    assert_eq!(due.fired[0].trigger, Trigger::Deadline { at_ms: 1_000 });
    assert_eq!(due.next_due_ms, None);
    assert_eq!(
        fired_facts(&db)?,
        vec![json!({"key":"check","role":ROLE,"observed_at":1_000,
                    "trigger":{"deadline":{"at_ms":1_000}}})]
    );
    Ok(())
}

#[test]
fn signal_matches_only_events_committed_after_registration() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    emit(&mut db, "source.registered", json!({"source":"before"}))?;
    register(&mut db, "sources", &Condition::Signal { source: SignalSource::SourceRegistered })?;
    assert!(tick(&mut db, 0)?.fired.is_empty(), "a pre-registration event matched");
    emit(&mut db, "panel.changed", json!({}))?;
    assert!(tick(&mut db, 1)?.fired.is_empty(), "an unrelated kind matched");
    let seq = emit(&mut db, "source.registered", json!({"source":"after"}))?;
    let pass = tick(&mut db, 2)?;
    assert_eq!(pass.fired.len(), 1);
    assert_eq!(
        pass.fired[0].trigger,
        Trigger::Signal { kind: "source.registered".into(), seq }
    );
    assert!(tick(&mut db, 3)?.fired.is_empty(), "a fired signal wake fired again");
    Ok(())
}

/// A built-in `native-*` registration (made lazily by a dialect's first native fact, e.g. a
/// playbook seed) is bookkeeping, not a new source: it never fires `source.registered`, while
/// the next plugin registration does.
#[test]
fn source_registered_signal_ignores_built_in_native_registrations() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "sources", &Condition::Signal { source: SignalSource::SourceRegistered })?;
    emit(&mut db, "source.registered", json!({"source":"native-playbook","dialect":"playbook"}))?;
    assert!(tick(&mut db, 0)?.fired.is_empty(), "a built-in native registration woke the source.registered signal");
    let seq = emit(&mut db, "source.registered", json!({"source":"eval-scores","dialect":"scores"}))?;
    let pass = tick(&mut db, 1)?;
    assert_eq!(pass.fired.len(), 1, "a plugin source registration did not fire");
    assert_eq!(pass.fired[0].trigger, Trigger::Signal { kind: "source.registered".into(), seq });
    Ok(())
}

/// Guard: a built-in launch dialect (a Hillclimb campaign's first revision) is new work and wakes.
#[test]
fn source_registered_signal_wakes_on_a_native_hillclimb_launch() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "sources", &Condition::Signal { source: SignalSource::SourceRegistered })?;
    let seq = emit(&mut db, "source.registered", json!({"source":"native-hillclimb","dialect":"hillclimb"}))?;
    let pass = tick(&mut db, 0)?;
    assert_eq!(pass.fired.len(), 1, "a Hillclimb launch registration did not fire");
    assert_eq!(pass.fired[0].trigger, Trigger::Signal { kind: "source.registered".into(), seq });
    Ok(())
}

#[test]
fn approval_pending_arms_then_fires_after_its_delay() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    let source = SignalSource::ApprovalPending { minutes: 2 };
    register(&mut db, "approvals", &Condition::Signal { source })?;
    provider_card(&mut db, 1)?;
    let armed = tick(&mut db, 10_000)?;
    assert!(armed.fired.is_empty());
    assert_eq!(armed.next_due_ms, Some(130_000));
    assert!(tick(&mut db, 129_999)?.fired.is_empty());
    assert_eq!(tick(&mut db, 130_000)?.fired.len(), 1);
    Ok(())
}

/// Guard (SYN-6434): a stepped tool's approval card (`tool.approval_pending`) arms
/// `approval.pending>Nmin` like a provider approval does. Dropping that kind from
/// `event_kinds()` leaves the wake unarmed and fails the first assertion.
#[test]
fn approval_pending_matches_a_stepped_tool_approval() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    let source = SignalSource::ApprovalPending { minutes: 0 };
    register(&mut db, "approvals", &Condition::Signal { source })?;
    let seq = stepped_card(&mut db, "call-7")?;
    let armed = tick(&mut db, 10_000)?;
    assert_eq!(armed.next_due_ms, Some(10_000), "a stepped approval did not arm the wake");
    let fired = tick(&mut db, 10_000)?.fired;
    assert_eq!(fired.len(), 1);
    // lane:followups guard: the trigger names the kind that matched, not the source's primary
    // kind (`approval.requested`). Reporting `event_kind()` at fire time fails this.
    assert_eq!(fired[0].trigger, Trigger::Signal { kind: "tool.approval_pending".into(), seq });
    Ok(())
}

/// lane:followups. A pending provider approval card at its own `approval.requested` seq.
fn provider_card(db: &mut Connection, request: i64) -> Result<i64> {
    let id = format!("approval-{request}");
    let seq = emit(db, "approval.requested", json!({"id":id,"request":request}))?;
    db.execute(
        "INSERT INTO provider_approvals(run,turn,request,seq,kind,decision,phase) VALUES(?,?,?,?,'\"command\"',NULL,?)",
        rusqlite::params![RUN, id, request, seq, crate::provider_approval::ApprovalPhase::Pending.as_str()],
    )?;
    Ok(seq)
}

/// lane:followups. The owner answers the provider card journaled at `seq`.
fn answer_provider_card(db: &mut Connection, seq: i64) -> Result<()> {
    let changed = db.execute(
        "UPDATE provider_approvals SET phase=? WHERE run=? AND seq=?",
        rusqlite::params![crate::provider_approval::ApprovalPhase::Decided.as_str(), RUN, seq],
    )?;
    anyhow::ensure!(changed == 1, "no card at seq {seq}");
    Ok(())
}

/// lane:followups. A Temper stepped call waiting for approval, as `turn_steps` records it.
fn stepped_card(db: &mut Connection, call_id: &str) -> Result<i64> {
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let seq = append_explicit(
        &tx,
        RUN,
        crate::turn_steps::TOOL_APPROVAL_PENDING,
        cause,
        json!({"step":1,"call_id":call_id,"effect_id":"e1"}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake_test"),
            subject: SubjectId::Tool(call_id),
            turn: Some("core-1"),
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT OR IGNORE INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?1,'core-1',1,'d','k','answered',?2)",
        rusqlite::params![RUN, cause],
    )?;
    tx.execute(
        "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
         VALUES(?1,'core-1',1,?2,?3,'create_file','{}',?4,'e1')",
        rusqlite::params![RUN, seq, call_id, crate::turn_steps::CALL_AWAITING_APPROVAL],
    )?;
    tx.commit()?;
    Ok(seq)
}

fn skipped_facts(db: &Connection) -> Result<Vec<WireJson>> {
    let mut statement =
        db.prepare("SELECT payload FROM events WHERE run=? AND kind='wake.skipped' ORDER BY seq")?;
    let rows = statement
        .query_map([RUN], |r| r.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    rows.iter().map(|raw| Ok(serde_json::from_str(raw)?)).collect()
}

/// lane:followups guard: a card answered before the threshold passed does not wake the role;
/// the wake settles as `wake.skipped {reason: card_answered}` with no `wake.fired` and no
/// input. Dropping the fire-time card check in `evaluate` fires it and fails the first assertion.
#[test]
fn answered_card_skips_the_stale_approval_wake() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "approvals", &Condition::Signal { source: SignalSource::ApprovalPending { minutes: 2 } })?;
    let card = provider_card(&mut db, 1)?;
    assert_eq!(tick(&mut db, 10_000)?.next_due_ms, Some(130_000), "the card did not arm the wake");
    answer_provider_card(&mut db, card)?;
    let pass = tick(&mut db, 130_000)?;
    assert!(pass.fired.is_empty(), "an answered card woke the role");
    assert_eq!(pass.next_due_ms, None);
    assert!(fired_facts(&db)?.is_empty());
    assert_eq!(
        skipped_facts(&db)?,
        vec![json!({"key":"approvals","role":ROLE,"observed_at":130_000,"reason":"card_answered",
                    "trigger":{"signal":{"kind":"approval.requested","seq":card}}})]
    );
    let inputs: i64 = db.query_row("SELECT count(*) FROM events WHERE run=? AND kind='input.queued'", [RUN], |r| r.get(0))?;
    assert_eq!(inputs, 0, "a skipped wake queued an input");
    Ok(())
}

/// lane:followups guard: a card answered before the ticker saw it never arms the wake.
/// Dropping the pending filter in `first_match` arms it (a due time appears).
#[test]
fn a_card_answered_before_the_pass_does_not_arm() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "approvals", &Condition::Signal { source: SignalSource::ApprovalPending { minutes: 2 } })?;
    let card = provider_card(&mut db, 1)?;
    answer_provider_card(&mut db, card)?;
    assert_eq!(tick(&mut db, 10_000)?.next_due_ms, None, "an answered card armed the wake");
    Ok(())
}

/// lane:followups guard: two cards close together. The first is answered before its
/// threshold; the second, committed while the wake was armed on the first, still arms and
/// fires on its own seq. Re-watching from the latest seq after the skip misses it.
#[test]
fn a_card_behind_an_answered_one_still_fires() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "approvals", &Condition::Signal { source: SignalSource::ApprovalPending { minutes: 2 } })?;
    let first = provider_card(&mut db, 1)?;
    tick(&mut db, 10_000)?;
    let second = provider_card(&mut db, 2)?;
    assert_eq!(tick(&mut db, 20_000)?.next_due_ms, Some(130_000), "the armed wake moved");
    answer_provider_card(&mut db, first)?;
    let skipped = tick(&mut db, 130_000)?;
    assert!(skipped.fired.is_empty());
    assert_eq!(skipped.next_due_ms, Some(250_000), "the second card did not arm");
    let fired = tick(&mut db, 250_000)?.fired;
    assert_eq!(fired.len(), 1, "the second card never woke the role");
    assert_eq!(fired[0].trigger, Trigger::Signal { kind: "approval.requested".into(), seq: second });
    Ok(())
}

#[test]
fn registering_a_key_again_replaces_its_live_wake() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "grade", &Condition::Deadline { at_ms: 1_000 })?;
    register(&mut db, "grade", &Condition::Deadline { at_ms: 5_000 })?;
    let rows: i64 = db.query_row("SELECT count(*) FROM wakes WHERE run=?", [RUN], |r| r.get(0))?;
    assert_eq!(rows, 1);
    assert!(tick(&mut db, 1_000)?.fired.is_empty(), "the replaced wake fired");
    assert_eq!(tick(&mut db, 5_000)?.fired.len(), 1);
    Ok(())
}

#[test]
fn ended_run_clears_its_wakes() -> Result<()> {
    let mut db = fixture(Connection::open_in_memory()?)?;
    register(&mut db, "later", &Condition::Deadline { at_ms: 1_000 })?;
    register(&mut db, "signal", &Condition::Signal { source: SignalSource::PanelStale })?;
    request(&mut db, json!({"op":"end","id":"end-1","cancel":false}))?;
    let pass = tick(&mut db, i64::MAX)?;
    assert!(pass.fired.is_empty(), "an ended run's wake fired");
    assert_eq!(pass.next_due_ms, None);
    Ok(())
}

#[test]
fn wakes_survive_restart_and_fire_exactly_once() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-wakes-restart-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let path = dir.join("journal.sqlite");
    drop(std::fs::remove_file(&path));
    {
        let mut db = fixture(Connection::open(&path)?)?;
        register(&mut db, "durable", &Condition::Deadline { at_ms: 50 })?;
    }
    {
        let mut db = initialize(Connection::open(&path)?)?;
        assert_eq!(tick(&mut db, 50)?.fired.len(), 1);
    }
    let mut db = initialize(Connection::open(&path)?)?;
    assert!(tick(&mut db, 51)?.fired.is_empty(), "a fired wake fired again after restart");
    assert_eq!(fired_facts(&db)?.len(), 1);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

fn configured(db: Connection) -> Result<Connection> {
    let mut db = fixture(db)?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false
    }}))?;
    Ok(db)
}

fn register_as(db: &mut Connection, role: &str, key: &str, condition: &Condition) -> Result<()> {
    let tx = db.transaction()?;
    wakes::register(&tx, RUN, role, key, condition)?;
    tx.commit()?;
    Ok(())
}

fn claimed_side_turns(db: &Connection) -> Result<i64> {
    Ok(db.query_row(
        "SELECT count(*) FROM turns WHERE run=? AND role='side' AND id LIKE 'woken-%'",
        [RUN],
        |r| r.get(0),
    )?)
}

#[test]
fn fired_deadline_wake_starts_exactly_one_side_turn_across_restart() -> Result<()> {
    const TEST: &str = "journal::routing_tests::wakes::fired_deadline_wake_starts_exactly_one_side_turn_across_restart";
    // A claim reserves a provider turn; like the owner-input routing test, run in a
    // child whose provider interpreter is this binary.
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_none() {
        let status = std::process::Command::new(std::env::current_exe()?)
            .args(["--exact", TEST])
            .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
            .status()?;
        anyhow::ensure!(status.success(), "woken side turn test failed");
        return Ok(());
    }
    let dir = std::env::temp_dir().join(format!("sc-wakes-turn-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let path = dir.join("journal.sqlite");
    drop(std::fs::remove_file(&path));
    {
        let mut db = configured(Connection::open(&path)?)?;
        register_as(&mut db, "side", "check-in", &Condition::Deadline { at_ms: 500 })?;
        assert!(tick(&mut db, 499)?.fired.is_empty());
        let queued: i64 =
            db.query_row("SELECT count(*) FROM input_queue WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(queued, 0, "an unfired wake queued an input");
        let fired = tick(&mut db, 500)?;
        assert_eq!(fired.fired.len(), 1);
        let (target, message_seq): (String, i64) = db.query_row(
            "SELECT target,message_seq FROM input_queue WHERE run=?",
            [RUN],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        assert_eq!(target, "side");
        assert_eq!(message_seq, fired.fired[0].seq, "the input is not the wake.fired fact");
    }
    {
        let mut db = initialize(Connection::open(&path)?)?;
        assert!(tick(&mut db, 501)?.fired.is_empty(), "a fired wake fired again after restart");
        let crate::advice::jobs::Claim::Dispatch { id, work, .. } =
            crate::input_queue::claim(&mut db)?.context("woken side input claim")?
        else {
            anyhow::bail!("woken side input did not dispatch");
        };
        assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
        let dispatch = serde_json::to_value(&work)?;
        let context = dispatch["context"].as_str().context("turn context")?;
        let woken = json!({"wake":{"key":"check-in","observed_at":500,
                                   "trigger":{"deadline":{"at_ms":500}}}});
        assert!(context.contains(&woken.to_string()), "{context}");
        assert!(crate::input_queue::claim(&mut db)?.is_none(), "one wake claimed twice");
    }
    let mut db = initialize(Connection::open(&path)?)?;
    assert!(crate::input_queue::claim(&mut db)?.is_none(), "a claimed wake reclaimed after restart");
    assert_eq!(claimed_side_turns(&db)?, 1);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn schedule_wake_refuses_an_empty_key_and_an_unknown_role() -> Result<()> {
    use crate::domain_refusal::DomainRefusalCode;
    use crate::wakes::schedule::refusal;
    let mut db = configured(Connection::open_in_memory()?)?;
    let tx = db.transaction()?;
    assert_eq!(refusal(&tx, RUN, "side", "")?, Some(DomainRefusalCode::WakeKeyEmpty));
    assert_eq!(refusal(&tx, RUN, "side", "  ")?, Some(DomainRefusalCode::WakeKeyEmpty));
    assert_eq!(refusal(&tx, RUN, "nobody", "check")?, Some(DomainRefusalCode::WakeRoleUnknown));
    assert_eq!(refusal(&tx, RUN, "side", "check")?, None);
    Ok(())
}

// SYN-6423 re-arm by policy: a fired wake re-registers from its agent's wake_policy
// once its woken turn settles, at the ticker's observed time. Never the clock.
mod rearm {
    use super::*;
    use crate::profile_agents::{self, Cadence, ToolCatalog, WakeSignal, store};
    use crate::wakes::rearm::CADENCE_KEY;

    fn seed_agent(db: &Connection, name: &str, cadence: Cadence, signals: &[&str]) -> Result<()> {
        let mut agents = profile_agents::defaults().map_err(|r| anyhow::anyhow!(r.code()))?;
        agents.truncate(1);
        agents[0].name = name.to_owned();
        agents[0].wake.cadence = cadence;
        agents[0].wake.signals = signals.iter().map(|s| WakeSignal((*s).to_owned())).collect();
        let names: Vec<String> = agents[0].tools.clone();
        let catalog = ToolCatalog::new(names.iter().map(String::as_str));
        store::seed(db, RUN, &agents, &catalog, &store::ChangeActor::User)?;
        Ok(())
    }

    /// Record (unsettled) or settle the woken turn of the latest firing of `key`.
    fn woken_turn(db: &Connection, key: &str, result: Option<&str>) -> Result<()> {
        let seq: i64 = db.query_row(
            "SELECT max(seq) FROM events WHERE run=? AND kind='wake.fired' AND json_extract(payload,'$.key')=?",
            rusqlite::params![RUN, key],
            |r| r.get(0),
        )?;
        db.execute(
            "INSERT INTO turns VALUES(?1,?2,?3,?4,?5) ON CONFLICT(run,id) DO UPDATE SET result=?5",
            rusqlite::params![RUN, format!("{}{seq}", wakes::WOKEN_INPUT_PREFIX), ROLE, seq, result],
        )?;
        Ok(())
    }

    #[test]
    fn cadence_agent_fires_again_after_its_turn_settles() -> Result<()> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        seed_agent(&db, ROLE, Cadence::Every { seconds: 60 }, &[])?;
        register(&mut db, CADENCE_KEY, &Condition::Deadline { at_ms: 1_000 })?;
        assert_eq!(tick(&mut db, 1_000)?.fired.len(), 1);
        // Running but unsettled: no re-arm, nothing pending.
        woken_turn(&db, CADENCE_KEY, None)?;
        let pass = tick(&mut db, 120_000)?;
        assert!(pass.fired.is_empty() && pass.next_due_ms.is_none(), "{pass:?}");
        woken_turn(&db, CADENCE_KEY, Some("{}"))?;
        let pass = tick(&mut db, 200_000)?;
        assert!(pass.fired.is_empty());
        assert_eq!(pass.next_due_ms, Some(260_000), "re-armed at observed + cadence");
        assert!(tick(&mut db, 259_999)?.fired.is_empty());
        assert_eq!(tick(&mut db, 260_000)?.fired.len(), 1, "cadence fired again");
        Ok(())
    }

    #[test]
    fn non_cadence_keys_and_agents_without_cadence_stay_fired() -> Result<()> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        // A cadence agent's one-shot deadline is not its cadence timer.
        seed_agent(&db, ROLE, Cadence::Every { seconds: 60 }, &[])?;
        register(&mut db, "one-shot", &Condition::Deadline { at_ms: 10 })?;
        assert_eq!(tick(&mut db, 10)?.fired.len(), 1);
        woken_turn(&db, "one-shot", Some("{}"))?;
        assert_eq!(tick(&mut db, 20)?.next_due_ms, None, "a one-shot deadline re-armed");
        // An agent with no cadence does not re-arm its cadence key.
        let mut db = fixture(Connection::open_in_memory()?)?;
        seed_agent(&db, ROLE, Cadence::None, &[])?;
        register(&mut db, CADENCE_KEY, &Condition::Deadline { at_ms: 10 })?;
        assert_eq!(tick(&mut db, 10)?.fired.len(), 1);
        woken_turn(&db, CADENCE_KEY, Some("{}"))?;
        assert_eq!(tick(&mut db, 20)?.next_due_ms, None, "a non-cadence agent re-armed");
        Ok(())
    }

    #[test]
    fn policy_signal_rearms_and_fires_on_the_next_event_once_across_restart() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("sc-wakes-rearm-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let path = dir.join("journal.sqlite");
        drop(std::fs::remove_file(&path));
        let grade = Condition::Signal { source: SignalSource::GradeRecorded };
        {
            let mut db = fixture(Connection::open(&path)?)?;
            seed_agent(&db, ROLE, Cadence::None, &["grade.recorded"])?;
            register(&mut db, "grades", &grade)?;
            emit(&mut db, "experiment.paired_grade.recorded", json!({}))?;
            assert_eq!(tick(&mut db, 1)?.fired.len(), 1);
            woken_turn(&db, "grades", Some("{}"))?;
            assert!(tick(&mut db, 2)?.fired.is_empty(), "re-arm matched an old event");
        }
        // Restart: the re-armed wake fires once on the next grade, never twice.
        let mut db = initialize(Connection::open(&path)?)?;
        emit(&mut db, "experiment.paired_grade.recorded", json!({}))?;
        assert_eq!(tick(&mut db, 3)?.fired.len(), 1);
        assert!(tick(&mut db, 4)?.fired.is_empty(), "fired twice before its turn settled");
        drop(db);
        drop(std::fs::remove_dir_all(&dir));
        Ok(())
    }
}

// SYN-6423/SYN-6422 run start: the first ticker pass on a configured run seeds the agent
// store and registers each enabled agent's policy wakes at observed time. Never the clock.
mod runstart {
    use super::*;
    use crate::profile_agents::{self, AgentEntry, store};
    use crate::wakes::policy::{self, AGENT_WAKES_ARMED};
    use crate::wakes::rearm::CADENCE_KEY;

    fn configured(agents: Option<Vec<AgentEntry>>) -> Result<Connection> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        let mut profile: crate::profiles::Profile = serde_json::from_value(json!({
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }))?;
        profile.agents = agents;
        profile.subagents = Some(crate::profiles::PackSwitch::On);
        crate::profiles::configure(&mut db, RUN, profile, None)?;
        Ok(db)
    }

    /// SYN-6299: the subagents pack is off by default; a run whose profile leaves it off seeds
    /// an empty agent set, so nothing is armed and no profile agent is a sideagent role.
    #[test]
    fn the_subagents_pack_is_off_by_default_and_arms_nothing() -> Result<()> {
        // Guard: seeding the shipped defaults when the pack is off arms their wakes here.
        let mut db = fixture(Connection::open_in_memory()?)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }}))?;
        tick(&mut db, 0)?;
        assert!(live(&db)?.is_empty(), "{:?}", live(&db)?);
        assert!(store::active(&db, RUN)?.is_some_and(|set| set.agents.is_empty()));
        Ok(())
    }

    /// An empty agent set armed over nothing journals no `agent_wakes.armed` fact, on the first
    /// pass or any later one: nothing is armed, so the journal head stays at configure.
    #[test]
    fn arming_nothing_over_nothing_journals_no_fact() -> Result<()> {
        // Guard: without the `Armed::Unchanged` return in `policy::start` the first pass
        // appends `agent_wakes.armed {"wakes": []}` and the head moves past configure.
        let mut db = fixture(Connection::open_in_memory()?)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }}))?;
        let head = journal_head(&db)?;
        tick(&mut db, 0)?;
        tick(&mut db, 1_000)?;
        assert_eq!(armed_count(&db)?, 0);
        assert_eq!(journal_head(&db)?, head, "a pass that armed nothing appended to the journal");
        Ok(())
    }

    fn journal_head(db: &Connection) -> Result<i64> {
        Ok(db.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?)
    }

    /// Agent definitions with the pack off would never arm: the configure is refused, typed.
    #[test]
    fn agents_with_the_pack_off_are_refused() -> Result<()> {
        // Guard: dropping the `subagents_pack_on_for_agents` check accepts this profile.
        let mut db = fixture(Connection::open_in_memory()?)?;
        let mut profile: crate::profiles::Profile = serde_json::from_value(json!({
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }))?;
        profile.agents = Some(profile_agents::defaults()?);
        let Err(error) = crate::profiles::configure(&mut db, RUN, profile, None) else {
            panic!("agents with the pack off were accepted");
        };
        // The profile names no plugins, so this composition refusal is the pack check alone.
        assert_eq!(format!("{error}"), "invalid_plugin_composition");
        Ok(())
    }

    fn armed_count(db: &Connection) -> Result<i64> {
        Ok(db.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind=?",
            rusqlite::params![RUN, AGENT_WAKES_ARMED],
            |r| r.get(0),
        )?)
    }

    /// The memory live check's shape: the launcher configures the starter (pack off), the run
    /// seeds and arms an empty set, then a configure turns the pack on with only the Advisor.
    fn seeded_empty_then_advisor(limit: u32) -> Result<(Connection, Vec<AgentEntry>)> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }}))?;
        tick(&mut db, 0)?;
        assert!(store::active(&db, RUN)?.is_some_and(|set| set.agents.is_empty()));
        let mut agents = profile_agents::defaults()?;
        for agent in &mut agents {
            agent.enabled = agent.name == "advisor";
        }
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "attention":{"min_delta":0,"limit":limit,"notify":false},
            "subagents":"on","agents":agents
        }}))?;
        Ok((db, agents))
    }

    /// SYN-6299: a configure that turns the pack on with agents after an empty seed applies and
    /// arms that set; it is never accepted and ignored.
    #[test]
    fn seeded_empty_then_configure_with_agents_arms_them() -> Result<()> {
        // Guard: dropping `configure_agents` from configure leaves the empty seed and arms nothing.
        let (mut db, agents) = seeded_empty_then_advisor(6)?;
        let Some(active) = store::active(&db, RUN)? else {
            anyhow::bail!("seeded");
        };
        assert_eq!((active.version, &active.agents), (2, &agents), "applied at configure");
        tick(&mut db, 1_000)?;
        assert_eq!(live(&db)?, vec![signal("advisor", "source.registered", SignalSource::SourceRegistered)]);
        assert_eq!(armed_count(&db)?, 1, "the empty start arms nothing; the configured set arms once");
        Ok(())
    }

    /// The set already in effect, configured again, changes nothing: no version, no stage, no arm.
    #[test]
    fn configuring_the_same_agent_set_twice_is_a_no_op() -> Result<()> {
        // Guard: without the equality check this second configure stages a version 3.
        let (mut db, agents) = seeded_empty_then_advisor(6)?;
        tick(&mut db, 1_000)?;
        // A different profile revision (attention) carrying the same agent set.
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "attention":{"min_delta":0,"limit":7,"notify":false},
            "subagents":"on","agents":agents
        }}))?;
        tick(&mut db, 2_000)?;
        assert_eq!(store::active(&db, RUN)?.map(|v| v.version), Some(2));
        let staged: i64 = db.query_row("SELECT count(*) FROM agent_profile_staged WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(staged, 0);
        assert_eq!(armed_count(&db)?, 1);
        Ok(())
    }

    fn only_enabled(names: &[&str]) -> Result<Vec<AgentEntry>> {
        let mut agents = profile_agents::defaults()?;
        for agent in &mut agents {
            agent.enabled = names.contains(&agent.name.as_str());
        }
        Ok(agents)
    }

    /// A changed set replacing a non-empty one arms exactly the new set's wakes: the removed
    /// agent's are cleared, the added agent's armed, the kept agent's left as they were.
    #[test]
    fn a_replaced_agent_set_arms_exactly_the_new_sets_wakes() -> Result<()> {
        // Guard: without `clear_role` in `policy::start` the Advisor's wake stays live; without
        // the unchanged check the Manager's cadence moves to the re-arm time (125_000).
        let mut db = configured(Some(only_enabled(&["manager", "advisor"])?))?;
        tick(&mut db, 1_000)?;
        assert!(live(&db)?.contains(&signal("advisor", "source.registered", SignalSource::SourceRegistered)));
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "subagents":"on","agents":only_enabled(&["manager", "visualizer"])?
        }}))?;
        // A non-empty set is replaced at the next turn boundary, then armed by the ticker.
        policy::turn_version(&db, RUN, "t1")?;
        tick(&mut db, 5_000)?;
        assert_eq!(
            live(&db)?,
            vec![
                cadence("manager", 121_000),
                signal("manager", "approval.pending>10min", SignalSource::ApprovalPending { minutes: 10 }),
                signal("manager", "job.failed", SignalSource::JobFailed),
                signal("manager", "user.asked:manager", SignalSource::UserAsked { role: "manager".into() }),
                cadence("visualizer", 905_000),
                signal("visualizer", "panel.stale", SignalSource::PanelStale),
                signal("visualizer", "source.registered", SignalSource::SourceRegistered),
                signal("visualizer", "user.asked:visualizer", SignalSource::UserAsked { role: "visualizer".into() }),
            ]
        );
        let cleared: i64 = db.query_row(
            "SELECT count(*) FROM wakes WHERE run=? AND role='advisor' AND state='cleared'",
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(cleared, 1, "the removed agent's wake is cleared");
        assert_eq!(armed_count(&db)?, 2);
        Ok(())
    }

    /// `(role, key, condition)` of every live wake, ordered.
    fn live(db: &Connection) -> Result<Vec<(String, String, Condition)>> {
        let mut statement = db.prepare(
            "SELECT role,key,condition FROM wakes WHERE run=? AND state='live' ORDER BY role,key",
        )?;
        let rows = statement
            .query_map([RUN], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?)))?
            .collect::<Result<Vec<_>, _>>()?;
        rows.into_iter()
            .map(|(role, key, raw)| Ok((role, key, Condition::decode(&raw)?)))
            .collect()
    }

    fn signal(role: &str, raw: &str, source: SignalSource) -> (String, String, Condition) {
        (role.to_owned(), policy::signal_key(raw), Condition::Signal { source })
    }

    fn cadence(role: &str, at_ms: i64) -> (String, String, Condition) {
        (role.to_owned(), CADENCE_KEY.to_owned(), Condition::Deadline { at_ms })
    }

    #[test]
    fn run_start_registers_the_default_agents_policy_wakes() -> Result<()> {
        let mut db = configured(None)?;
        assert!(live(&db)?.is_empty());
        let pass = tick(&mut db, 1_000)?;
        assert!(pass.fired.is_empty());
        assert_eq!(pass.next_due_ms, Some(121_000), "manager cadence = observed + 120 s");
        assert_eq!(
            live(&db)?,
            vec![
                // advisor: its grade.recorded wake is the advice path (SYN-6423), not a
                // policy wake; source.registered is its launch setup wake (SYN-6427).
                signal("advisor", "source.registered", SignalSource::SourceRegistered),
                cadence("manager", 121_000),
                signal("manager", "approval.pending>10min", SignalSource::ApprovalPending { minutes: 10 }),
                signal("manager", "job.failed", SignalSource::JobFailed),
                signal("manager", "user.asked:manager", SignalSource::UserAsked { role: "manager".into() }),
                cadence("visualizer", 901_000),
                signal("visualizer", "panel.stale", SignalSource::PanelStale),
                signal("visualizer", "source.registered", SignalSource::SourceRegistered),
                signal("visualizer", "user.asked:visualizer", SignalSource::UserAsked { role: "visualizer".into() }),
            ]
        );
        assert_eq!(store::active(&db, RUN)?.map(|v| v.version), Some(1), "store seeded as version 1");
        // Exactly once: a later pass neither re-arms nor journals a second start.
        tick(&mut db, 2_000)?;
        let armed: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind=?",
            rusqlite::params![RUN, AGENT_WAKES_ARMED],
            |r| r.get(0),
        )?;
        assert_eq!(armed, 1);
        assert_eq!(live(&db)?.iter().filter(|w| w.1 == CADENCE_KEY).count(), 2);
        assert!(live(&db)?.contains(&cadence("manager", 121_000)), "second pass moved the deadline");
        Ok(())
    }

    #[test]
    fn a_disabled_agent_registers_nothing() -> Result<()> {
        let mut agents = profile_agents::defaults()?;
        for agent in &mut agents {
            agent.enabled = agent.name != "visualizer";
        }
        let mut db = configured(Some(agents))?;
        tick(&mut db, 0)?;
        let wakes = live(&db)?;
        assert!(!wakes.is_empty());
        assert!(wakes.iter().all(|w| w.0 != "visualizer"), "{wakes:?}");
        Ok(())
    }

    #[test]
    fn an_unconfigured_run_is_not_armed() -> Result<()> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        tick(&mut db, 0)?;
        assert!(live(&db)?.is_empty());
        assert_eq!(store::active(&db, RUN)?, None);
        Ok(())
    }

    #[test]
    fn the_first_cadence_fires_then_rearms_after_its_turn_settles() -> Result<()> {
        let mut agents = profile_agents::defaults()?;
        agents.retain(|agent| agent.name == "manager");
        let mut db = configured(Some(agents))?;
        assert_eq!(tick(&mut db, 0)?.next_due_ms, Some(120_000));
        assert!(tick(&mut db, 119_999)?.fired.is_empty());
        let pass = tick(&mut db, 120_000)?;
        assert_eq!(pass.fired.len(), 1);
        assert_eq!((pass.fired[0].role.as_str(), pass.fired[0].key.as_str()), ("manager", CADENCE_KEY));
        let seq = pass.fired[0].seq;
        db.execute(
            "INSERT INTO turns VALUES(?1,?2,'manager',?3,'{}')",
            rusqlite::params![RUN, format!("{}{seq}", wakes::WOKEN_INPUT_PREFIX), seq],
        )?;
        assert_eq!(tick(&mut db, 400_000)?.next_due_ms, Some(520_000), "re-armed at observed + cadence");
        assert_eq!(tick(&mut db, 520_000)?.fired.len(), 1, "cadence fired again");
        Ok(())
    }

    #[test]
    fn each_role_turn_records_its_version_and_a_replay_keeps_it() -> Result<()> {
        let db = configured(None)?;
        // The turn boundary seeds when no pass has run yet.
        assert_eq!(policy::turn_version(&db, RUN, "core-1")?, 1);
        let mut agents = store::working(&db, RUN)?.agents;
        agents[0].enabled = false;
        let catalog = profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
        store::stage(
            &db,
            RUN,
            &agents,
            &store::AgentChange::Seed,
            &store::ChangeActor::User,
            "test",
            &catalog,
        )?;
        assert_eq!(policy::turn_version(&db, RUN, "delegate-1")?, 2);
        assert_eq!(policy::turn_version(&db, RUN, "side-1")?, 2);
        assert_eq!(policy::turn_version(&db, RUN, "core-1")?, 1, "a replayed turn keeps its version");
        for (turn, version) in [("core-1", 1), ("delegate-1", 2), ("side-1", 2)] {
            assert_eq!(store::version_for_turn(&db, RUN, turn)?, Some(version), "{turn}");
        }
        Ok(())
    }

    /// Post-`start` `configure` turning `"subagents": "on"` without an explicit `agents` list
    /// over an empty seeded set applies the 3 shipped default side agents and arms their wakes.
    #[test]
    fn post_start_configure_subagents_on_without_agents_seeds_defaults_and_arms_them() -> Result<()> {
        let mut db = fixture(Connection::open_in_memory()?)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }}))?;
        tick(&mut db, 0)?;
        assert!(store::active(&db, RUN)?.is_some_and(|set| set.agents.is_empty()));
        assert!(live(&db)?.is_empty());

        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "subagents":"on"
        }}))?;
        let Some(active) = store::active(&db, RUN)? else {
            anyhow::bail!("active agent set missing after configure");
        };
        assert_eq!((active.version, &active.agents), (2, &profile_agents::defaults()?));
        tick(&mut db, 1_000)?;
        let roles: std::collections::BTreeSet<String> = live(&db)?.into_iter().map(|(role, _, _)| role).collect();
        assert_eq!(
            roles,
            ["advisor", "manager", "visualizer"].into_iter().map(str::to_owned).collect()
        );
        assert_eq!(armed_count(&db)?, 1);
        Ok(())
    }

    /// Explicit `"agents": []` with `"subagents": "on"` stays empty; omitting `agents` over an
    /// already non-empty set preserves the existing active set instead of resetting to defaults.
    #[test]
    fn post_start_configure_respects_explicit_empty_agents_and_preserves_non_empty_set() -> Result<()> {
        // Explicit empty list stays empty and arms nothing.
        let mut db = fixture(Connection::open_in_memory()?)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"
        }}))?;
        tick(&mut db, 0)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "subagents":"on","agents":[]
        }}))?;
        assert!(store::active(&db, RUN)?.is_some_and(|set| set.agents.is_empty()));
        tick(&mut db, 1_000)?;
        assert!(live(&db)?.is_empty());
        assert_eq!(armed_count(&db)?, 0);

        // Non-empty active set is preserved when a later configure omits `agents`.
        let (mut db, custom) = seeded_empty_then_advisor(6)?;
        tick(&mut db, 1_000)?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
            "attention":{"min_delta":0,"limit":8,"notify":false},
            "subagents":"on"
        }}))?;
        assert_eq!(store::active(&db, RUN)?.map(|set| (set.version, set.agents)), Some((2, custom)));
        let staged: i64 = db.query_row("SELECT count(*) FROM agent_profile_staged WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(staged, 0);
        Ok(())
    }
}
