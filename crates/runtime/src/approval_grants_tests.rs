//! SYN-6659: session approval grants on the journal writer.

use super::*;
use crate::files::Action;
use crate::protocol::{Command, Request};
#[expect(clippy::disallowed_types, reason = "inspect encoded command replies in tests")]
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::sync::atomic::{AtomicUsize, Ordering};

struct Scratch {
    directory: std::path::PathBuf,
    db: Connection,
    run: String,
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.directory);
    }
}

/// A fresh journal and run; runs are unique because grants are process-wide by run.
fn scratch(label: &str) -> Result<Scratch> {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let id = NEXT.fetch_add(1, Ordering::Relaxed);
    let directory = std::env::temp_dir().join(format!("grants-{label}-{}-{id}", std::process::id()));
    std::fs::create_dir_all(&directory)?;
    let db = crate::journal::open(&directory)?;
    let mut scratch = Scratch { directory, db, run: format!("grants-{label}-{id}") };
    send(&mut scratch, Command::Start)?;
    Ok(scratch)
}

#[expect(clippy::disallowed_types, reason = "inspect encoded command replies in tests")]
fn send(scratch: &mut Scratch, command: Command) -> Result<Value> {
    crate::journal::apply(
        &mut scratch.db,
        Request { version: 1, viewer: None, run: scratch.run.clone(), command },
    )
}

fn digest(name: &str, content: &str) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&(name, content))?)))
}

fn propose(scratch: &mut Scratch, effect: &str) -> Result<String> {
    let name = format!("{effect}.txt");
    send(scratch, Command::Propose {
        cause: Some(1),
        action: Action::Create,
        before: None,
        effect: effect.into(),
        name: name.clone(),
        content: "x".into(),
    })?;
    digest(&name, "x")
}

#[expect(clippy::disallowed_types, reason = "inspect encoded command replies in tests")]
fn approve(scratch: &mut Scratch, effect: &str, digest: &str, scope: ApprovalScope) -> Result<Value> {
    send(scratch, Command::Approve { effect: effect.into(), digest: digest.into(), scope })
}

fn phase(scratch: &Scratch, effect: &str) -> Result<String> {
    Ok(scratch.db.query_row(
        "SELECT phase FROM effects WHERE run=?1 AND id=?2",
        params![scratch.run, effect],
        |row| row.get(0),
    )?)
}

fn actor(scratch: &Scratch, effect: &str) -> Result<String> {
    Ok(scratch.db.query_row(
        "SELECT json_extract(payload,'$.actor') FROM events WHERE run=?1 AND kind='effect.approved'
           AND json_extract(payload,'$.effect')=?2",
        params![scratch.run, effect],
        |row| row.get(0),
    )?)
}

fn count(scratch: &Scratch, kind: &str) -> Result<i64> {
    Ok(scratch.db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
        params![scratch.run, kind],
        |row| row.get(0),
    )?)
}

/// Map an owner card to a step call's tool, as a turn-proposed card has.
fn from_tool(scratch: &Scratch, effect: &str, tool: &str) -> Result<()> {
    scratch.db.execute_batch("PRAGMA foreign_keys=OFF")?;
    scratch.db.execute(
        "INSERT INTO turn_step_calls VALUES(?1,'turn',0,(SELECT count(*) FROM turn_step_calls),?2,?3,'{}','awaiting_approval',?2,NULL)",
        params![scratch.run, effect, tool],
    )?;
    Ok(())
}

#[test]
fn approve_once_sets_no_grant() -> Result<()> {
    let mut journal = scratch("once")?;
    let first = propose(&mut journal, "e1")?;
    let reply = approve(&mut journal, "e1", &first, ApprovalScope::Once)?;
    assert!(reply.get("grant").is_none());
    assert_eq!(count(&journal, GRANT_SET)?, 0);
    assert!(active(&journal.run).is_empty());
    Ok(())
}

