//! What Core reaches in a turn that a Manager message started.
use super::*;
use anyhow::Context as _;

/// Core's turn `TURN`, started by a Manager message.
fn manager_reservation(journal: &Journal, workspace_write: bool) -> Result<i64> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", rusqlite::params![RUN, TURN, journal.cause])?;
        let wake = append_test_fact(&tx, RUN, crate::wakes::WAKE_FIRED, journal.cause,
            serde_json::json!({"role":"core","key":crate::wakes::core_manager::KEY}))?;
        let reservation = crate::journal::append_explicit(&tx, RUN, "turn.reserved", wake,
            serde_json::json!({"id":TURN,"role":"core","workspace_write":workspace_write}),
            crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine,
                cause: crate::run_facts::CauseRef::Turn(TURN),
                subject: crate::run_facts::SubjectId::Turn(TURN),
                turn: Some(TURN),
                kind_version: 1,
            })?;
        tx.commit()?;
        Ok(reservation)
    })
}

#[tokio::test]
async fn a_turn_a_manager_message_started_reaches_only_the_project() -> Result<()> {
    let journal = journal("manager-turn-reach")?;
    let _workspace = bind_workspace(&journal)?;
    std::fs::write("notes/project.txt", "workspace evidence")?;
    std::os::unix::fs::symlink("/etc/hosts", "notes/link")?;
    let reservation = manager_reservation(&journal, true)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"manager wake"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    let mut adapter = FakeAdapter {
        script: vec![concat!(
            r#"{"call_id":"inside","name":"read_file","arguments":"{\"path\":\"notes/project.txt\"}"},"#,
            r#"{"call_id":"absolute","name":"count_bytes","arguments":"{\"path\":\"/etc/hosts\"}"},"#,
            r#"{"call_id":"parent","name":"read_file","arguments":"{\"path\":\"../outside.txt\"}"},"#,
            r#"{"call_id":"linked","name":"read_file","arguments":"{\"path\":\"notes/link\"}"},"#,
            r#"{"call_id":"delegate","name":"delegate_subagents","arguments":"{}"}"#,
        )],
        requests: Vec::new(),
    };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    drive(&journal.db, &registry, &spec, &mut adapter).await?;

    locked(&journal.db, |db| {
        let output = |call: &str| -> Result<String> {
            Ok(db.query_row("SELECT output FROM turn_step_calls WHERE run=? AND turn=? AND call_id=?",
                rusqlite::params![RUN, TURN, call], |row| row.get(0))?)
        };
        assert!(output("inside")?.contains("workspace evidence"));
        for call in ["absolute", "delegate"] {
            assert!(output(call)?.contains("manager_turn_reach"), "{call}: {}", output(call)?);
        }
        for call in ["parent", "linked"] {
            assert!(output(call)?.contains("refused"), "{call}: {}", output(call)?);
        }
        assert!(crate::wakes::core_manager::limits_reach(db, RUN, TURN)?);
        Ok(())
    })
}

