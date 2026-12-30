use super::*;
use crate::{files::Action, journal::Fact};
use anyhow::anyhow;
#[expect(
    clippy::disallowed_types,
    reason = "inspect encoded journal receipts in tests"
)]
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
};
use tokio::sync::Barrier;

const RUN: &str = "writer-tests";
const RUN_STARTED: (&str, i64) = ("run.started", 0);
const SOURCE_REGISTERED: (&str, i64) = ("source.registered", 1);

#[expect(
    clippy::disallowed_types,
    reason = "asserts the public event-page wire shape"
)]
fn assert_prefix(page: &Value, expected: &[(&str, i64)]) -> Result<()> {
    let events = page["events"].as_array().context("missing events")?;
    assert_eq!(page["head"], expected.len());
    assert_eq!(page["cursor"], expected.len());
    assert_eq!(events.len(), expected.len());
    for (index, (event, (kind, cause))) in events.iter().zip(expected).enumerate() {
        assert_eq!(event["seq"], index + 1);
        assert_eq!(event["kind"], *kind);
        assert_eq!(event["cause"], *cause);
        if *kind == "source.registered" {
            assert_eq!(event["payload"]["source"], "native-tanha");
        }
        if *kind == "source.fact" {
            assert_eq!(event["payload"]["source"], "native-tanha");
            assert_eq!(event["payload"]["kind"], crate::surface::native::CONSTRAINT);
        }
    }
    Ok(())
}

struct TestDirectory(PathBuf);

impl TestDirectory {
    fn create() -> Result<Self> {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        // Another test can be moving this process between folders that it then deletes.
        let path = std::env::temp_dir().join(format!(
            "journal-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path)?;
        Ok(Self(path))
    }
}

impl Drop for TestDirectory {
    fn drop(&mut self) {
        if let Err(error) = fs::remove_dir_all(&self.0) {
            eprintln!("journal_test_cleanup_failed: {error}");
        }
    }
}

fn request(command: Command) -> Request {
    Request {
        version: 1,
        viewer: None,
        run: RUN.into(),
        command,
    }
}

fn record(id: &str, cause: i64) -> Command {
    Command::Record {
        id: id.into(),
        kind: Fact::Constraint,
        cause,
        summary: "same content for idempotent retry".into(),
    }
}

fn events() -> Command {
    Command::Events {
        after: 0,
        limit: Some(100),
    }
}

#[expect(
    clippy::disallowed_types,
    reason = "drives the journal through serialized command replies"
)]
async fn ask(journal: &Journal, command: Command) -> Result<Value> {
    call(journal, Dispatch::Request(request(command)), true)
        .await?
        .into_wire()
}

#[test]
fn failed_append_rolls_back_event_and_cursor_within_group() -> Result<()> {
    let directory = TestDirectory::create()?;
    let mut db = journal::open(&directory.0)?;
    db.execute_batch(
            "CREATE TRIGGER reject_fact BEFORE INSERT ON facts WHEN NEW.id IN ('reject-first','reject-after')
             BEGIN SELECT RAISE(ABORT, 'planted_fact_failure'); END;",
        )?;
    let (results, changed) = commit_batch(
        &mut db,
        vec![
            request(Command::Start),
            request(record("reject-first", 1)),
            request(record("first", 1)),
            request(record("reject-after", 3)),
            request(record("first", 1)),
            request(record("successor", 3)),
        ],
    )?;
    assert!(changed);
    let [
        start,
        rejected_first,
        first,
        rejected_after,
        retry,
        successor,
    ] = results.as_slice()
    else {
        return Err(anyhow!("unexpected result count"));
    };
    assert_eq!(start.as_ref().ok().map(|v| v.seq), Some(1));
    assert_eq!(first.as_ref().ok().map(|v| v.seq), Some(3));
    for rejected in [rejected_first, rejected_after] {
        assert!(
            rejected
                .as_ref()
                .is_err_and(|err| err.to_string() == "planted_fact_failure")
        );
    }
    assert_eq!(first.as_ref().ok(), retry.as_ref().ok());
    assert_eq!(successor.as_ref().ok().map(|v| v.seq), Some(4));
    let page = journal::read(&db, request(events()))?.into_wire()?;
    let expected = [
        RUN_STARTED,
        SOURCE_REGISTERED,
        ("source.fact", 1),
        ("source.fact", 3),
    ];
    assert_prefix(&page, &expected)?;
    assert_eq!(page["events"][2]["payload"]["payload"]["id"], "first");
    assert_eq!(page["events"][3]["payload"]["payload"]["id"], "successor");

    // The cursor is reconstructed from durable events when the writer reopens the WAL.
    drop(db);
    let mut reopened = journal::open(&directory.0)?;
    let (next, changed) = commit_batch(&mut reopened, vec![request(record("after-restart", 4))])?;
    assert!(changed);
    assert_eq!(next[0].as_ref().ok().map(|v| v.seq), Some(5));
    let page = journal::read(&reopened, request(events()))?.into_wire()?;
    assert_prefix(
        &page,
        &[
            expected[0],
            expected[1],
            expected[2],
            expected[3],
            ("source.fact", 4),
        ],
    )?;
    assert_eq!(
        page["events"][4]["payload"]["payload"]["id"],
        "after-restart"
    );
    Ok(())
}

