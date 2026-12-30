//! SYN-6435: a workspace `synth-code.toml` next to the journal changes delegation, depth and
//! mailbox behaviour on a real journal; each limit refuses typed.
use super::{initialize, request, reserve_provider_turn};
use crate::domain_refusal::DomainRefusalCode as Code;
use crate::node_actor::{MailboxMessage, NodeActor};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface};
use anyhow::{Context as _, Result};
use rusqlite::Connection;
use serde_json::json;
use std::path::PathBuf;

const PROVIDER: &str = "inkling-2-mini";
const RUN: &str = "routing";

struct Journal {
    db: Connection,
    _dir: PathBuf,
}

/// A file journal whose directory holds the shipped policy with each `(from, to)` applied.
fn journal(label: &str, overrides: &[(&str, &str)]) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "temper-limits-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut policy = include_str!("../../synth-code.toml").to_owned();
    for (from, to) in overrides {
        anyhow::ensure!(policy.matches(from).count() == 1, "anchor {from:?}");
        policy = policy.replacen(from, to, 1);
    }
    std::fs::write(dir.join("synth-code.toml"), policy)?;
    let mut db = initialize(Connection::open(dir.join("journal.sqlite"))?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":PROVIDER,"side":PROVIDER,"wake":"manual"}}),
    )?;
    reserve_provider_turn(&mut db, "core-turn", "core", PROVIDER)?;
    Ok(Journal { db, _dir: dir })
}

fn delegate(db: &mut Connection, actor: &str, call_id: &str, ids: &[&str]) -> Result<ToolDispatch> {
    let cause: i64 = db.query_row("SELECT seq FROM jobs WHERE run=? AND id='core-turn'", [RUN], |row| row.get(0))?;
    let assignments: Vec<_> = ids.iter().map(|id| json!({"id":id,"goal":"g"})).collect();
    let arguments = json!({ "assignments": assignments }).to_string();
    let step = StepContext { run: RUN, identity: "routing/core-turn", step: 0, turn: "core-turn", actor, cause };
    let call = ToolCall { call_id, name: "delegate_subagents", arguments: &arguments };
    let tx = db.transaction()?;
    let dispatched = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(&tx, &step, &call)?;
    tx.commit()?;
    Ok(dispatched)
}

fn refused(code: Code) -> ToolDispatch {
    ToolDispatch::Refused { code: ToolRefusalCode::Domain(code) }
}

fn completed(dispatch: &ToolDispatch) -> bool {
    matches!(dispatch, ToolDispatch::Completed { .. })
}

fn open_nodes(db: &Connection) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM nodes WHERE run=? AND state='open'", [RUN], |row| row.get(0))?)
}

#[test]
fn the_fifth_concurrent_subagent_is_refused_typed() -> Result<()> {
    let mut journal = journal("fifth", &[])?;
    for (i, id) in ["w0", "w1", "w2", "w3"].iter().enumerate() {
        assert!(completed(&delegate(&mut journal.db, "core", &format!("call-{i}"), &[id])?));
    }
    assert_eq!(delegate(&mut journal.db, "core", "call-4", &["w4"])?, refused(Code::AgentAssignmentLimit));
    assert_eq!(open_nodes(&journal.db)?, 4);
    Ok(())
}

#[test]
fn workspace_core_max_concurrent_subagents_changes_the_limit() -> Result<()> {
    let mut journal =
        journal("core-concurrent", &[("max_concurrent_subagents = 4", "max_concurrent_subagents = 2")])?;
    assert!(completed(&delegate(&mut journal.db, "core", "call-1", &["w0", "w1"])?));
    assert_eq!(delegate(&mut journal.db, "core", "call-2", &["w2"])?, refused(Code::AgentAssignmentLimit));
    Ok(())
}

#[test]
fn workspace_core_max_subagents_per_run_changes_the_limit() -> Result<()> {
    let mut journal = journal("per-run", &[("max_subagents_per_run = 24", "max_subagents_per_run = 2")])?;
    assert!(completed(&delegate(&mut journal.db, "core", "call-1", &["w0", "w1"])?));
    // Two open of four allowed concurrently: only the per-run cap refuses the third.
    assert_eq!(delegate(&mut journal.db, "core", "call-2", &["w2"])?, refused(Code::AgentAssignmentLimit));
    Ok(())
}

/// The shipped subagent limit is 0 (nested delegation off); the workspace may raise it to 2.
#[test]
fn workspace_subagent_max_concurrent_subagents_changes_the_limit() -> Result<()> {
    let mut shipped = journal("sub-shipped", &[])?;
    assert!(completed(&delegate(&mut shipped.db, "core", "call-1", &["scout"])?));
    assert_eq!(delegate(&mut shipped.db, "scout", "call-2", &["deep"])?, refused(Code::AgentAssignmentLimit));

    let mut raised = journal("sub-raised", &[("max_concurrent_subagents = 0", "max_concurrent_subagents = 2")])?;
    assert!(completed(&delegate(&mut raised.db, "core", "call-1", &["scout"])?));
    assert!(completed(&delegate(&mut raised.db, "scout", "call-2", &["d0", "d1"])?));
    assert_eq!(delegate(&mut raised.db, "scout", "call-3", &["d2"])?, refused(Code::AgentAssignmentLimit));
    Ok(())
}

