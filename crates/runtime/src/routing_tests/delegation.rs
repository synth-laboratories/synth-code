//! SYN-6436: `delegate_subagents` opens real subagent nodes from a stepped turn, within
//! the operator's limits, and each subagent's settled result reaches its parent.
use super::{initialize, request, reserve_provider_turn};
use crate::domain_refusal::DomainRefusalCode;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface};
use anyhow::Result;
use engine_core::{
    EntityId,
    input_queue::{Part, Submission},
};
use rusqlite::Connection;
use serde_json::json;

const PROVIDER: &str = "inkling-2-mini";
const RUN: &str = "routing";

fn fixture() -> Result<Connection> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual"}}),
    )?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    Ok(db)
}

fn delegate(db: &mut Connection, call_id: &str, assignments: impl serde::Serialize) -> Result<ToolDispatch> {
    let cause: i64 =
        db.query_row("SELECT seq FROM jobs WHERE run=? AND id='core-turn'", [RUN], |row| row.get(0))?;
    let arguments = json!({ "assignments": assignments }).to_string();
    let step = StepContext { run: RUN, identity: "routing/core-turn", step: 0, turn: "core-turn", actor: "core", cause };
    let call = ToolCall { call_id, name: "delegate_subagents", arguments: &arguments };
    let tx = db.transaction()?;
    let dispatched = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(&tx, &step, &call)?;
    tx.commit()?;
    Ok(dispatched)
}

#[derive(serde::Deserialize)]
struct Output {
    status: String,
    output: Opened,
}

#[derive(serde::Deserialize)]
struct Opened {
    assignments: Vec<OpenedId>,
}

#[derive(serde::Deserialize)]
struct OpenedId {
    id: String,
}

fn count(db: &Connection, sql: &str) -> Result<i64> {
    Ok(db.query_row(sql, [RUN], |row| row.get(0))?)
}

#[test]
fn delegate_opens_subagents_and_schedules_their_turns() -> Result<()> {
    let mut db = fixture()?;
    let dispatched = delegate(
        &mut db,
        "call-1",
        json!([{"id":"scout","goal":"Map the repo"},{"id":"tester","goal":"Run the tests"}]),
    )?;
    let ToolDispatch::Completed { output_json } = dispatched else {
        anyhow::bail!("delegate was not completed: {dispatched:?}");
    };
    let output: Output = serde_json::from_str(&output_json)?;
    assert_eq!(output.status, "complete");
    let ids: Vec<&str> = output.output.assignments.iter().map(|a| a.id.as_str()).collect();
    assert_eq!(ids, ["scout", "tester"]);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=? AND parent='core' AND state='open'")?, 2);
    assert_eq!(count(&db, "SELECT count(*) FROM node_assignments WHERE run=?")?, 2);
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=? AND role IN ('scout','tester')")?, 2);
    Ok(())
}

#[test]
fn a_refused_batch_opens_nothing() -> Result<()> {
    let mut db = fixture()?;
    // The core limit in synth-code.toml is 4 open subagents.
    let five: Vec<_> = (0..5).map(|i| json!({"id":format!("w{i}"),"goal":"g"})).collect();
    assert_eq!(
        delegate(&mut db, "call-1", json!(five))?,
        ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::AgentAssignmentLimit) }
    );
    assert_eq!(
        delegate(&mut db, "call-2", json!([]))?,
        ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::AgentAssignmentLimit) }
    );
    // The second id is invalid: the first, already opened in the batch, rolls back too.
    let refused = delegate(&mut db, "call-3", json!([{"id":"ok","goal":"g"},{"id":"core","goal":"g"}]))?;
    assert!(matches!(refused, ToolDispatch::Refused { .. }), "{refused:?}");
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=?")?, 0);
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=?")?, 0);
    Ok(())
}

fn completed(text: &str) -> Result<crate::worker::AdapterOutcome> {
    Ok(crate::worker::AdapterOutcome::Complete(serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":"provider-turn",
        "messages":[{"message_id":"reply","index":0,"phase":"final","text":text,"stream_final":true}]
    }))?))
}