#[test]
fn queued_approval_keeps_its_place_between_append_groups() -> Result<()> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    let (writer, mailbox) = mpsc::channel(WRITER_MAILBOX);
    let name = "effect.txt";
    let content = "approved replacement";
    let digest = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&(name, content))?)
    );
    let commands = [
        Command::Start,
        record("before-proposal", 1),
        Command::Propose {
            cause: Some(3),
            action: Action::Create,
            before: None,
            effect: "effect".into(),
            name: name.into(),
            content: content.into(),
        },
        Command::Approve {
            effect: "effect".into(),
            digest: digest.clone(),
            scope: Default::default(),
        },
        record("after-approval", 5),
    ];
    let mut replies = Vec::new();
    for command in commands {
        let (reply, result) = oneshot::channel();
        writer.try_send(JournalMessage::command(
            Dispatch::Request(request(command)),
            reply,
        ))?;
        replies.push(result);
    }
    let lanes = EffectLanes::new(writer.downgrade());
    drop(writer);
    // Prequeue commands to exercise the same bounded batch drain as the daemon.
    write_loop(
        db,
        mailbox,
        CommitHints::default(),
        crate::surface::Feed::default(),
        lanes,
    );
    let receipts = replies
        .into_iter()
        .map(|result| result.blocking_recv()??.into_wire())
        .collect::<Result<Vec<_>>>()?;
    assert_eq!(receipts[3]["approved_digest"], digest);
    assert_eq!(receipts[1]["seq"], 3);
    assert_eq!(receipts[4]["seq"], 6);
    let reopened = Connection::open(directory.0.join("journal.sqlite"))?;
    let page = journal::read(&reopened, request(events()))?.into_wire()?;
    assert_prefix(
        &page,
        &[
            RUN_STARTED,
            SOURCE_REGISTERED,
            ("source.fact", 1),
            ("effect.proposed", 3),
            ("effect.approved", 4),
            ("source.fact", 5),
        ],
    )?;
    assert_eq!(page["events"][3]["payload"]["effect"], "effect");
    assert_eq!(page["events"][4]["payload"]["effect"], "effect");
    assert_eq!(
        page["events"][5]["payload"]["payload"]["id"],
        "after-approval"
    );
    Ok(())
}

#[tokio::test]
async fn commit_hint_and_reply_follow_fsync_while_wal_readers_make_progress() -> Result<()> {
    let directory = TestDirectory::create()?;
    let writer = journal::open(&directory.0)?;
    let hints = CommitHints::default();
    let mut wake = hints.subscribe();
    let (journal, writer_task) = Journal::start(writer, &directory.0, hints)?;
    ask(&journal, Command::Start).await?;
    wake.changed().await?;

    let mut lock = Connection::open(directory.0.join("journal.sqlite"))?;
    let stall = lock.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (reply, mut result) = oneshot::channel();
    journal.writer.try_send(JournalMessage::command(
        Dispatch::Request(request(record("queued", 1))),
        reply,
    ))?;
    let page = timeout(Duration::from_secs(1), ask(&journal, events())).await??;
    assert_prefix(&page, &[RUN_STARTED])?;
    assert!(!wake.has_changed()?);
    assert!(matches!(
        result.try_recv(),
        Err(oneshot::error::TryRecvError::Empty)
    ));

    stall.rollback()?;
    timeout(Duration::from_secs(2), wake.changed()).await??;
    let after_wake = ask(&journal, events()).await?;
    assert_prefix(
        &after_wake,
        &[RUN_STARTED, SOURCE_REGISTERED, ("source.fact", 1)],
    )?;
    assert_eq!(
        after_wake["events"][2]["payload"]["payload"]["id"],
        "queued"
    );
    let committed = timeout(Duration::from_secs(2), result).await???.into_wire()?;
    assert_eq!(committed["seq"], after_wake["head"]);

    // The idempotent receipt survives retries and creates no second notification.
    assert_eq!(ask(&journal, record("queued", 1)).await?, committed);
    assert!(!wake.has_changed()?);
    assert_eq!(ask(&journal, events()).await?, after_wake);
    drop(journal);
    writer_task.await?;
    Ok(())
}

