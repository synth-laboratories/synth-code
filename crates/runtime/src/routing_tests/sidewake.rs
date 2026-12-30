//! SYN-6423/SYN-6425 end to end: a configured run's policy wakes (armed by runstart on the
//! first ticker pass) queue `woken-<seq>` inputs addressed to the agent's role; the ticker's
//! claim dispatches them as stepped Side turns carrying exactly the agent's intersected tools
//! (`agent_tools::side_tools`), recording agent-set version 1; once a turn settles its wake
//! re-arms by policy. Real journal, injected time, scripted step transport.

use crate::{
    advice::jobs::Claim,
    journal::append_explicit,
    journal_actor::CommitHints,
    roles::DispatchProvider,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    step_loop::{StepJournal, StepRole, StepTransport},
    step_receipt::StepReceipt,
    step_surface::ChannelSink,
    step_transport::StepCancel,
    turn_actor::{Turn, TurnMsg},
    turn_live::LiveRetries,
    wakes::{self, policy, rearm::CADENCE_KEY},
};
use anyhow::Result;
use rusqlite::{Connection, params};
use serde::Deserialize;
use serde_json::{json, value::RawValue};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

use super::request;

const RUN: &str = "routing";

/// Records each step request and answers with a final message and no calls, so the
/// side turn finishes in one step.
struct Scripted {
    sent: Arc<Mutex<Vec<String>>>,
}

impl StepTransport for Scripted {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let key = super::step_route::adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"noted","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

#[derive(Deserialize)]
struct Offered {
    tools: Vec<Named>,
    tool_choice: String,
}

#[derive(Deserialize)]
struct Named {
    name: String,
}

struct Directory(std::path::PathBuf);

impl Drop for Directory {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

/// A started run configured with no `agents`, so the shipped defaults seed version 1.
fn configured(name: &str) -> Result<(Directory, Connection)> {
    configured_without(name, &[])
}

/// The shipped defaults with the `disabled` entries off. The shipped Advisor also wakes on
/// registrations with a matching launch monitor template, so a Visualizer-only path turns it off.
fn configured_without(name: &str, disabled: &[&str]) -> Result<(Directory, Connection)> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "sidewake-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op":"start"}))?;
    let mut profile = json!({
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"
    });
    if !disabled.is_empty() {
        let mut agents = crate::profile_agents::defaults().map_err(|refusal| anyhow::anyhow!(refusal))?;
        for agent in &mut agents {
            agent.enabled &= !disabled.contains(&agent.name.as_str());
        }
        profile["agents"] = serde_json::to_value(agents)?;
    }
    request(&mut db, json!({"op":"configure","profile":profile}))?;
    Ok((directory, db))
}

async fn emit(journal: &crate::Journal, kind: &'static str) -> Result<i64> {
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let cause: i64 =
                tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            let seq = append_explicit(&tx, RUN, kind, cause, json!({"id":"probe","source":"probe"}), FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("sidewake_test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            })?;
            tx.commit()?;
            Ok(seq)
        })
        .await
}