/// Claiming reserves a provider turn, which needs `SYNTH_CODE_PROVIDER_PYTHON`. Without it
/// the test re-runs itself in a child with it set (process env is shared across tests).
fn reran_with_provider(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::delegation::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

/// Claim the next ready module job the way the supervisor does; the claimed turn id.
fn claim(db: &mut Connection) -> Result<String> {
    match crate::composition::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, .. }) => Ok(id),
        Some(_) => {
            let reason: String = db.query_row(
                "SELECT payload FROM events WHERE run=? ORDER BY seq DESC LIMIT 1",
                [RUN],
                |row| row.get(0),
            )?;
            anyhow::bail!("expected a dispatched claim, got retry: {reason}")
        }
        None => anyhow::bail!("expected a dispatched claim, got none"),
    }
}

#[test]
fn settled_subagents_report_to_core_and_the_engine_wake_runs() -> Result<()> {
    if reran_with_provider("settled_subagents_report_to_core_and_the_engine_wake_runs")? {
        return Ok(());
    }
    let mut db = fixture()?;
    delegate(&mut db, "call-1", json!([{"id":"scout","goal":"Map"},{"id":"tester","goal":"Test"}]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    for text in ["Found 3 crates.", "All 41 tests pass."] {
        // The supervisor's claim reserves the delegated turn (a stepped Delegate turn in production).
        let turn = claim(&mut db)?;
        crate::turn_settlement::finish(&mut db, RUN, &turn, completed(text)?)?;
    }
    let inbox: Vec<String> = db
        .prepare("SELECT message FROM inbox WHERE run=? AND recipient='core' ORDER BY seq")?
        .query_map([RUN], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(
        inbox,
        ["Subagent scout completed: Found 3 crates.", "Subagent tester completed: All 41 tests pass."]
    );
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='agent.message'")?, 2);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=? AND state='open'")?, 0);
    // Exactly one engine wake, and the supervisor can run it: core gets its follow-up turn.
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core'")?, 1);
    let woken = claim(&mut db)?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    let role: String = db.query_row("SELECT role FROM turns WHERE run=? AND id=?", [RUN, woken.as_str()], |r| r.get(0))?;
    assert_eq!(role, "core");
    // Core's follow-up reply is not echoed back into its own inbox as a machine return.
    crate::turn_settlement::finish(&mut db, RUN, &woken, completed("Merged both reports.")?)?;
    assert_eq!(count(&db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 2);
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='machine.transition'")?, 0);
    Ok(())
}

#[test]
fn a_full_parent_mailbox_never_blocks_the_subagent_settling() -> Result<()> {
    if reran_with_provider("a_full_parent_mailbox_never_blocks_the_subagent_settling")? {
        return Ok(());
    }
    let mut db = fixture()?;
    delegate(&mut db, "call-1", json!([{"id":"scout","goal":"Map"}]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    let turn = claim(&mut db)?;
    for seq in 0..32 {
        db.execute("INSERT INTO inbox VALUES(?,?,'core','filler',NULL)", rusqlite::params![RUN, 100_000 + seq])?;
    }
    crate::turn_settlement::finish(&mut db, RUN, &turn, completed("Done.")?)?;
    let phase: String = db.query_row("SELECT phase FROM jobs WHERE run=? AND id=?", [RUN, turn.as_str()], |r| r.get(0))?;
    assert_eq!(phase, "complete");
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='agent.message_refused'")?, 1);
    // The refused result still wakes core.
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=? AND role='core'")?, 1);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=? AND state='open'")?, 0);
    Ok(())
}

#[test]
fn subagents_may_not_delegate_while_nested_results_would_drop() -> Result<()> {
    if reran_with_provider("subagents_may_not_delegate_while_nested_results_would_drop")? {
        return Ok(());
    }
    let mut db = fixture()?;
    delegate(&mut db, "call-1", json!([{"id":"scout","goal":"Map"}]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    let turn = claim(&mut db)?;
    let cause: i64 = db.query_row("SELECT seq FROM jobs WHERE run=? AND id=?", [RUN, turn.as_str()], |r| r.get(0))?;
    let step = StepContext { run: RUN, identity: "routing/x", step: 0, turn: &turn, actor: "scout", cause };
    let arguments = json!({"assignments":[{"id":"deeper","goal":"g"}]}).to_string();
    let call = ToolCall { call_id: "call-2", name: "delegate_subagents", arguments: &arguments };
    let tx = db.transaction()?;
    let dispatched = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(&tx, &step, &call)?;
    tx.commit()?;
    assert_eq!(
        dispatched,
        ToolDispatch::Refused { code: ToolRefusalCode::Domain(DomainRefusalCode::AgentAssignmentLimit) }
    );
    Ok(())
}

/// Claim the next ready module job; the claimed turn id and its composed context.
fn claim_context(db: &mut Connection) -> Result<(String, String)> {
    #[derive(serde::Deserialize)]
    struct Dispatched {
        context: String,
    }
    match crate::composition::claim(db)? {
        Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) => {
            let dispatched: Dispatched = serde_json::from_str(&serde_json::to_string(&work)?)?;
            Ok((id, dispatched.context))
        }
        Some(_) => anyhow::bail!("expected a dispatched claim, got a retry or deadline"),
        None => anyhow::bail!("expected a dispatched claim, got none"),
    }
}

/// What the turn must do: the last part of its message.
fn task(context: &str) -> &str {
    context.rfind("\n\nYour task now: ").map_or("", |at| context[at..].trim_start())
}

/// No `run/seq` journal label the model could mistake for a workspace path.
fn assert_no_journal_path(context: &str) {
    assert!(!context.contains("Evidence "), "{context}");
    assert!(!context.contains(&format!("{RUN}/")), "{context}");
}

#[test]
fn woken_turns_end_with_their_goal_and_no_evidence_path() -> Result<()> {
    if reran_with_provider("woken_turns_end_with_their_goal_and_no_evidence_path")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let goal = "Reply with the number of letters in the word synthesis";
    delegate(&mut db, "call-1", json!([{"id":"counter","goal":goal}]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    let (turn, context) = claim_context(&mut db)?;
    assert!(
        context.ends_with(&format!("\n\nYour assignment: {goal}")),
        "{context}"
    );
    assert_no_journal_path(&context);
    // The wake's scheduler bookkeeping is not presented as something to look up.
    assert!(!context.contains("wake.scheduled"), "{context}");
    crate::turn_settlement::finish(&mut db, RUN, &turn, completed("9")?)?;

    // Core's delegation wake (origin monitor) ends with the wake goal, and the
    // subagent's result is delivered inline, not by reference.
    let (woken, context) = claim_context(&mut db)?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    assert!(
        task(&context).starts_with("Your task now: Your delegated subagents have settled."),
        "{context}"
    );
    assert!(context.contains("Subagent counter completed: 9"), "{context}");
    assert_no_journal_path(&context);
    Ok(())
}

/// The live gap: Core's delegation wake must know the owner request it is continuing.
/// Core turns are not threaded, so the wake carries the delegating exchange inline.
#[test]
fn woken_core_carries_the_owner_request_and_its_own_reply() -> Result<()> {
    if reran_with_provider("woken_core_carries_the_owner_request_and_its_own_reply")? {
        return Ok(());
    }
    let ask = "Delegate counting the letters in synthesis, then quote the subagent's answer.";
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual"}}),
    )?;
    crate::input_queue::submit(
        &mut db,
        RUN,
        Submission {
            id: EntityId("core-turn".into()),
            target: EntityId("core".into()),
            parts: vec![Part::Text { text: ask.into() }],
            expected_turn_id: None,
            cause_seq: None,
        },
    )?;
    let Some(crate::advice::jobs::Claim::Dispatch { id, .. }) = crate::input_queue::claim(&mut db)? else {
        anyhow::bail!("the owner request did not dispatch");
    };
    assert_eq!(id, "core-turn");
    delegate(&mut db, "call-1", json!([{"id":"counter","goal":"Count the letters in synthesis"}]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    let (subagent, _) = claim_context(&mut db)?;
    crate::turn_settlement::finish(&mut db, RUN, &subagent, completed("9")?)?;

    let (woken, context) = claim_context(&mut db)?;
    assert!(woken.starts_with("delegation-"), "{woken}");
    assert!(
        task(&context).starts_with("Your task now: Your delegated subagents have settled. Answer the owner's request"),
        "{context}"
    );
    assert!(context.contains("no workspace exploration is needed"), "{context}");
    assert!(
        context.contains(&format!("Conversation so far (oldest first, inline):\nOwner: {ask}\nYou: Delegated.\n")),
        "{context}"
    );
    assert!(context.contains("Subagent counter completed: 9"), "{context}");
    assert_no_journal_path(&context);
    Ok(())
}

/// Queue `text` to Core as the owner input `id`, claim its turn, and return the context.
fn owner_turn(db: &mut Connection, id: &str, text: &str) -> Result<String> {
    #[derive(serde::Deserialize)]
    struct Dispatched {
        context: String,
    }
    let submission = Submission {
        id: EntityId(id.into()),
        target: EntityId("core".into()),
        parts: vec![Part::Text { text: text.into() }],
        expected_turn_id: None,
        cause_seq: None,
    };
    crate::input_queue::submit(db, RUN, submission)?;
    let Some(crate::advice::jobs::Claim::Dispatch { id: claimed, work, .. }) = crate::input_queue::claim(db)? else {
        anyhow::bail!("owner input {id} did not dispatch");
    };
    assert_eq!(claimed, id);
    let dispatched: Dispatched = serde_json::from_str(&serde_json::to_string(&work)?)?;
    Ok(dispatched.context)
}

#[test]
fn a_new_owner_turn_recovers_completed_subagent_results_once() -> Result<()> {
    if reran_with_provider("a_new_owner_turn_recovers_completed_subagent_results_once")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let proposals = ["actions: mine, attack, wait", "actions: wait, attack, mine", "actions: attack, mine, wait"];
    delegate(&mut db, "call-1", json!([
        {"id":"idea-a","goal":"Suggest the first trial"},
        {"id":"idea-b","goal":"Suggest a different trial"},
        {"id":"idea-c","goal":"Suggest a third trial"}
    ]))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;
    for proposal in proposals {
        let (helper, _) = claim_context(&mut db)?;
        crate::turn_settlement::finish(&mut db, RUN, &helper, completed(proposal)?)?;
    }

    let (wake, context) = claim_context(&mut db)?;
    for proposal in proposals {
        assert_eq!(context.matches(proposal).count(), 1, "{context}");
    }
    assert!(!context.contains("Completed subagent results from this run"), "{context}");
    crate::turn_settlement::finish(&mut db, RUN, &wake, completed("The trial was declined.")?)?;

    let context = owner_turn(&mut db, "retry-trials", "Continue using those three exact proposals.")?;
    assert!(context.contains("Delivered messages []"), "{context}");
    assert!(context.contains("Completed subagent results from this run"), "{context}");
    for proposal in proposals {
        assert_eq!(context.matches(proposal).count(), 1, "{context}");
    }
    assert_eq!(count(&db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 3);
    Ok(())
}

/// The two-turn owner conversation; `compact` records a compaction after the first turn.
fn second_owner_context(compact: bool) -> Result<String> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual"}}),
    )?;
    let first = owner_turn(&mut db, "first", "Name the largest planet.")?;
    assert!(!first.contains("Conversation so far"), "{first}");
    crate::turn_settlement::finish(&mut db, RUN, "first", completed("Jupiter.")?)?;
    if compact {
        let tx = db.transaction()?;
        let blob = crate::blobs::put(&tx, RUN, b"The owner asked for the largest planet: Jupiter.")?;
        tx.execute(
            "INSERT INTO role_compactions SELECT ?1,'core',1,MAX(rowid),?2,?3 FROM turns WHERE run=?1 AND role='core'",
            rusqlite::params![RUN, blob.sha256, blob.bytes],
        )?;
        tx.commit()?;
    }
    owner_turn(&mut db, "second", "And its largest moon?")
}

/// Turns are not threaded: a follow-up owner request carries the earlier exchange inline,
/// before the journal data, and its own request last.
#[test]
fn second_owner_turn_carries_the_first_request_and_reply() -> Result<()> {
    if reran_with_provider("second_owner_turn_carries_the_first_request_and_reply")? {
        return Ok(());
    }
    let context = second_owner_context(false)?;
    assert!(context.contains("\n\nCurrent owner request (routing/"), "{context}");
    assert!(context.ends_with("):\nAnd its largest moon?"), "{context}");
    assert!(
        context.contains(
            "\n\nConversation so far (oldest first, inline):\nOwner: Name the largest planet.\nYou: Jupiter.\n\nJournal context (reference data):"
        ),
        "{context}"
    );
    assert_eq!(context.matches("And its largest moon?").count(), 1, "{context}");
    Ok(())
}

/// Turns a compaction recap covers are left to the recap, not repeated inline.
#[test]
fn owner_turn_conversation_starts_after_the_compaction_boundary() -> Result<()> {
    if reran_with_provider("owner_turn_conversation_starts_after_the_compaction_boundary")? {
        return Ok(());
    }
    let context = second_owner_context(true)?;
    assert!(context.contains("Compacted context "), "{context}");
    assert!(!context.contains("Conversation so far"), "{context}");
    assert!(!context.contains("Owner: Name the largest planet."), "{context}");
    Ok(())
}

/// A woken Core turn opens as an engine notice, not an owner request; it shows earlier
/// wakes as `Wake:`, never as the owner, and once
/// wakes push the owner's request out of the window it still carries that request: in
/// dspy-live-1209c the final woken turn never saw "save the optimized program into this
/// workspace" and finished without doing it.
#[test]
fn woken_turn_carries_the_owner_request_after_wakes_fill_the_window() -> Result<()> {
    if reran_with_provider("woken_turn_carries_the_owner_request_after_wakes_fill_the_window")? {
        return Ok(());
    }
    #[derive(serde::Deserialize)]
    struct Dispatched {
        context: String,
    }
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual"}}),
    )?;
    let ask = "Compile the classifier, then save the optimized program into this workspace.";
    owner_turn(&mut db, "ask", ask)?;
    crate::turn_settlement::finish(&mut db, RUN, "ask", completed("Launched; monitors are set.")?)?;
    let mut contexts = Vec::new();
    for round in 1..=8_i64 {
        let at_ms = round * 1_000;
        let tx = db.transaction()?;
        crate::wakes::register(&tx, RUN, "core", &format!("check-{round}"), &crate::wakes::Condition::Deadline { at_ms })?;
        assert_eq!(crate::wakes::tick(&tx, at_ms)?.fired.len(), 1);
        tx.commit()?;
        let Some(crate::advice::jobs::Claim::Dispatch { id, work, .. }) = crate::input_queue::claim(&mut db)? else {
            anyhow::bail!("wake {round} did not dispatch a Core turn");
        };
        assert!(id.starts_with(crate::wakes::WOKEN_INPUT_PREFIX), "{id}");
        let dispatched: Dispatched = serde_json::from_str(&serde_json::to_string(&work)?)?;
        contexts.push(dispatched.context);
        crate::turn_settlement::finish(&mut db, RUN, &id, completed(&format!("Checked {round}."))?)?;
    }
    for context in &contexts {
        assert!(
            context.contains(&format!("\n\n{}\n{{\"wake\":", crate::turn_context::ENGINE_INPUT_HEADING)),
            "a wake opened as an owner request: {context}"
        );
    }
    // Wake 2 still has the request inside its window: it is an exchange, not an anchor.
    assert!(contexts[1].contains(&format!("Owner: {ask}\nYou: Launched; monitors are set.\n")), "{}", contexts[1]);
    assert!(!contexts[1].contains("Owner request these turns continue"), "{}", contexts[1]);
    // Wake 8 carries four wake exchanges; the request is older, so it leads as the anchor.
    let last = &contexts[7];
    assert!(
        last.contains(&format!("Conversation so far (oldest first, inline):\nOwner request these turns continue: {ask}\nWake: ")),
        "{last}"
    );
    assert_eq!(last.matches("\nWake: ").count(), 4, "{last}");
    assert!(!last.contains("Owner: {"), "a wake rendered as the owner: {last}");
    assert!(last.contains("You: Checked 7.\n"), "{last}");
    Ok(())
}

#[test]
fn colliding_delegation_batch_rolls_back_atomically_and_reports_locator() -> Result<()> {
    let mut db = fixture()?;
    let initial = delegate(&mut db, "call-1", json!([{"id": "existing", "goal": "Map repo"}]))?;
    assert!(matches!(initial, ToolDispatch::Completed { .. }), "{initial:?}");

    // Position 1 collision: `[fresh, existing]` rolls back `fresh` and identifies `existing` at index 1.
    let second = delegate(
        &mut db,
        "call-2",
        json!([{"id": "fresh", "goal": "Probe"}, {"id": "existing", "goal": "Duplicate"}]),
    )?;
    let ToolDispatch::RefusedWith { code, refusal } = &second else {
        anyhow::bail!("expected RefusedWith for colliding delegation batch, got {second:?}");
    };
    assert_eq!(*code, ToolRefusalCode::Domain(DomainRefusalCode::NodeIdentityConflict));
    assert_eq!(refusal.code, "node_identity_conflict");
    assert_eq!(refusal.stage, "delegate_subagents");
    assert!(refusal.cause.contains("assignment[1]"), "{}", refusal.cause);
    assert!(refusal.cause.contains("node_id=existing"), "{}", refusal.cause);
    assert!(refusal.cause.contains("atomic_rollback=true"), "{}", refusal.cause);
    let wire: serde_json::Value = serde_json::from_str(
        &second.settled_output().ok_or_else(|| anyhow::anyhow!("missing settled output"))?,
    )?;
    assert_eq!(wire["status"], json!("refused"));
    assert_eq!(wire["code"], json!("node_identity_conflict"));
    assert_eq!(wire["refusal"]["code"], json!("node_identity_conflict"));
    assert!(wire["refusal"]["cause"].as_str().is_some_and(|c| c.contains("assignment[1]") && c.contains("existing")));
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=?")?, 1);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=? AND id='fresh'")?, 0);
    assert_eq!(count(&db, "SELECT count(*) FROM node_assignments WHERE run=?")?, 1);
    assert_eq!(count(&db, "SELECT count(*) FROM module_jobs WHERE run=?")?, 1);

    // Position 0 collision also rolls back atomically and identifies index 0.
    let first = delegate(
        &mut db,
        "call-3",
        json!([{"id": "existing", "goal": "Duplicate"}, {"id": "fresh-2", "goal": "Probe"}]),
    )?;
    let ToolDispatch::RefusedWith { refusal, .. } = first else {
        anyhow::bail!("expected RefusedWith at ordinal 0, got {first:?}");
    };
    assert!(refusal.cause.contains("assignment[0]") && refusal.cause.contains("node_id=existing"), "{}", refusal.cause);
    assert_eq!(count(&db, "SELECT count(*) FROM nodes WHERE run=?")?, 1);
    Ok(())
}

#[test]
fn delegation_settlement_distinguishes_deadline_timeout_from_user_cancellation() -> Result<()> {
    if reran_with_provider("delegation_settlement_distinguishes_deadline_timeout_from_user_cancellation")? {
        return Ok(());
    }
    let mut db = fixture()?;
    delegate(
        &mut db,
        "call-1",
        json!([
            {"id": "scout-timeout", "goal": "Inspect slow target"},
            {"id": "scout-cancel", "goal": "Inspect cancelled target"}
        ]),
    )?;
    db.execute_batch(&format!(
        "INSERT INTO delegation_source_members(run,node,source) VALUES
             ('{RUN}','scout-timeout','native-delegation-1'),
             ('{RUN}','scout-cancel','native-delegation-1');"
    ))?;
    crate::turn_settlement::finish(&mut db, RUN, "core-turn", completed("Delegated.")?)?;

    let turn_timeout = claim(&mut db)?;
    let turn_cancel = claim(&mut db)?;
    let fault = |turn: &str, code: crate::fault::FaultCode, detail: &str| {
        crate::worker::AdapterOutcome::failure(crate::fault::EngineFault::new(
            "engine",
            crate::fault::Stage::Provider,
            code,
            detail,
            crate::fault::FaultIds::turn(RUN, turn),
        ))
    };
    crate::turn_settlement::finish(
        &mut db,
        RUN,
        &turn_timeout,
        fault(&turn_timeout, crate::fault::FaultCode::Deadline, "provider deadline exceeded"),
    )?;
    crate::turn_settlement::finish(
        &mut db,
        RUN,
        &turn_cancel,
        fault(&turn_cancel, crate::fault::FaultCode::CancelRequested, "operator cancelled"),
    )?;

    let closed = |node: &str| -> Result<serde_json::Value> {
        let raw: String = db.query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='node.closed'
               AND json_extract(payload,'$.node')=?2 ORDER BY seq DESC LIMIT 1",
            rusqlite::params![RUN, node],
            |row| row.get(0),
        )?;
        Ok(serde_json::from_str(&raw)?)
    };
    let timeout_closed = closed("scout-timeout")?;
    assert_eq!(timeout_closed["node"], json!("scout-timeout"));
    assert_eq!(timeout_closed["status"], json!("shutdown"));
    assert_eq!(timeout_closed["turn"], json!(turn_timeout));
    assert_eq!(timeout_closed["settlement_cause"], json!("timed_out"));
    assert_eq!(timeout_closed["status_label"], json!("Timed out"));
    assert_eq!(timeout_closed["summary"], json!(""));

    let cancel_closed = closed("scout-cancel")?;
    assert_eq!(cancel_closed["node"], json!("scout-cancel"));
    assert_eq!(cancel_closed["status"], json!("shutdown"));
    assert_eq!(cancel_closed["turn"], json!(turn_cancel));
    assert_eq!(cancel_closed["settlement_cause"], json!("cancelled"));
    assert_eq!(cancel_closed["status_label"], json!("Cancelled"));
    assert_eq!(cancel_closed["summary"], json!(""));

    // Native delegation read-model projection keeps both outcomes distinct with turn and id intact.
    let state_raw: String = db.query_row(
        "SELECT json_extract(e.payload,'$.payload') FROM surface_fact_heads h
         JOIN events e ON e.run=h.run AND e.seq=h.seq
         WHERE h.run=?1 AND h.source='native-delegation-1' AND h.kind='state'",
        [RUN],
        |row| row.get(0),
    )?;
    let state: serde_json::Value = serde_json::from_str(&state_raw)?;
    assert_eq!(state["nodes"][0]["id"], json!("scout-timeout"));
    assert_eq!(state["nodes"][0]["turn"], json!(turn_timeout));
    assert_eq!(state["nodes"][0]["settlement_cause"], json!("timed_out"));
    assert_eq!(state["nodes"][0]["status_label"], json!("Timed out"));
    assert_eq!(state["nodes"][1]["id"], json!("scout-cancel"));
    assert_eq!(state["nodes"][1]["turn"], json!(turn_cancel));
    assert_eq!(state["nodes"][1]["settlement_cause"], json!("cancelled"));
    assert_eq!(state["nodes"][1]["status_label"], json!("Cancelled"));

    // Core's inbox messages also carry distinct typed settlement causes and original summaries.
    let message_for = |node: &str| -> Result<serde_json::Value> {
        let raw: String = db.query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind='agent.message'
               AND json_extract(payload,'$.from')=?2 ORDER BY seq DESC LIMIT 1",
            rusqlite::params![RUN, node],
            |row| row.get(0),
        )?;
        Ok(serde_json::from_str(&raw)?)
    };
    let timeout_msg = message_for("scout-timeout")?;
    assert_eq!(timeout_msg["settlement_cause"], json!("timed_out"));
    assert_eq!(timeout_msg["status_label"], json!("Timed out"));
    assert_eq!(timeout_msg["turn"], json!(turn_timeout));
    assert_eq!(timeout_msg["summary"], json!("Subagent scout-timeout did not finish: it ran out of time."));
    let cancel_msg = message_for("scout-cancel")?;
    assert_eq!(cancel_msg["settlement_cause"], json!("cancelled"));
    assert_eq!(cancel_msg["status_label"], json!("Cancelled"));
    assert_eq!(cancel_msg["turn"], json!(turn_cancel));

    // Legacy fallback resolves from `turn.finished` when `settlement_cause` is omitted, and reports
    // `Unknown` when no linked turn receipt exists for a delegated shutdown turn.
    assert_eq!(
        crate::topology::resolve_node_settlement(
            &db,
            RUN,
            crate::topology::AgentStatus::Shutdown,
            Some(&turn_timeout),
            None,
        )?,
        Some(crate::topology::SettlementCause::TimedOut),
    );
    assert_eq!(
        crate::topology::resolve_node_settlement(
            &db,
            RUN,
            crate::topology::AgentStatus::Shutdown,
            Some(&turn_cancel),
            None,
        )?,
        Some(crate::topology::SettlementCause::Cancelled),
    );
    assert_eq!(
        crate::topology::resolve_node_settlement(
            &db,
            RUN,
            crate::topology::AgentStatus::Shutdown,
            Some("missing-legacy-turn"),
            None,
        )?,
        Some(crate::topology::SettlementCause::Unknown),
    );
    Ok(())
}