/// 07B: the approval is refused, yet its `effect.approval.refused` fact is committed: open
/// clients hear of it at once, not with the next unrelated commit.
#[tokio::test]
async fn a_refused_approval_publishes_the_fact_it_committed() -> Result<()> {
    let directory = TestDirectory::create()?;
    let hints = CommitHints::default();
    let mut wake = hints.subscribe();
    let (journal, writer_task) = Journal::start(journal::open(&directory.0)?, &directory.0, hints)?;
    ask(&journal, Command::Start).await?;
    let mut digests = Vec::new();
    for (effect, content) in [("narrow", "Taxes are excluded."), ("broader", "Totals revised.")] {
        let command = serde_json::from_value(serde_json::json!({
            "op": "propose", "cause": 1, "action": "create", "before": null,
            "effect": effect, "name": "refused-approval-hint.txt", "content": content,
        }))?;
        let proposed = ask(&journal, command).await?;
        digests.push(proposed["digest"].as_str().context("missing digest")?.to_owned());
    }
    wake.borrow_and_update();
    let approve = serde_json::from_value(serde_json::json!({
        "op": "approve", "effect": "narrow", "digest": digests[0],
    }))?;
    assert!(ask(&journal, approve).await.is_err(), "a replaced proposal was approved");
    assert!(wake.has_changed()?, "the refusal waits for the next commit");
    let page = ask(&journal, events()).await?;
    let last = page["events"].as_array().and_then(|events| events.last()).context("missing events")?;
    assert_eq!(last["kind"], "effect.approval.refused");
    drop(journal);
    writer_task.await?;
    Ok(())
}

#[tokio::test]
async fn writer_task_stays_in_custody_until_queued_work_commits() -> Result<()> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    let (journal, mut writer_task) = Journal::start(db, &directory.0, CommitHints::default())?;
    ask(&journal, Command::Start).await?;

    let mut lock = Connection::open(directory.0.join("journal.sqlite"))?;
    let stall = lock.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (reply, result) = oneshot::channel();
    journal.writer.try_send(JournalMessage::command(
        Dispatch::Request(request(record("on-shutdown", 1))),
        reply,
    ))?;
    drop(journal);
    assert!(
        timeout(Duration::from_millis(100), &mut writer_task)
            .await
            .is_err()
    );
    stall.rollback()?;
    timeout(Duration::from_secs(2), writer_task).await??;

    let page = journal::read(&lock, request(events()))?.into_wire()?;
    assert_prefix(&page, &[RUN_STARTED, SOURCE_REGISTERED, ("source.fact", 1)])?;
    assert_eq!(page["events"][2]["payload"]["payload"]["id"], "on-shutdown");
    assert_eq!(result.await??.into_wire()?["seq"], page["head"]);
    Ok(())
}

#[tokio::test]
async fn concurrent_callers_see_complete_prefixes_and_keep_causal_order() -> Result<()> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    let (journal, writer_task) = Journal::start(db, &directory.0, CommitHints::default())?;
    ask(&journal, Command::Start).await?;

    let barrier = std::sync::Arc::new(Barrier::new(3));
    let mut writers = tokio::task::JoinSet::new();
    for lane in 0..3 {
        let journal = journal.clone();
        let barrier = barrier.clone();
        writers.spawn(async move {
            barrier.wait().await;
            let mut cause = 1;
            for index in 0..10 {
                let id = format!("lane-{lane}-{index}");
                let result = ask(&journal, record(&id, cause)).await?;
                let seq = result["seq"].as_i64().context("missing seq")?;
                let page = ask(&journal, events()).await?;
                assert_eq!(page["cursor"], page["head"]);
                let rows = page["events"].as_array().context("missing events")?;
                assert!(rows.len() >= seq as usize);
                let row = &rows[seq as usize - 1];
                assert_eq!(row["cause"], cause);
                assert_eq!(row["seq"], seq);
                assert_eq!(row["kind"], "source.fact");
                assert_eq!(row["payload"]["payload"]["id"], id);
                cause = seq;
            }
            Ok::<_, anyhow::Error>(())
        });
    }
    while let Some(result) = writers.join_next().await {
        result??;
    }
    let final_page = ask(&journal, events()).await?;
    let rows = final_page["events"].as_array().context("missing events")?;
    assert_eq!(rows.len(), 32);
    assert_eq!(final_page["head"], rows.len());
    assert_eq!(final_page["cursor"], rows.len());
    assert_eq!(rows[0]["kind"], RUN_STARTED.0);
    assert_eq!(rows[0]["cause"], RUN_STARTED.1);
    assert_eq!(rows[1]["kind"], SOURCE_REGISTERED.0);
    assert_eq!(rows[1]["cause"], SOURCE_REGISTERED.1);
    assert_eq!(rows[1]["payload"]["source"], "native-tanha");
    for (index, event) in rows.iter().enumerate() {
        assert_eq!(event["seq"], index + 1);
        if index >= 2 {
            assert_eq!(event["kind"], "source.fact");
            assert_eq!(event["payload"]["source"], "native-tanha");
        }
    }
    drop(journal);
    writer_task.await?;
    Ok(())
}