#[test]
fn a_read_only_command_of_a_manager_turn_is_carded_with_project_reach() -> Result<()> {
    let journal = journal("manager-turn-command")?;
    let _workspace = bind_workspace(&journal)?;
    let reservation = manager_reservation(&journal, true)?;
    locked(&journal.db, |db| {
        let key = StepKey { run: RUN, turn: TURN, step: 0 };
        let identity = key.identity(db)?;
        let context = StepContext { run: RUN, identity: &identity, step: 0, turn: TURN, actor: "core", cause: reservation };
        let body = |call_id: &str, writes: &str| -> Result<String> {
            let tx = db.unchecked_transaction()?;
            let arguments = format!(r#"{{"argv":["ls"],"command":null,"cwd":".","timeout_seconds":10,"writes":{writes},"network":"off"}}"#);
            let call = ToolCall { call_id, name: "command_run", arguments: &arguments };
            let ToolDispatch::AwaitingApproval { effect_id, .. } = crate::command_run::propose(&tx, &context, &call)?
            else {
                anyhow::bail!("no card for {call_id}");
            };
            let preview = tx.query_row("SELECT body FROM effects WHERE run=?1 AND id=?2", [RUN, effect_id.as_str()],
                |row| row.get(0))?;
            tx.commit()?;
            Ok(preview)
        };
        assert!(body("reads", "[]")?.contains(r#""reach": "project""#));
        assert!(!body("writes", r#"["out"]"#)?.contains("reach"), "a card the owner decides keeps the usual reach");
        Ok(())
    })
}

/// The fact that `turn` read the message `input`, as `kind` of sender (`None`: the message is nowhere).
fn steered(tx: &Transaction<'_>, turn: &str, input: &str, sender: Option<crate::run_facts::ActorRef<'_>>) -> Result<()> {
    let fact = |kind: &str, cause: i64, actor: crate::run_facts::ActorRef<'_>| {
        crate::journal::append_explicit(tx, RUN, kind, cause, serde_json::json!({
            "id":input,"turn":turn,"target":"core","parts":[{"type":"text","text":"go on"}]}),
            crate::run_facts::FactMetadata {
                actor,
                cause: crate::run_facts::CauseRef::Turn(turn),
                subject: crate::run_facts::SubjectId::Input(input),
                turn: Some(turn),
                kind_version: 1,
            })
    };
    let cause = match sender {
        Some(actor) => fact("input.received", 1, actor)?,
        None => 1,
    };
    fact("input.steered", cause, crate::run_facts::ActorRef::Engine)?;
    Ok(())
}

#[test]
fn only_the_owners_own_message_lifts_the_limit() -> Result<()> {
    use crate::{run_facts::ActorRef, wakes::core_manager::limits_reach};
    let journal = journal("manager-turn-owner")?;
    manager_reservation(&journal, false)?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        for (input, sender) in [
            ("nobody", None),
            ("manager", Some(ActorRef::Agent("manager"))),
            ("engine", Some(ActorRef::Engine)),
        ] {
            steered(&tx, TURN, input, sender)?;
            assert!(limits_reach(&tx, RUN, TURN)?, "{input}");
        }
        // The owner's message in another turn is not one in this turn.
        steered(&tx, "another-turn", "elsewhere", Some(ActorRef::Owner))?;
        assert!(limits_reach(&tx, RUN, TURN)?);
        steered(&tx, TURN, "theirs", Some(ActorRef::Owner))?;
        assert!(!limits_reach(&tx, RUN, TURN)?);
        Ok(())
    })
}

#[test]
fn the_limit_outlasts_a_restart_and_goes_on_in_the_turn_of_a_failed_job() -> Result<()> {
    use crate::{run_facts::ActorRef, wakes::core_manager::limits_reach};
    let journal = journal("manager-turn-restart")?;
    manager_reservation(&journal, false)?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        // Two jobs failed: one launched in the limited turn, one in a turn of the owner's.
        for (job, launched_in, next) in [("a", TURN, "after-a"), ("b", "owners-turn", "after-b")] {
            let failed = append_test_fact(&tx, RUN, "job.failed", journal.cause, serde_json::json!({"job":job}))?;
            tx.execute(
                "INSERT INTO launcher_job_custody_v1(run,job,workspace,operation,request_sha256,custody_sha256,
                     bound_seq,terminal,terminal_seq,core_turn) VALUES(?1,?2,'w','o','r',?2,1,'{}',?3,?4)",
                rusqlite::params![RUN, job, failed, launched_in],
            )?;
            let wake = append_test_fact(&tx, RUN, crate::wakes::WAKE_FIRED, failed, serde_json::json!({
                "role":"core","key":crate::wakes::core_job_failure::KEY,
                "trigger":{"signal":{"kind":"job.failed","seq":failed}}}))?;
            crate::journal::append_explicit(&tx, RUN, "turn.reserved", wake, serde_json::json!({"id":next,"role":"core"}),
                crate::run_facts::FactMetadata {
                    actor: ActorRef::Engine,
                    cause: crate::run_facts::CauseRef::Turn(next),
                    subject: crate::run_facts::SubjectId::Turn(next),
                    turn: Some(next),
                    kind_version: 1,
                })?;
        }
        tx.commit()?;
        Ok(())
    })?;
    let mut again = crate::journal::open(&journal.dir)?;
    assert!(limits_reach(&again, RUN, TURN)?, "the same turn, after a restart");
    assert!(limits_reach(&again, RUN, "after-a")?, "the turn that goes on with the limited turn's job");
    assert!(!limits_reach(&again, RUN, "after-b")?);
    let tx = again.transaction()?;
    steered(&tx, TURN, "theirs", Some(ActorRef::Owner))?;
    assert!(!limits_reach(&tx, RUN, "after-a")?, "the owner took over the work before the job failed");
    Ok(())
}