#[test]
fn workspace_subagent_max_turns_refuses_a_subagent_past_its_turns() -> Result<()> {
    let mut journal = journal(
        "max-turns",
        &[("max_concurrent_subagents = 0", "max_concurrent_subagents = 2"), ("max_turns = 12", "max_turns = 1")],
    )?;
    assert!(completed(&delegate(&mut journal.db, "core", "call-1", &["scout"])?));
    // The scout's first turn is within max_turns = 1.
    assert!(completed(&delegate(&mut journal.db, "scout", "call-2", &["d0"])?));
    // A second scout turn passes it.
    journal.db.execute(
        "INSERT INTO module_jobs SELECT run,'scout-turn-2',role,cause,revision,state FROM module_jobs
         WHERE run=? AND role='scout' LIMIT 1",
        [RUN],
    )?;
    assert_eq!(delegate(&mut journal.db, "scout", "call-3", &["d1"])?, refused(Code::AgentAssignmentLimit));
    Ok(())
}

#[test]
fn workspace_max_agent_depth_changes_the_nesting_limit() -> Result<()> {
    let nested = [("max_concurrent_subagents = 0", "max_concurrent_subagents = 2")];
    let mut deep = journal("depth-shipped", &nested)?;
    assert!(completed(&delegate(&mut deep.db, "core", "call-1", &["scout"])?));
    assert!(completed(&delegate(&mut deep.db, "scout", "call-2", &["d0"])?));

    let mut shallow = journal("depth-one", &[nested[0], ("max_agent_depth = 4", "max_agent_depth = 1")])?;
    assert!(completed(&delegate(&mut shallow.db, "core", "call-1", &["scout"])?));
    assert_eq!(
        delegate(&mut shallow.db, "scout", "call-2", &["d0"])?,
        refused(Code::ParentClosedOrDepthExhausted)
    );
    Ok(())
}

fn queue(db: &mut Connection, event: i64) -> Result<()> {
    let tx = db.transaction()?;
    NodeActor { run: RUN, id: "core" }.deliver(&tx, event, MailboxMessage::Queue { text: "hello" })?;
    tx.commit()?;
    Ok(())
}

fn mailbox_refusal(error: &anyhow::Error) -> Option<(crate::fault::RefusalCode, &'static str)> {
    error.downcast_ref::<crate::fault::Refusal>().map(|refusal| (refusal.code, refusal.failed_check))
}

#[test]
fn workspace_mailbox_limits_change_queueing_and_delivery() -> Result<()> {
    let mut journal = journal(
        "mailbox",
        &[
            ("queued_messages_per_node = 32", "queued_messages_per_node = 2"),
            ("messages_per_turn = 8", "messages_per_turn = 1"),
        ],
    )?;
    queue(&mut journal.db, 1001)?;
    queue(&mut journal.db, 1002)?;
    let full = queue(&mut journal.db, 1003).err().context("the third message was queued")?;
    assert_eq!(
        mailbox_refusal(&full),
        Some((crate::fault::RefusalCode::Domain(Code::AgentMailboxFull), "queued_messages_lt"))
    );
    let tx = journal.db.transaction()?;
    assert_eq!(NodeActor { run: RUN, id: "core" }.pending(&tx)?.len(), 1);
    Ok(())
}

#[test]
fn workspace_waiting_wakes_per_node_changes_the_wake_limit() -> Result<()> {
    let mut journal = journal("wakes", &[("waiting_wakes_per_node = 8", "waiting_wakes_per_node = 1")])?;
    let wake = |db: &mut Connection, event: i64| -> Result<()> {
        let tx = db.transaction()?;
        NodeActor { run: RUN, id: "core" }.deliver(&tx, event, MailboxMessage::Wake { from: "core", text: "go" })?;
        tx.commit()?;
        Ok(())
    };
    let cause: i64 =
        journal.db.query_row("SELECT seq FROM jobs WHERE run=? AND id='core-turn'", [RUN], |row| row.get(0))?;
    wake(&mut journal.db, cause)?;
    // Refused on the count, before the second wake's cause is read.
    let full = wake(&mut journal.db, cause + 1).err().context("the second wake was not held")?;
    assert_eq!(
        mailbox_refusal(&full),
        Some((crate::fault::RefusalCode::Domain(Code::AgentMailboxFull), "waiting_wakes_lt"))
    );
    Ok(())
}

#[test]
fn an_out_of_bounds_workspace_value_fails_typed() -> Result<()> {
    let mut journal = journal("bounds", &[("max_concurrent_subagents = 4", "max_concurrent_subagents = 5")])?;
    let error = delegate(&mut journal.db, "core", "call-1", &["w0"]);
    let refusal = match error {
        Ok(ToolDispatch::Refused { code }) => code,
        other => anyhow::bail!("expected a typed refusal: {other:?}"),
    };
    assert_eq!(refusal, ToolRefusalCode::Domain(Code::TemperConfigOutOfBounds));
    Ok(())
}