fn create_digest(name: &str, content: &str) -> Result<String> {
    Ok(format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&(name, content))?)
    ))
}

fn propose(effect: &str, name: &str, content: &str) -> Command {
    Command::Propose {
        cause: Some(3),
        action: Action::Create,
        before: None,
        effect: effect.into(),
        name: name.into(),
        content: content.into(),
    }
}

/// Seeds e1..e3 proposed, e2 approved, e3 denied; returns the closed journal directory.
fn seeded_approvals() -> Result<TestDirectory> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    let (writer, mailbox) = mpsc::channel(WRITER_MAILBOX);
    let commands = [
        Command::Start,
        record("before-proposal", 1),
        propose("e1", "one.txt", "a"),
        propose("e2", "two.txt", "bb"),
        propose("e3", "three.txt", "ccc"),
        Command::Approve {
            effect: "e2".into(),
            digest: create_digest("two.txt", "bb")?,
            scope: Default::default(),
        },
        Command::Deny {
            effect: "e3".into(),
            digest: create_digest("three.txt", "ccc")?,
        },
    ];
    let mut replies = Vec::new();
    for command in commands {
        let (reply, result) = oneshot::channel();
        writer.try_send(JournalMessage::command(
            Dispatch::Request(request(command)),
            reply,
        ))?;
        replies.push(result);
    }
    let lanes = EffectLanes::new(writer.downgrade());
    drop(writer);
    write_loop(
        db,
        mailbox,
        CommitHints::default(),
        crate::surface::Feed::default(),
        lanes,
    );
    for result in replies {
        result.blocking_recv()??;
    }
    Ok(directory)
}

#[test]
fn approvals_pending_effects_carry_shape_in_journal_order() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let view = journal::read(&db, request(Command::OwnerView { checkpoint_id: None }))?
        .into_wire()?;
    let pending = view["pending_effects"].as_array().context("pending")?;
    assert_eq!(pending.len(), 2);
    assert_eq!(pending[0]["effect_id"], "e1");
    assert_eq!(pending[0]["path"], "one.txt");
    assert_eq!(pending[0]["action"], "create");
    assert_eq!(pending[0]["bytes"], 1);
    assert_eq!(pending[0]["phase"], "proposed");
    assert_eq!(pending[0]["tool"], "owner_edit");
    assert_eq!(pending[0]["persons_alone"], false);
    assert!(pending[0]["step"].is_null());
    assert!(pending[0]["call_id"].is_null());
    assert_eq!(pending[0]["run"], RUN);
    assert_eq!(pending[0]["digest"], create_digest("one.txt", "a")?);
    assert!(pending[0]["proposed_at"].is_string());
    assert_eq!(pending[1]["effect_id"], "e2");
    assert_eq!(pending[1]["phase"], "approved");
    assert!(pending[0]["proposed_seq"].as_u64() < pending[1]["proposed_seq"].as_u64());
    Ok(())
}

#[test]
fn approvals_pending_step_call_effect_shows_call_tool_step_and_id() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    db.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?1,'t1',2,'d','k','answered',1)",
        [RUN],
    )?;
    db.execute(
        "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
         VALUES(?1,'t1',2,0,'call-7','replace_file','{}','awaiting_approval','e1')",
        [RUN],
    )?;
    let view = journal::read(&db, request(Command::OwnerView { checkpoint_id: None }))?
        .into_wire()?;
    let pending = view["pending_effects"].as_array().context("pending")?;
    assert_eq!(pending.len(), 2);
    assert_eq!(pending[0]["effect_id"], "e1");
    assert_eq!(pending[0]["tool"], "replace_file");
    assert_eq!(pending[0]["step"], 2);
    assert_eq!(pending[0]["call_id"], "call-7");
    assert_eq!(pending[0]["turn"], "t1");
    assert_eq!(pending[1]["tool"], "owner_edit");
    let list = journal::read(&db, request(Command::ApprovalsList { after: None, limit: 10 }))?
        .into_wire()?;
    let listed = list["pending"].as_array().context("listed")?;
    assert_eq!(listed[0]["tool"], "replace_file");
    assert_eq!(listed[0]["call_id"], "call-7");
    Ok(())
}

#[test]
fn approvals_decision_facts_carry_actor_time_digest_path() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let page = journal::read(&db, request(events()))?.into_wire()?;
    let events = page["events"].as_array().context("events")?;
    let approved = events
        .iter()
        .find(|event| event["kind"] == "effect.approved")
        .context("approved")?;
    assert_eq!(approved["payload"]["actor"], "local_owner");
    assert_eq!(approved["payload"]["digest"], create_digest("two.txt", "bb")?);
    assert_eq!(approved["payload"]["path"], "two.txt");
    assert!(approved["payload"]["at"].is_string());
    let denied = events
        .iter()
        .find(|event| event["kind"] == "effect.denied")
        .context("denied")?;
    assert_eq!(denied["payload"]["actor"], "local_owner");
    assert_eq!(denied["payload"]["path"], "three.txt");
    Ok(())
}