#[test]
fn a_read_only_command_of_a_manager_turn_does_not_start_in_the_extra_folder() -> Result<()> {
    let journal = journal("manager-turn-folder")?;
    let _workspace = bind_workspace(&journal)?;
    // Not beside the journal: Synth Code's own state is never given.
    let folder = std::path::Path::new("/tmp").canonicalize()?.join(format!("manager-reach-{}", std::process::id()));
    std::fs::create_dir_all(&folder)?;
    let folder = folder.display().to_string();
    let reservation = manager_reservation(&journal, false)?;
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        crate::extra_folder::grant(&tx, RUN, &folder)?;
        let key = StepKey { run: RUN, turn: TURN, step: 0 };
        let identity = key.identity(&tx)?;
        let context = StepContext { run: RUN, identity: &identity, step: 0, turn: TURN, actor: "core", cause: reservation };
        let propose = |call_id: &str, writes: &[&str]| -> Result<ToolDispatch> {
            let arguments = serde_json::json!({"argv":["ls"],"command":null,"cwd":folder,"timeout_seconds":10,
                "writes":writes,"network":"off"}).to_string();
            crate::command_run::propose(&tx, &context, &ToolCall { call_id, name: "command_run", arguments: &arguments })
        };
        let ToolDispatch::RefusedWith { refusal, .. } = propose("reads", &[])? else { anyhow::bail!("a card was made") };
        assert_eq!(refusal.code, "manager_turn_reach");
        assert!(refusal.cause.contains(&folder) && refusal.cause.contains("until the owner sends a message"), "{}", refusal.cause);
        // The person decides a write there, as always.
        let out = format!("{folder}/out");
        assert!(matches!(propose("writes", &[&out])?, ToolDispatch::AwaitingApproval { .. }));
        steered(&tx, TURN, "theirs", Some(crate::run_facts::ActorRef::Owner))?;
        assert!(matches!(propose("owner", &[])?, ToolDispatch::AwaitingApproval { .. }), "the owner's turn has the folder");
        std::fs::remove_dir_all(&folder)?;
        Ok(())
    })
}

#[tokio::test]
async fn a_sensitive_file_of_a_manager_turn_waits_for_the_owners_yes() -> Result<()> {
    const SECRET: &str = "MADE_UP=marker-7c2\n";
    let journal = journal("manager-turn-credential")?;
    let _workspace = bind_workspace(&journal)?;
    std::fs::write(".env", SECRET)?;
    let reservation = manager_reservation(&journal, false)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"manager wake"}"#.to_owned())?;
    let mut adapter = FakeAdapter {
        script: vec![r#"{"call_id":"secret","name":"read_file","arguments":"{\"path\":\".env\"}"}"#],
        requests: Vec::new(),
    };
    let spec = StepTurn { cause: reservation, ..turn(&journal, &user) };
    let waiting = parked(drive(&journal.db, &ToolRegistry::new(ToolSurface::Workspace), &spec, &mut adapter).await?)?;
    assert_eq!(waiting.len(), 1);
    let approved = locked(&journal.db, |db| crate::approval_grants::approve_covered(db, RUN, None))?;
    assert!(approved.is_empty() && !adapter.requests.concat().contains("marker-7c2"));
    Ok(())
}

