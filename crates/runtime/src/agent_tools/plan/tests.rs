use super::*;
use crate::tool_registry::{ToolRegistry, ToolSurface};
use anyhow::Context;

const RUN: &str = "plan-test";
const TURN: &str = "first";
const START: &str = r#"{"goal":"Compare policies","steps":[{"title":"Freeze worlds","status":"done"},{"title":"Run baseline","status":"in_progress"}]}"#;

struct Store(std::path::PathBuf);
impl Drop for Store {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn journal() -> Result<(Store, Connection)> {
    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let root = Store(std::env::temp_dir().join(format!("sc-plan-{}-{nonce}", std::process::id())));
    std::fs::create_dir_all(&root.0)?;
    let mut db = crate::journal::open(&root.0)?;
    let tx = db.transaction()?;
    for run in [RUN, "other"] {
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
        crate::journal::append_test_fact(&tx, run, "run.started", 0, ())?;
    }
    tx.execute("INSERT INTO turns VALUES(?1,?2,'core',1,NULL)", params![RUN, TURN])?;
    tx.commit()?;
    Ok((root, db))
}

fn report(tx: &Transaction, cause: i64, call_id: &str, arguments: &str) -> Result<ToolDispatch> {
    let step = StepContext { run: RUN, identity: "plan-test/first", step: 0, turn: TURN, actor: "core", cause };
    let call = ToolCall { name: UPDATE.name, call_id, arguments };
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(tx, &step, &call)
}

#[test]
fn a_real_tool_call_is_idempotent_scoped_and_survives_reopen() -> Result<()> {
    let (dir, mut db) = journal()?;
    let tx = db.transaction()?;
    let goal = set_goal(&tx, RUN, "  Compare two frozen policies  ", 0)?;
    assert!(goal.revision > 0);
    let first = report(&tx, goal.revision, "a", START)?;
    assert!(matches!(first, ToolDispatch::Completed { .. }), "{first:?}");
    assert_eq!(report(&tx, goal.revision, "a", START)?, first);
    assert_eq!(report(&tx, goal.revision, "b", START)?, first);
    let saved = latest(&tx, RUN)?;
    assert_eq!(saved.revision, goal.revision + 1);
    assert_eq!(latest(&tx, "other")?.revision, 0);
    tx.commit()?;
    drop(db);
    let mut reopened = crate::journal::open(&dir.0)?;
    let tx = reopened.transaction()?;
    let restored = latest(&tx, RUN)?;
    let plan = restored.plan.context("saved plan")?;
    assert_eq!(plan.goal, "Compare two frozen policies");
    assert!(plan.pinned);
    assert_eq!(plan.steps.len(), 2);
    let mut input = String::new();
    append_context(&tx, RUN, &mut input)?;
    assert!(input.contains("Freeze worlds"));
    assert!(set_goal(&tx, RUN, "New question", goal.revision).is_err());
    let clear = set_goal(&tx, RUN, "", restored.revision)?;
    assert!(clear.plan.is_none());
    assert!(clear.revision > saved.revision);
    assert_eq!(set_goal(&tx, RUN, "", restored.revision)?.revision, clear.revision);
    assert!(latest(&tx, RUN)?.plan.is_none());
    Ok(())
}

#[test]
fn a_new_goal_invalidates_even_a_late_answer_from_an_old_turn() -> Result<()> {
    let (_dir, mut db) = journal()?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO jobs VALUES(?1,?2,1,'rev','fixture','running')", params![RUN, TURN])?;
    let changed = set_goal(&tx, RUN, "Find a counterexample", 0)?;
    let result = report(&tx, changed.revision + 1, "late", START)?;
    assert!(matches!(result, ToolDispatch::RefusedWith { .. }));
    assert_eq!(latest(&tx, RUN)?.revision, changed.revision);
    Ok(())
}

#[test]
fn a_finished_unpinned_plan_is_history_and_does_not_prompt_a_new_turn() -> Result<()> {
    let (_dir, mut db) = journal()?;
    let tx = db.transaction()?;
    let finished = START.replace("in_progress", "done");
    assert!(matches!(report(&tx, 1, "a", &finished)?, ToolDispatch::Completed { .. }));
    let mut input = String::new();
    append_context(&tx, RUN, &mut input)?;
    assert!(input.is_empty());
    assert!(latest(&tx, RUN)?.plan.is_some());
    Ok(())
}

#[test]
fn invalid_reports_do_not_replace_the_current_goal() -> Result<()> {
    let (_dir, mut db) = journal()?;
    let tx = db.transaction()?;
    assert!(set_goal(&tx, RUN, "x\nfake", 0).is_err());
    assert!(set_goal(&tx, RUN, &"é".repeat(RUN_GOAL_CHARS_MAX + 1), 0).is_err());
    let pinned = set_goal(&tx, RUN, &"é".repeat(RUN_GOAL_CHARS_MAX), 0)?;
    for bad in [
        START.replace("done", "in_progress"),
        START.replace("done", "verified"),
        START.replace("Freeze worlds", "bad\\nname"),
        START.replace("Freeze worlds", " "),
        START.replace("Freeze worlds", &"A".repeat(RUN_PLAN_TITLE_CHARS_MAX + 1)),
        START.replace("\"goal\"", "\"pinned\":true,\"goal\""),
        r#"{"goal":"x","steps":[]}"#.to_owned(),
    ] {
        let result = report(&tx, pinned.revision, "bad", &bad)?;
        assert!(matches!(result, ToolDispatch::RefusedWith { .. } | ToolDispatch::Refused { .. }), "{result:?}");
    }
    let step = StepContext { run: RUN, identity: "plan-test/first", step: 0, turn: TURN, actor: "advisor", cause: 1 };
    let call = ToolCall { name: UPDATE.name, call_id: "side", arguments: START };
    assert_eq!(update(&tx, &step, &call)?, refused(ToolRefusalCode::ToolNotGranted));
    assert_eq!(latest(&tx, RUN)?.revision, pinned.revision);
    Ok(())
}

#[test]
fn research_requires_an_idle_core_and_the_current_owner_revision() -> Result<()> {
    use crate::turn_settlement::steering::Author;
    let (_dir, mut db) = journal()?;
    let tx = db.transaction()?;
    let input: crate::protocol::OwnerInput = serde_json::from_str(
        r#"{"id":"compare","target":"core","parts":[{"type":"text","text":"Compare arms"}],"research_revision":0}"#,
    )?;
    assert_eq!(input.research_revision, Some(0));
    let request = input.submission;
    assert!(begin_research(&tx, RUN, &request, Author::OutsideAgent, 0).is_err());
    let mut wrong = request.clone();
    wrong.target.0 = "manager".to_owned();
    assert!(begin_research(&tx, RUN, &wrong, Author::Owner, 0).is_err());
    wrong = request.clone();
    wrong.parts.extend(request.parts.clone());
    assert!(begin_research(&tx, RUN, &wrong, Author::Owner, 0).is_err());
    begin_research(&tx, RUN, &request, Author::Owner, 0)?;
    let revision = latest(&tx, RUN)?.revision;
    assert!(begin_research(&tx, RUN, &request, Author::Owner, 0).is_err());
    assert_eq!(pinned_goal(&tx, RUN)?.as_deref(), Some("Compare arms"));
    assert_eq!(latest(&tx, RUN)?.revision, revision);
    tx.execute("INSERT INTO jobs VALUES(?1,?2,1,'rev','fixture','running')", params![RUN, TURN])?;
    assert!(begin_research(&tx, RUN, &request, Author::Owner, revision).is_err());
    assert_eq!(latest(&tx, RUN)?.revision, revision);
    let mut context = String::new();
    append_context(&tx, RUN, &mut context)?;
    assert!(!context.contains(RESEARCH_INSTRUCTIONS));
    tx.rollback()?;
    assert!(pinned_goal(&db, RUN)?.is_none());
    Ok(())
}

// Test the journaled tool offer, without a provider or a command executor.
fn research_offer(db: &Connection, reservation: i64, step: u32) -> Result<(Vec<&'static str>, String)> {
    let mut tools = vec![];
    for name in ["command_run", UPDATE.name] {
        tools.push(crate::tool_registry::FunctionTool {
            kind: "function",
            name,
            description: "",
            parameters: serde_json::from_str("{}")?,
            strict: true,
        });
    }
    let mut instructions = String::new();
    research_step(db, RUN, reservation, step, &mut tools, &mut instructions)?;
    Ok((tools.iter().map(|t| t.name).collect(), instructions))
}

const INVALID: &str = r#"{"status":"refused","code":"tool_arguments_invalid"}"#;

fn owner_input(tx: &Transaction, mut fields: serde_json::Value) -> Result<i64> {
    fields["id"] = serde_json::json!("trial");
    fields["from"] = serde_json::json!("owner");
    fields["parts"] = serde_json::json!([{"type":"text","text":"Compare arms"}]);
    crate::journal::append_test_fact(tx, RUN, "input.received", 1, fields)
}

fn first_calls(tx: &Transaction, input: i64, outcomes: &[&str]) -> Result<i64> {
    use crate::journal::append_test_fact;
    let reservation = append_explicit(
        tx, RUN, "turn.reserved", input, serde_json::json!({"role":"core","id":TURN}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(TURN),
            subject: SubjectId::Turn(TURN),
            turn: Some(TURN),
            kind_version: 1,
        },
    )?;
    let start = append_test_fact(tx, RUN, "step.requested", reservation, serde_json::json!({"step":0}))?;
    let end = append_test_fact(tx, RUN, "step.answered", start, serde_json::json!({"step":0}))?;
    tx.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq)
         VALUES(?1,?2,0,'first','call','closed',?3,?4)",
        params![RUN, TURN, start, end],
    )?;
    for (index, output) in outcomes.iter().enumerate() {
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,output)
             VALUES(?1,?2,0,?3,?4,'command_run','{}','settled',?5)",
            params![RUN, TURN, index, format!("call-{index}"), output],
        )?;
    }
    Ok(reservation)
}