/// `(state, due_ms)` of the live-or-fired wake `(role, key)`.
fn wake(reader: &Connection, role: &str, key: &str) -> Result<(String, Option<i64>)> {
    Ok(reader.query_row(
        "SELECT state,due_ms FROM wakes WHERE run=? AND role=? AND key=?",
        params![RUN, role, key],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

/// Run the claimed dispatch as production does (`turn_actor` picks the stepped role) through
/// the real `step_surface::run_steps`; returns the step requests sent.
async fn run_claimed(journal: &crate::Journal, claim: Option<Claim>, role: &str) -> Result<(String, Vec<String>)> {
    let Some(Claim::Dispatch { run, id, work }) = claim else {
        anyhow::bail!("the ticker pass did not dispatch the woken {role} input");
    };
    assert_eq!(run, RUN);
    assert!(id.starts_with(wakes::WOKEN_INPUT_PREFIX), "{id}");
    assert_eq!(work.role(), role, "the woken input dispatched to another role");
    assert!(work.provider() == DispatchProvider::Inkling, "a woken {role} input did not dispatch to Inkling");
    let role_name = work.role().to_owned();
    let stepped = journal
        .transact(move |db| crate::step_surface::run_step_role(db, RUN, &role_name))
        .await?;
    assert_eq!(stepped, StepRole::Side, "a woken {role} turn did not step as Side");
    let live = LiveRetries::default();
    let turn = Turn::for_test(journal, &live, RUN, &id, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent = Arc::new(Mutex::new(Vec::new()));
    let shared = Arc::clone(&sent);
    let mut transport =
        move |_sink: ChannelSink| Ok((Scripted { sent: Arc::clone(&shared) }, StepCancel::new()));
    crate::step_surface::run_steps(&turn, &work, stepped, &mut controls, &mut transport).await?;
    let sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone();
    Ok((id, sent))
}

/// Shared assertions on a settled woken side turn.
fn assert_settled_side_turn(reader: &Connection, id: &str, role: &str, sent: &[String]) -> Result<()> {
    assert_eq!(sent.len(), 1, "a side turn with no calls is one step");
    let started_role: String = reader.query_row(
        "SELECT json_extract(payload,'$.role') FROM events
         WHERE run=? AND kind='turn.started' AND json_extract(payload,'$.id')=?",
        [RUN, id],
        |row| row.get(0),
    )?;
    assert_eq!(started_role, role, "a side turn must identify its role at start");
    let offered: Offered = serde_json::from_str(&sent[0])?;
    let mut names: Vec<String> = offered.tools.into_iter().map(|tool| tool.name).collect();
    names.sort();
    let mut expected = {
        let tx = reader.unchecked_transaction()?;
        crate::agent_tools::side_tools(&tx, RUN, role)?
    };
    expected.sort();
    assert!(!expected.is_empty(), "{role} has an empty effective set");
    assert_eq!(names, expected, "the side step did not carry exactly {role}'s intersected tools");
    assert_eq!(offered.tool_choice, "auto");
    let version: i64 = reader.query_row(
        "SELECT version FROM agent_profile_turns WHERE run=? AND turn=?",
        [RUN, id],
        |r| r.get(0),
    )?;
    assert_eq!(version, 1, "the woken turn did not record agent-set version 1");
    let (turn_role, phase, settled): (String, String, bool) = reader.query_row(
        "SELECT t.role,j.phase,t.result IS NOT NULL FROM turns t JOIN jobs j USING(run,id) WHERE t.run=? AND t.id=?",
        [RUN, id],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    assert_eq!((turn_role.as_str(), phase.as_str(), settled), (role, "complete", true));
    Ok(())
}

/// A claim reserves a provider turn, which needs an absolute provider interpreter; like the
/// other routing tests, re-run in a child whose interpreter is this binary.
fn in_child(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", test, "--include-ignored"])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its child");
    Ok(true)
}

#[test]
fn visualizer_signal_wake_claims_a_stepped_side_turn_that_settles_and_rearms() -> Result<()> {
    if in_child("journal::routing_tests::sidewake::visualizer_signal_wake_claims_a_stepped_side_turn_that_settles_and_rearms")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let (directory, db) = configured_without("visualizer", &["advisor"])?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        let key = policy::signal_key("source.registered");
        let armed = wakes::ticker::pass(&journal, 1_000).await?;
        assert!(armed.wakes.fired.is_empty() && armed.claim.is_none());
        assert_eq!(wake(&reader, "visualizer", &key)?.0, "live", "runstart did not arm the visualizer");
        emit(&journal, "source.registered").await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        let roles: Vec<&str> = fired.wakes.fired.iter().map(|w| w.role.as_str()).collect();
        assert_eq!(roles, ["visualizer"]);
        assert_eq!(wake(&reader, "visualizer", &key)?.0, "fired");
        let (id, sent) = run_claimed(&journal, fired.claim, "visualizer").await?;
        assert_eq!(id, format!("{}{}", wakes::WOKEN_INPUT_PREFIX, fired.wakes.fired[0].seq));
        assert_settled_side_turn(&reader, &id, "visualizer", &sent)?;
        // Settled: the policy signal re-arms and fires on the next event, not an old one.
        let after = wakes::ticker::pass(&journal, 3_000).await?;
        assert!(after.wakes.fired.is_empty(), "the re-armed signal matched an old event");
        assert_eq!(wake(&reader, "visualizer", &key)?.0, "live", "the signal did not re-arm");
        emit(&journal, "source.registered").await?;
        let again = wakes::ticker::pass(&journal, 4_000).await?;
        assert_eq!(again.wakes.fired.len(), 1, "the re-armed signal did not fire");
        Ok(())
    })
}

#[test]
fn manager_first_cadence_wake_claims_a_stepped_side_turn_that_settles_and_rearms() -> Result<()> {
    if in_child("journal::routing_tests::sidewake::manager_first_cadence_wake_claims_a_stepped_side_turn_that_settles_and_rearms")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let (directory, db) = configured("manager")?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        let armed = wakes::ticker::pass(&journal, 1_000).await?;
        assert_eq!(armed.wakes.next_due_ms, Some(121_000));
        assert!(wakes::ticker::pass(&journal, 120_999).await?.claim.is_none());
        let fired = wakes::ticker::pass(&journal, 121_000).await?;
        let wakes_fired: Vec<(&str, &str)> =
            fired.wakes.fired.iter().map(|w| (w.role.as_str(), w.key.as_str())).collect();
        assert_eq!(wakes_fired, [("manager", CADENCE_KEY)]);
        let (id, sent) = run_claimed(&journal, fired.claim, "manager").await?;
        assert_settled_side_turn(&reader, &id, "manager", &sent)?;
        // Settled: the cadence re-arms at the re-arming pass's observed time plus 120 s.
        wakes::ticker::pass(&journal, 400_000).await?;
        assert_eq!(
            wake(&reader, "manager", CADENCE_KEY)?,
            ("live".to_owned(), Some(520_000)),
            "the cadence did not re-arm at observed + cadence"
        );
        Ok(())
    })
}