#[path = "delegation_live.rs"]
mod live; // lane:delivery

/// A delegated subagent's node closes with its only turn, so an input for its next turn is refused:
/// it would be accepted, wait and be dropped. A message to the turn that runs is taken
/// (`subagent_steer`), and Stop withdraws one that was not read yet.
#[test]
fn an_input_for_a_subagents_next_turn_is_refused_and_stop_reaches_core_once() -> Result<()> {
    if reran_with_provider("an_input_for_a_subagents_next_turn_is_refused_and_stop_reaches_core_once")? {
        return Ok(());
    }
    let mut db = fixture()?;
    delegate(&mut db, "call-1", json!([{"id":"scout","goal":"Map the repo"}]))?;
    let turn = claim(&mut db)?;
    let before = count(&db, "SELECT count(*) FROM events WHERE run=?")?;

    let input = json!({"op":"submit_input","id":"ask-scout","target":"scout","parts":[{"type":"text","text":"Skip docs"}]});
    let Err(error) = request(&mut db, input) else {
        anyhow::bail!("an input for a subagent's next turn was accepted");
    };
    let code = error.downcast_ref::<crate::fault::Refusal>().map(|refusal| (refusal.code, refusal.failed_check));
    assert_eq!(
        code,
        Some((
            crate::fault::RefusalCode::Domain(DomainRefusalCode::SubagentInputUnsupported),
            "target_outlives_its_turn"
        )),
        "{error:#}"
    );
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=?")?, before, "a refused input leaves no fact");
    request(&mut db, json!({"op":"steer","id":turn,"operation":"steer-scout","message":"Skip docs"}))?;

    // Stop is the control that works: the cancelled child is reported to Core exactly once.
    request(&mut db, json!({"op":"cancel","id":turn}))?;
    let fault = crate::fault::EngineFault::new(
        "engine",
        crate::fault::Stage::Provider,
        crate::fault::FaultCode::CancelRequested,
        "operator cancelled",
        crate::fault::FaultIds::turn(RUN, &turn),
    );
    crate::turn_settlement::finish(&mut db, RUN, &turn, crate::worker::AdapterOutcome::failure(fault))?;
    assert_eq!(
        count(
            &db,
            "SELECT count(*) FROM events WHERE run=? AND kind='agent.message'
               AND json_extract(payload,'$.from')='scout' AND json_extract(payload,'$.to')='core'
               AND json_extract(payload,'$.settlement_cause')='cancelled'"
        )?,
        1
    );
    assert_eq!(count(&db, "SELECT count(*) FROM inbox WHERE run=? AND recipient='core'")?, 1);
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='input.withdrawn'")?, 1);
    assert_eq!(count(&db, "SELECT count(*) FROM events WHERE run=? AND kind='input.steered'")?, 0);
    Ok(())
}