#[test]
fn a_stale_digest_sets_no_grant() -> Result<()> {
    let mut journal = scratch("stale")?;
    propose(&mut journal, "e1")?;
    assert!(approve(&mut journal, "e1", &"0".repeat(64), ApprovalScope::All).is_err());
    assert_eq!(count(&journal, GRANT_SET)?, 0);
    assert!(active(&journal.run).is_empty());
    assert_eq!(phase(&journal, "e1")?, "proposed");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn an_all_grant_approves_queued_and_later_cards_as_session_grant() -> Result<()> {
    let mut journal = scratch("all")?;
    let first = propose(&mut journal, "e1")?;
    propose(&mut journal, "queued")?;
    let reply = approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    assert_eq!(reply["grant"]["rule"], "all");
    assert_eq!(reply["grant"]["effect"], "e1");
    assert_eq!(actor(&journal, "e1")?, "local_owner");
    assert_eq!(count(&journal, GRANT_SET)?, 1);
    propose(&mut journal, "later")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["queued", "later"]);
    assert_eq!(actor(&journal, "queued")?, GRANT_ACTOR);
    assert_eq!(actor(&journal, "later")?, GRANT_ACTOR);
    // Approved and not yet applied is no longer a first decision: never approved twice.
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_tool_grant_approves_only_that_tools_cards() -> Result<()> {
    let mut journal = scratch("tool")?;
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    let reply = approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    assert_eq!(reply["grant"]["rule"], "tool");
    assert_eq!(reply["grant"]["tool"], "create_file");
    propose(&mut journal, "c2")?;
    from_tool(&journal, "c2", "create_file")?;
    propose(&mut journal, "r1")?;
    from_tool(&journal, "r1", "replace_file")?;
    propose(&mut journal, "o1")?;
    let run = journal.run.clone();
    // One step proposed both tools: only the granted one applies; `only` scopes it to the turn.
    let turn = ["c2".to_owned(), "r1".to_owned()];
    assert_eq!(approve_covered(&mut journal.db, &run, Some(&turn))?, ["c2"]);
    assert_eq!(phase(&journal, "r1")?, "proposed");
    assert_eq!(phase(&journal, "o1")?, "proposed");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_cleared_grant_approves_nothing() -> Result<()> {
    let mut journal = scratch("clear")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    let cleared = send(&mut journal, Command::ClearGrants)?;
    assert_eq!(cleared["cleared"], 1);
    assert!(active(&journal.run).is_empty());
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    propose(&mut journal, "e2")?;
    let run = journal.run.clone();
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    assert_eq!(phase(&journal, "e2")?, "proposed");
    // Clearing with nothing in force records nothing.
    assert_eq!(send(&mut journal, Command::ClearGrants)?["cleared"], 0);
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    Ok(())
}

#[test]
fn a_grant_from_an_earlier_process_is_closed_and_never_honored() -> Result<()> {
    let mut journal = scratch("restart")?;
    propose(&mut journal, "e1")?;
    let run = journal.run.clone();
    let tx = journal.db.transaction()?;
    crate::journal::append_test_fact(
        &tx,
        &run,
        GRANT_SET,
        1,
        GrantSet { rule: Rule::All, effect: "e1", instance: "1-earlier" },
    )?;
    tx.commit()?;
    close_stale(&mut journal.db)?;
    let reason: String = journal.db.query_row(
        "SELECT json_extract(payload,'$.reason') FROM events WHERE run=?1 AND kind=?2",
        params![run, GRANT_CLEARED],
        |row| row.get(0),
    )?;
    assert_eq!(reason, "restart");
    // Idempotent: a second startup closes nothing more.
    close_stale(&mut journal.db)?;
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    assert!(active(&run).is_empty());
    #[cfg(not(feature = "public-edition"))]
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    Ok(())
}

#[test]
fn rules_cover_their_tool_or_everything() {
    let tool = Rule::Tool { tool: "create_file".into() };
    assert!(tool.covers("create_file"));
    assert!(!tool.covers("replace_file"));
    assert!(Rule::All.covers("script_launch"));
}