#[test]
fn an_outside_agents_steer_reaches_the_turn_and_does_not_lift_the_limit() -> Result<()> {
    use crate::{turn_settlement::{steer, steering::{self, Author}}, wakes::core_manager::limits_reach};
    let journal = journal("manager-turn-outside-agent")?;
    let reservation = manager_reservation(&journal, false)?;
    locked(&journal.db, |db| {
        db.execute("INSERT OR REPLACE INTO jobs VALUES(?1,?2,?3,'r1',?4,?5)", rusqlite::params![
            RUN, TURN, reservation, crate::roles::DispatchProvider::Inkling.id(),
            crate::turn_actor::JobPhase::Running.as_str()])?;
        for (operation, sender, limited) in [("agent", Author::OutsideAgent, true), ("person", Author::Owner, false)] {
            steer(db, RUN, TURN, operation, "Read the other folder too.", sender)?;
            let tx = db.transaction()?;
            let claimed = steering::claim(&tx, RUN, TURN)?.context("the steer is not delivered")?;
            assert_eq!(claimed.operation, operation);
            steering::acknowledge(&tx, RUN, TURN, operation, true)?;
            assert_eq!(limits_reach(&tx, RUN, TURN)?, limited, "{operation}");
            tx.commit()?;
        }
        // Who does not say who wrote a steer is the person's own client.
        let sent = |fields: &str| serde_json::from_str::<crate::protocol::Command>(
            &format!(r#"{{"op":"steer","id":"t","operation":"o","message":"m"{fields}}}"#));
        assert!(matches!(sent("")?, crate::protocol::Command::Steer { sender: Author::Owner, .. }));
        assert!(matches!(sent(r#","sender":"outside_agent""#)?, crate::protocol::Command::Steer { sender: Author::OutsideAgent, .. }));
        assert!(sent(r#","sender":"somebody""#).is_err());
        Ok(())
    })
}

#[test]
fn an_outside_agents_queued_input_does_not_lift_the_limit() -> Result<()> {
    use crate::{protocol::Command, turn_settlement::steering::Author, wakes::core_manager::limits_reach};
    let journal = journal("manager-turn-outside-input")?;
    manager_reservation(&journal, false)?;
    locked(&journal.db, |db| {
        db.execute("INSERT OR IGNORE INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", rusqlite::params![
            RUN, r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#])?;
        for (id, sender, limited) in [
            ("agent", r#","sender":"outside_agent""#, true),
            ("person", "", false),
        ] {
            let sent = format!(
                r#"{{"op":"submit_input","id":"{id}","target":"core","parts":[{{"type":"text","text":"go on"}}],"expected_turn_id":"{TURN}"{sender}}}"#
            );
            let Command::SubmitInput(input) = serde_json::from_str(&sent)? else { anyhow::bail!("not an input") };
            assert_eq!(input.sender == Author::Owner, !limited);
            crate::input_queue::submit_checked(
                db, RUN, input.submission, input.sender, None, input.research_revision, input.research_sample,
            )?;
            let tx = db.transaction()?;
            crate::journal::append_explicit(&tx, RUN, "input.steered", 1, serde_json::json!({"id":id}),
                crate::run_facts::FactMetadata {
                    actor: crate::run_facts::ActorRef::Engine,
                    cause: crate::run_facts::CauseRef::Turn(TURN),
                    subject: crate::run_facts::SubjectId::Input(id),
                    turn: Some(TURN),
                    kind_version: 1,
                })?;
            assert_eq!(limits_reach(&tx, RUN, TURN)?, limited, "{id}");
            tx.commit()?;
        }
        let unknown = r#"{"op":"submit_input","id":"a","target":"core","parts":[],"expected_turn_id":null,"other":1}"#;
        assert!(serde_json::from_str::<Command>(unknown).is_err());
        Ok(())
    })
}