#[test]
fn a_new_research_submission_can_repair_one_invalid_call_and_resume_after_restart() -> Result<()> {
    let (dir, mut db) = journal()?;
    let config = r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#;
    db.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", params![RUN, config])?;
    let request = r#"{"id":"trial","target":"core","parts":[{"type":"text","text":"Compare arms"}],"research_revision":0}"#;
    for _ in 0..2 {
        let input: crate::protocol::OwnerInput = serde_json::from_str(request)?;
        crate::input_queue::submit_checked(
            &mut db, RUN, input.submission, input.sender, None, input.research_revision, input.research_sample,
        )?;
    }
    let tx = db.transaction()?;
    let (count, received, protocol): (i64, i64, u8) = tx.query_row(
        "SELECT count(*),max(seq),json_extract(payload,'$.research_protocol')
         FROM events WHERE run=? AND kind='input.received'",
        [RUN], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    assert_eq!((count, protocol), (1, RESEARCH_PROTOCOL));
    let reservation = first_calls(&tx, received, &[INVALID])?;
    assert_eq!(research_offer(&tx, reservation, 0)?, (vec![UPDATE.name], RESEARCH_OPENING.to_owned()));
    let retry = research_offer(&tx, reservation, 1)?;
    assert_eq!(retry, (vec![UPDATE.name], RESEARCH_REPAIR.to_owned()));
    let (tools, instructions) = research_offer(&tx, reservation, 2)?;
    assert_eq!(tools, ["command_run", UPDATE.name]);
    assert!(instructions.starts_with(RESEARCH_INSTRUCTIONS) && instructions.ends_with(RESEARCH_INTERPRETATION));

    let second = crate::journal::append_test_fact(&tx, RUN, "step.requested", reservation, serde_json::json!({"step":1}))?;
    tx.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?1,?2,1,'second','retry','requested',?3)",
        params![RUN, TURN, second],
    )?;
    set_goal(&tx, RUN, "Revised goal", latest(&tx, RUN)?.revision)?;
    tx.commit()?;
    drop(db);
    let reopened = crate::journal::open(&dir.0)?;
    assert_eq!(research_offer(&reopened, reservation, 1)?, retry);
    Ok(())
}