#[test]
fn approvals_list_reads_unattached_run_with_paging_and_refusals() -> Result<()> {
    let directory = seeded_approvals()?;
    // A fresh connection after the writer exits: the run is not attached.
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let list = |after, limit| {
        journal::read(&db, request(Command::ApprovalsList { after, limit }))
            .and_then(|reply| reply.into_wire())
    };
    let all = list(None, 50)?;
    assert_eq!(all["run"], RUN);
    assert_eq!(all["pending"].as_array().context("pending")?.len(), 2);
    let decisions = all["decisions"].as_array().context("decisions")?;
    assert_eq!(decisions.len(), 2);
    assert_eq!(decisions[0]["effect_id"], "e2");
    assert_eq!(decisions[0]["decision"], "approved");
    assert_eq!(decisions[0]["effect_state"]["phase"], "approved");
    assert_eq!(decisions[0]["effect_state"]["seq"], decisions[0]["seq"]);
    assert!(decisions[0]["effect_state"]["reason"].is_null());
    assert_eq!(decisions[1]["decision"], "denied");
    assert_eq!(decisions[1]["effect_state"]["phase"], "denied");
    assert_eq!(decisions[1]["actor"], "local_owner");
    assert!(all["next_after"].is_null());
    let recent = list(None, 1)?;
    assert_eq!(recent["decisions"][0]["effect_id"], "e3");
    let first = list(Some(0), 1)?;
    assert_eq!(first["decisions"][0]["effect_id"], "e2");
    let next = first["next_after"].as_u64().context("next_after")?;
    let second = list(Some(next), 1)?;
    assert_eq!(second["decisions"][0]["effect_id"], "e3");
    for limit in [0, crate::history_views::APPROVALS_PAGE_MAX + 1] {
        let refused = list(None, limit).err().context("limit refused")?;
        assert!(format!("{refused:#}").contains("invalid_page_limit"), "{refused:#}");
    }
    let unknown = journal::read(
        &db,
        Request {
            run: "no-such-run".into(),
            ..request(Command::ApprovalsList { after: None, limit: 10 })
        },
    )
    .err()
    .context("unknown run refused")?;
    assert!(!format!("{unknown:#}").is_empty());
    Ok(())
}