/// Runstart registers policy signal wakes from the configure seq, so a signal committed
/// between configure and the first ticker pass fires on that pass instead of being missed.
/// Guard: with `start_runs` out of `wakes::tick`, or `register_after` reduced to
/// `register`, nothing fires.
#[test]
fn a_signal_between_configure_and_the_first_pass_fires() -> Result<()> {
    let (_directory, mut db) = configured("runstart-gap")?;
    let tx = db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let signal = append_explicit(&tx, RUN, "source.registered", cause, json!({"id":"probe","source":"probe","plugin":"hillclimb"}), FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("sidewake_test"),
        subject: SubjectId::Run(RUN),
        turn: None,
        kind_version: 1,
    })?;
    tx.commit()?;
    let tx = db.transaction()?;
    let pass = wakes::tick(&tx, 1_000)?;
    tx.commit()?;
    let fired: Vec<(&str, &wakes::Trigger)> = pass.fired.iter().map(|w| (w.role.as_str(), &w.trigger)).collect();
    assert_eq!(
        fired,
        [
            ("advisor", &wakes::Trigger::Signal { kind: "source.registered".to_owned(), seq: signal }),
            ("visualizer", &wakes::Trigger::Signal { kind: "source.registered".to_owned(), seq: signal }),
        ],
        "the signal committed before the first pass was missed"
    );
    Ok(())
}

/// Spec §284 "one turn per role" (lane:glyphdur2): a role's second wake, fired while its turn
/// is running, starts no second turn. The woken input queues (FIFO per role,
/// `input_queue::claim`) and runs as the role's next turn once the first settles; it is neither
/// dropped nor merged. Guard: the `NOT EXISTS(... t.role=q.target AND j.phase IN active)`
/// clause in `input_queue::claim`; without it the pass tries a concurrent visualizer turn.
#[test]
fn a_second_wake_while_the_roles_turn_runs_queues_one_turn_per_role() -> Result<()> {
    if in_child("journal::routing_tests::sidewake::a_second_wake_while_the_roles_turn_runs_queues_one_turn_per_role")? {
        return Ok(());
    }
    tokio::runtime::Builder::new_current_thread().enable_all().build()?.block_on(async {
        let (directory, db) = configured_without("one-turn", &["advisor"])?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        wakes::ticker::pass(&journal, 1_000).await?;
        emit(&journal, "source.registered").await?;
        let first = wakes::ticker::pass(&journal, 2_000).await?;
        let roles: Vec<&str> = first.wakes.fired.iter().map(|w| w.role.as_str()).collect();
        assert_eq!(roles, ["visualizer"]);
        let Some(Claim::Dispatch { id: first_id, .. }) = &first.claim else {
            anyhow::bail!("the first wake did not claim a visualizer turn");
        };
        let first_id = first_id.clone();
        // Mid-turn: a second visualizer wake is armed and fires on a new event.
        journal
            .transact(|db| {
                let source = crate::profile_agents::WakeSignal("source.registered".into())
                    .parse("visualizer")
                    .map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
                let tx = db.transaction()?;
                wakes::register(&tx, RUN, "visualizer", "second", &wakes::Condition::Signal { source })?;
                tx.commit()?;
                Ok(())
            })
            .await?;
        emit(&journal, "source.registered").await?;
        let busy = wakes::ticker::pass(&journal, 3_000).await?;
        let fired: Vec<(&str, &str)> = busy.wakes.fired.iter().map(|w| (w.role.as_str(), w.key.as_str())).collect();
        assert_eq!(fired, [("visualizer", "second")], "the second wake did not fire mid-turn");
        assert!(busy.claim.is_none(), "a second visualizer turn started while the first ran");
        let running: i64 = reader.query_row(
            &format!(
                "SELECT count(*) FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND t.role='visualizer' AND j.phase IN ({})",
                crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
            ),
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(running, 1, "more than one visualizer turn is active");
        let queued: i64 = reader.query_row(
            "SELECT count(*) FROM input_queue WHERE run=? AND status='queued' AND id LIKE 'woken-%'",
            [RUN],
            |r| r.get(0),
        )?;
        assert_eq!(queued, 1, "the second wake's input was dropped or merged");
        // The first settles; the queued wake runs as the role's next turn, not lost.
        let (settled, _) = run_claimed(&journal, first.claim, "visualizer").await?;
        assert_eq!(settled, first_id);
        let next = wakes::ticker::pass(&journal, 4_000).await?;
        let (second_id, sent) = run_claimed(&journal, next.claim, "visualizer").await?;
        assert_eq!(second_id, format!("{}{}", wakes::WOKEN_INPUT_PREFIX, busy.wakes.fired[0].seq));
        assert_settled_side_turn(&reader, &second_id, "visualizer", &sent)?;
        Ok(())
    })
}