#[test]
fn a_refusal_does_not_reopen_a_completed_mixed_pending_or_replaced_plan() -> Result<()> {
    use crate::journal::append_test_fact;
    use serde_json::json;
    let (_dir, mut db) = journal()?;
    let payload = json!({"target":"core","research_revision":0,"research_protocol":RESEARCH_PROTOCOL});
    let done = r#"{"status":"complete"}"#;
    let denied = r#"{"status":"refused","code":"tool_not_granted"}"#;
    for outcomes in [&[][..], &[done][..], &[denied], &[INVALID, done], &[INVALID, INVALID]] {
        let tx = db.transaction()?;
        let input = owner_input(&tx, payload.clone())?;
        let reservation = first_calls(&tx, input, outcomes)?;
        assert_eq!(research_offer(&tx, reservation, 1)?.0, ["command_run", UPDATE.name]);
        tx.rollback()?;
    }
    for state in ["changed", "planned", "effect", "waiting"] {
        let tx = db.transaction()?;
        let input = owner_input(&tx, payload.clone())?;
        let reservation = first_calls(&tx, input, &[INVALID])?;
        match state {
            "changed" => { set_goal(&tx, RUN, "Other goal", 0)?; }
            "planned" => { append_test_fact(&tx, RUN, "plan.updated", reservation, json!({}))?; }
            "effect" => { tx.execute("UPDATE turn_step_calls SET effect_id='a' WHERE run=?", [RUN])?; }
            _ => { tx.execute("UPDATE turn_step_calls SET state='awaiting_approval' WHERE run=?", [RUN])?; }
        }
        assert_eq!(research_offer(&tx, reservation, 1)?.0, ["command_run", UPDATE.name], "{state}");
        tx.rollback()?;
    }
    Ok(())
}

#[test]
fn ordinary_inputs_and_previous_research_contracts_keep_their_tool_offers() -> Result<()> {
    use serde_json::json;
    let (_dir, mut db) = journal()?;
    for (payload, expected) in [
        (json!({"target":"core","research_revision":0}), RESEARCH_INSTRUCTIONS),
        (json!({"target":"core","research_protocol":RESEARCH_PROTOCOL}), ""),
        (json!({"target":"core","research_revision":true,"research_protocol":RESEARCH_PROTOCOL}), ""),
        (json!({"target":"manager","research_revision":0,"research_protocol":RESEARCH_PROTOCOL}), ""),
    ] {
        let tx = db.transaction()?;
        let input = owner_input(&tx, payload)?;
        let reservation = first_calls(&tx, input, &[INVALID])?;
        assert_eq!(research_offer(&tx, reservation, 1)?, (vec!["command_run", UPDATE.name], expected.to_owned()));
        let mut tools = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).definitions()?;
        tools.retain(|tool| tool.name != UPDATE.name);
        let mut instructions = String::new();
        let count = tools.len();
        research_step(&tx, RUN, reservation, 0, &mut tools, &mut instructions)?;
        assert!(instructions.is_empty() && tools.len() == count);
        tx.rollback()?;
    }
    Ok(())
}