#[test]
fn approvals_list_wire_parses_from_op_json() -> Result<()> {
    let parsed: Command =
        serde_json::from_str(r#"{"op":"approvals.list","after":3,"limit":20}"#)?;
    assert!(matches!(parsed, Command::ApprovalsList { after: Some(3), limit: 20 }));
    let bad = serde_json::from_str::<Command>(r#"{"op":"approvals.list","limit":-1}"#);
    assert!(bad.is_err());
    Ok(())
}

#[test]
fn owner_view_context_usage_preserves_report_source_and_unknown_counts() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let view = || -> Result<_> {
        journal::read(&db, request(Command::OwnerView { checkpoint_id: None }))?
            .into_wire()
    };
    let initial = view()?;
    assert!(initial["context_usage"]["last_report"].is_null());
    assert!(initial["context_usage"]["reserved_context_bytes"].is_null());

    let seq = initial["cursor"].as_i64().context("owner view cursor")?;
    for (offset, kind, payload) in [
        (1, "turn.reserved", r#"{"role":"core","context_ref":{"bytes":555}}"#),
        (2, "turn.finished", r#"{"role":"core","usage":{"input_tokens":15,"output_tokens":4}}"#),
        (3, "turn.finished", r#"{"role":"side","usage":{"input_tokens":900}}"#),
    ] {
        db.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,?2,?3,0,?4)",
            rusqlite::params![RUN, seq + offset, kind, payload],
        )?;
    }
    let legacy = view()?;
    assert_eq!(legacy["context_usage"]["reserved_context_bytes"], 555);
    assert_eq!(legacy["context_usage"]["last_report"]["seq"], seq + 2);
    assert_eq!(legacy["context_usage"]["last_report"]["input_tokens"], 15);

    db.execute(
        "INSERT INTO turns(run,id,role,cause) VALUES(?1,'context-core','core',?2)",
        rusqlite::params![RUN, seq + 1],
    )?;
    db.execute(
        "INSERT INTO turn_steps
         (run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq,receipt)
         VALUES(?1,'context-core',0,'d','k','answered',?2,?3,?4)",
        rusqlite::params![
            RUN, seq + 3, seq + 4,
            r#"{"usage":{"input_tokens":70,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":false}}}"#,
        ],
    )?;
    db.execute(
        "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,?2,'step.answered',?3,'{}')",
        rusqlite::params![RUN, seq + 4, seq + 3],
    )?;
    let stepped = view()?;
    let report = &stepped["context_usage"]["last_report"];
    assert_eq!(report["seq"], seq + 4);
    assert_eq!(report["input_tokens"], 70);
    assert_eq!(report["cached_tokens"], 0);
    assert_eq!(report["output_tokens"], 9);
    assert!(report["reasoning_tokens"].is_null());

    // A later answer that was cut off has no count, and the older count is not its own.
    let finish = |offset: i64, payload: &str| -> Result<_> {
        db.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,?2,'turn.finished',0,?3)",
            rusqlite::params![RUN, seq + offset, payload],
        )?;
        Ok(view()?["context_usage"].clone())
    };
    assert!(stepped["context_usage"]["unreported"].is_null(), "the last answer has its count");
    let refused = finish(5, r#"{"role":"core","outcome":{"kind":"refused"}}"#)?;
    assert!(refused["unreported"].is_null(), "a refused turn asked nothing");
    let cut = finish(6, r#"{"role":"core","outcome":{"kind":"cancelled"},
        "completed_step_usage":{"failed_attempt_usage":"unavailable"}}"#)?;
    assert_eq!(cut["last_report"]["seq"], seq + 4);
    assert_eq!((&cut["unreported"]["seq"], &cut["unreported"]["outcome"]), (&(seq + 6).into(), &"cancelled".into()));
    let kept = finish(7, r#"{"role":"core","outcome":{"kind":"failed"},
        "completed_step_usage":{"failed_attempt_usage":"retained_in_completed_steps"}}"#)?;
    assert!(kept["unreported"].is_null(), "the failed request itself was counted");
    let counted = finish(8, r#"{"role":"core","outcome":{"kind":"completed"},"usage":{"input_tokens":80}}"#)?;
    assert!(counted["unreported"].is_null() && counted["last_report"]["input_tokens"] == 80);
    Ok(())
}

#[cfg(feature = "public-edition")]
#[test]
fn owner_view_public_side_roster_tracks_active_version_and_opt_out() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let view = || -> Result<_> {
        journal::read(&db, request(Command::OwnerView { checkpoint_id: None }))?.into_wire()
    };
    let mut profile: crate::profiles::Profile =
        serde_json::from_str(include_str!("../../../python/src/synth_code/starter.json"))?;
    db.execute(
        "INSERT INTO profiles VALUES(?1,?2,'side-roster',?3)",
        rusqlite::params![RUN, view()?["cursor"].as_i64(), serde_json::to_string(&profile)?],
    )?;

    let before_seed = view()?;
    let agents = before_seed["side_agents"].as_array().context("side agents")?;
    let names: Vec<_> = agents.iter().map(|agent| agent["name"].as_str()).collect();
    assert_eq!(names, [Some("manager"), Some("advisor"), Some("visualizer")]);
    assert_eq!(agents[0]["heartbeat"], "120s");
    assert_eq!(agents[0]["playbook"], "agent.playbook/manager");
    assert!(agents[1]["signals"].as_array().context("advisor signals")?.iter()
        .any(|signal| signal == "grade.recorded"));
    assert!(crate::profile_agents::store::active(&db, RUN)?.is_none());

    crate::wakes::policy::seed(&db, RUN)?;
    profile.agents = Some(Vec::new());
    let save = |profile: &crate::profiles::Profile| -> Result<()> {
        db.execute(
            "UPDATE profiles SET config=?1 WHERE run=?2",
            rusqlite::params![serde_json::to_string(profile)?, RUN],
        )?;
        Ok(())
    };
    save(&profile)?;
    assert_eq!(view()?["side_agents"], before_seed["side_agents"]);

    profile.subagents = Some(crate::profiles::PackSwitch::Off);
    save(&profile)?;
    assert_eq!(view()?["side_agents"], serde_json::json!([]));

    let mut viewer = request(Command::OwnerView { checkpoint_id: None });
    viewer.viewer = Some("roster-viewer".to_owned());
    assert!(journal::read(&db, viewer).is_err());
    Ok(())
}

#[test]
fn owner_view_context_lists_latest_turn_docs_per_role_and_turn_documents() -> Result<()> {
    let directory = seeded_approvals()?;
    let db = Connection::open(directory.0.join("journal.sqlite"))?;
    let view = || -> Result<_> {
        journal::read(&db, request(Command::OwnerView { checkpoint_id: None }))?.into_wire()
    };
    let initial = view()?;
    assert_eq!(initial["context_docs"], serde_json::json!([]));
    assert_eq!(initial["context_documents"], serde_json::json!([]));
    let agents = initial["side_agents"].as_array().context("side agents")?;
    if crate::edition::EDITION == crate::edition::Edition::Public {
        // This run has no enabled side-agent profile.
        assert!(agents.is_empty(), "unconfigured run listed side agents: {agents:?}");
    } else {
        let advisor = agents.iter().find(|agent| agent["name"] == "advisor").context("shipped advisor")?;
        assert_eq!(advisor["enabled"], true);
        assert_eq!(advisor["effort"], "medium");
        let planned = advisor["planned"].as_array().context("planned keys")?;
        assert!(planned.iter().any(|key| key == "effort"), "unenforced keys are named: {planned:?}");
        assert_eq!(advisor["context_doc"], "agents/advisor.md");
        assert!(advisor["signals"].as_array().is_some_and(|signals| !signals.is_empty()));
    }

    for (sha, body) in [("old", "old core doc"), ("core", "core doc body"), ("play", "lessons")] {
        db.execute("INSERT INTO blobs(sha256,body) VALUES(?1,?2)", rusqlite::params![sha, body.as_bytes()])?;
    }
    for (turn, ord, kind, role, path, origin, sha, state) in [
        ("t-old", 0, "role_doc", "core", "agents/core.md", "pack", Some("old"), "used"),
        // Read during t-old, while it was core's latest turn.
        ("t-old", 1, "guide", "core", "synth_code_plugins/glyph/skills/glyph-views/SKILL.md", "pack", Some("old"), "read"),
        ("t-new", 0, "role_doc", "core", "agents/core.md", "workspace", Some("core"), "used"),
        ("t-new", 1, "memory_index", "core", "MEMORY.md", "memory", None, "context_doc_missing"),
        ("t-adv", 0, "playbook", "advisor", "agent.playbook/advisor", "journal", Some("play"), "used"),
    ] {
        db.execute(
            "INSERT INTO turn_context_docs VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9)",
            rusqlite::params![RUN, turn, ord, kind, role, path, origin, sha, state],
        )?;
    }
    db.execute("INSERT INTO turn_context_playbooks VALUES(?1,'t-adv','advisor',3)", [RUN])?;
    db.execute(
        "INSERT INTO documents(scope,id,rev,kind,body,run,seq) VALUES(?1,'skill-rex',1,'skill.pin','{\"skill\":\"rex\"}',?1,1)",
        [RUN],
    )?;
    db.execute(
        "INSERT INTO documents(scope,id,rev,kind,body,run,seq) VALUES(?1,'skill-gone',1,'skill.pin','unpinned',?1,1)",
        [RUN],
    )?;

    let context = view()?;
    let docs = context["context_docs"].as_array().context("context docs")?;
    assert_eq!(docs.len(), 3, "only each role's latest turn: {docs:?}");
    assert_eq!(docs[0]["role"], "core");
    assert_eq!(docs[0]["origin"], "workspace");
    assert_eq!(docs[0]["bytes"], 13);
    assert_eq!(docs[1]["kind"], "memory_index");
    assert_eq!(docs[1]["state"], "context_doc_missing");
    assert!(docs[1]["bytes"].is_null());
    assert_eq!(docs[2]["role"], "advisor");
    assert_eq!(docs[2]["revision"], 3);
    let documents = context["context_documents"].as_array().context("context documents")?;
    assert_eq!(documents.len(), 1, "unpinned skills never reach a turn: {documents:?}");
    assert_eq!(documents[0]["id"], "skill-rex");
    assert_eq!(documents[0]["kind"], "skill.pin");
    assert_eq!(documents[0]["bytes"], 15);
    let subagents = &context["subagents"];
    assert_eq!(subagents["max_concurrent"], 4, "shipped [temper.roles.core]: {subagents}");
    assert_eq!(subagents["max_per_run"], 24);
    assert_eq!(subagents["max_turns"], 12);
    assert_eq!(subagents["nested_concurrent"], 0);
    assert_eq!(subagents["context_doc"], "agents/subagent.md");
    // SYN-6628: the guide catalog with run-wide reads, and every bundled pack's real state.
    let guides = context["guides"].as_array().context("guides")?;
    assert_eq!(guides.len(), crate::guides::catalog().count());
    let read: Vec<_> = guides.iter().filter(|guide| guide["read"] == true).map(|guide| guide["name"].clone()).collect();
    assert_eq!(read, ["glyph-views"], "a guide read in an earlier turn stays read this run");
    let views = guides.iter().find(|guide| guide["name"] == "glyph-views").context("glyph-views")?;
    assert_eq!(views["bytes"], crate::guides::find("glyph-views").context("catalog")?.bytes());
    assert_eq!(views["pack"], "glyph");
    assert_eq!((views["audience"].as_str(), views["tools"].as_array().is_some_and(|tools| !tools.is_empty())), (Some("agent"), true));
    let jobs = guides.iter().find(|guide| guide["name"] == "jobs").context("jobs")?;
    assert_eq!((jobs["audience"].as_str(), jobs["read"].as_bool()), (Some("operator"), Some(false)), "operator guides stay listed for the owner");
    let plugins = context["plugins"].as_array().context("plugins")?;
    let state = |name: &str| plugins.iter().find(|plugin| plugin["name"] == name).map(|plugin| plugin["state"].clone());
    for pack in crate::pack_activation::offered_packs() {
        let expected = if crate::pack_activation::DEFAULT_ON_PACKS.contains(&pack) {
            "environment_missing"
        } else {
            "off"
        };
        assert_eq!(state(pack), Some(serde_json::json!(expected)), "{pack}: unexpected default activation state");
    }
    assert_eq!(state("core"), Some(serde_json::json!("not_enableable")));
    assert_eq!(state("dspy"), Some(serde_json::json!("off")));
    assert_eq!(state("gepa-ai"), Some(serde_json::json!("off")));
    assert_eq!(state("tracepress"), Some(serde_json::json!("off")));
    let glyph = plugins.iter().find(|plugin| plugin["name"] == "glyph").context("glyph plugin")?;
    assert_eq!(glyph["guide"], "glyph");
    assert!(glyph["guides"].as_array().is_some_and(|guides| guides.iter().any(|guide| guide == "glyph-views")));
    assert!(!plugins.iter().any(|plugin| plugin["name"] == "temper"), "the runtime is no plugin");
    Ok(())
}

#[tokio::test]
async fn shutdown_and_checkpoint_truncates_wal_and_preserves_events() -> Result<()> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    let (actor, mut writer_task) = Journal::start(db, &directory.0, CommitHints::default())?;
    ask(&actor, Command::Start).await?;
    for index in 0..64 {
        ask(&actor, record(&format!("fact-{index}"), 1)).await?;
    }
    let wal_path = directory.0.join("journal.sqlite-wal");
    let before_len = fs::metadata(&wal_path).map(|m| m.len()).unwrap_or(0);
    assert!(before_len > 0, "expected non-empty WAL before clean shutdown");
    actor.shutdown_and_checkpoint(&mut writer_task).await;
    let after_len = fs::metadata(&wal_path).map(|m| m.len()).unwrap_or(0);
    assert_eq!(after_len, 0, "expected WAL to be absent or truncated to 0 bytes");
    assert!(!directory.0.join("journal.sqlite-shm").exists(), "expected -shm cleaned up on close");
    let check_db = Connection::open_with_flags(
        directory.0.join("journal.sqlite"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    let integrity: String = check_db.query_row("PRAGMA quick_check(1)", [], |row| row.get(0))?;
    assert_eq!(integrity, "ok");
    let count: i64 = check_db.query_row("SELECT count(*) FROM events WHERE run=?1", [RUN], |row| row.get(0))?;
    assert_eq!(count, 66);
    Ok(())
}

#[test]
fn final_checkpoint_sets_a_short_wait() -> Result<()> {
    let directory = TestDirectory::create()?;
    let db = journal::open(&directory.0)?;
    db.execute_batch("CREATE TABLE sample(n INTEGER); INSERT INTO sample VALUES(1);")?;
    let reader = Connection::open_with_flags(
        directory.0.join("journal.sqlite"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    reader.execute_batch("BEGIN")?;
    let count = |conn: &Connection| conn.query_row("SELECT count(*) FROM sample", [], |row| row.get::<_, i64>(0));
    assert_eq!(count(&reader)?, 1);
    db.execute_batch("INSERT INTO sample VALUES(2)")?;

    let (busy, frames, copied) = checkpoint_truncate(&db)?;
    let wait: i64 = db.pragma_query_value(None, "busy_timeout", |row| row.get(0))?;
    assert_eq!(wait, 500);
    assert_eq!(busy, 1);
    assert!(frames > copied && copied >= 0);
    assert_eq!(count(&reader)?, 1);
    reader.execute_batch("ROLLBACK")?;
    assert_eq!(checkpoint_truncate(&db)?, (0, 0, 0));
    assert_eq!(count(&reader)?, 2);
    Ok(())
}

#[test]
fn commands_that_wait_for_one_effect_are_bounded() {
    let (sender, _) = mpsc::channel(1);
    let mut lanes = EffectLanes::new(sender.downgrade());
    lanes.busy.entry(RUN.into()).or_default();
    let mut pending = Vec::new();
    for _ in 0..=WRITER_MAILBOX {
        let (reply, rx) = oneshot::channel();
        assert!(lanes.admit(request(Command::Describe), reply).is_none());
        pending.push(rx);
    }
    assert_eq!(lanes.busy[RUN].len(), WRITER_MAILBOX);
    assert!(matches!(pending[WRITER_MAILBOX].try_recv(), Ok(Err(_))));
}