fn reran_with_provider(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::temper_limits::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        // Other tests move this process into folders that they remove afterwards.
        .current_dir(std::env::temp_dir())
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

/// SYN-6598 (13443e55): delegated workers cannot fill the reserved monitor or Core slots,
/// a 10-assignment delegation is refused typed, and a capacity-blocked delegate at the head
/// of `module_jobs` never starves a separately requested monitor wake behind it.
#[test]
fn monitor_wake_claims_reserved_slot_without_head_of_line_starvation() -> Result<()> {
    if reran_with_provider("monitor_wake_claims_reserved_slot_without_head_of_line_starvation")? {
        return Ok(());
    }
    let mut journal = journal("monitor-slot", &[])?;
    // 10-assignment delegation is refused typed at batch admission before touching any slots.
    let ten = ["w0", "w1", "w2", "w3", "w4", "w5", "w6", "w7", "w8", "w9"];
    let refused = delegate(&mut journal.db, "core", "call-ten", &ten)?;
    assert_eq!(refused, ToolDispatch::Refused { code: ToolRefusalCode::Domain(Code::AgentAssignmentLimit) });

    // Delegate 1 child (`scout`) so `scout` is a real open delegated node, and ensure `core`
    // has no active turn (release `core-turn` to complete so we control exact active_workers).
    assert!(matches!(delegate(&mut journal.db, "core", "call-one", &["scout"])?, ToolDispatch::Completed { .. }));
    let (profile, _): (String, _) = {
        let tx = journal.db.transaction()?;
        crate::profiles::load_active(&tx, RUN)?
    };
    journal.db.execute("UPDATE jobs SET phase='complete' WHERE run=? AND id='core-turn'", [RUN])?;
    // Fill all 6 non-reserved worker slots (`worker_slots=8 - core=1 - monitor=1 = 6`).
    for idx in 0..6 {
        journal.db.execute(
            "INSERT INTO jobs VALUES(?1,?2,1,?3,?4,'running')",
            rusqlite::params![RUN, format!("busy-worker-{idx}"), profile, PROVIDER],
        )?;
    }
    // `scout`'s delegated wake is already Ready in `module_jobs` (inserted earlier -> lower rowid).
    // Queue a later non-core monitor wake (`origin: "monitor"`, role `"side"`) behind it.
    let tx = journal.db.transaction()?;
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
    let mon_seq = crate::advice::facts::wake_schedule(
        &tx,
        RUN,
        cause,
        "wake-monitor-1",
        crate::run_facts::ActorRef::Engine,
        crate::run_facts::CauseRef::System("monitor_test"),
        json!({"origin":"monitor","role":"side","id":"wake-monitor-1","goal":"check","source":cause,"profile":profile}),
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?1,'wake-monitor-1','side',?2,?3,'ready')",
        rusqlite::params![RUN, mon_seq, profile],
    )?;
    tx.commit()?;

    // At active_workers=6: `scout` (SlotClass::Worker, limit 6) is capacity-blocked, but
    // `composition::claim` MUST skip it and admit `wake-monitor-1` (SlotClass::Monitor, limit 7).
    let claimed = crate::composition::claim(&mut journal.db)?;
    let Some(crate::advice::jobs::Claim::Dispatch { id, .. }) = claimed else {
        anyhow::bail!("expected monitor wake to claim reserved slot 7");
    };
    assert_eq!(id, "wake-monitor-1");

    // Negative control: at active_workers=7, both the waiting delegate AND a second monitor
    // wake are refused for capacity while the 8th slot remains reserved for Core.
    let tx = journal.db.transaction()?;
    let mon2_seq = crate::advice::facts::wake_schedule(
        &tx,
        RUN,
        mon_seq,
        "wake-monitor-2",
        crate::run_facts::ActorRef::Engine,
        crate::run_facts::CauseRef::System("monitor_test"),
        json!({"origin":"monitor","role":"side","id":"wake-monitor-2","goal":"check2","source":mon_seq,"profile":profile}),
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?1,'wake-monitor-2','side',?2,?3,'ready')",
        rusqlite::params![RUN, mon2_seq, profile],
    )?;
    tx.commit()?;
    assert!(crate::composition::claim(&mut journal.db)?.is_none(), "slot 8 must remain free for Core");

    // Queue a Core wake and verify Core claims slot 8 immediately.
    let tx = journal.db.transaction()?;
    let core_seq = crate::advice::facts::wake_schedule(
        &tx,
        RUN,
        mon2_seq,
        "wake-core-8",
        crate::run_facts::ActorRef::Engine,
        crate::run_facts::CauseRef::System("monitor_test"),
        json!({"origin":"monitor","role":"core","id":"wake-core-8","goal":"summarize","source":mon2_seq,"profile":profile}),
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?1,'wake-core-8','core',?2,?3,'ready')",
        rusqlite::params![RUN, core_seq, profile],
    )?;
    tx.commit()?;
    let core_claimed = crate::composition::claim(&mut journal.db)?;
    assert!(matches!(core_claimed, Some(crate::advice::jobs::Claim::Dispatch { ref id, .. }) if id == "wake-core-8"));
    Ok(())
}
