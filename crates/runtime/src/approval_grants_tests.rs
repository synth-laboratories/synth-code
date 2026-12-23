//! SUB-583 and SYN-6659: standing approvals and beta grants on the journal writer.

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
    assert!(active(&journal.run)?.is_empty());
    Ok(())
}

#[test]
fn a_stale_digest_sets_no_grant() -> Result<()> {
    let mut journal = scratch("stale")?;
    propose(&mut journal, "e1")?;
    assert!(approve(&mut journal, "e1", &"0".repeat(64), ApprovalScope::Tool).is_err());
    assert_eq!(count(&journal, GRANT_SET)?, 0);
    assert!(active(&journal.run)?.is_empty());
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

/// The auto-approve mode stays out of the public edition: its refusal leaves the card undecided.
#[cfg(feature = "public-edition")]
#[test]
fn the_public_edition_refuses_an_all_grant_and_leaves_the_card_waiting() -> Result<()> {
    let mut journal = scratch("public-all")?;
    let first = propose(&mut journal, "e1")?;
    let refused = approve(&mut journal, "e1", &first, ApprovalScope::All).err().context("refused")?;
    assert!(refused.to_string().contains("approval_grant_unavailable"), "{refused}");
    assert_eq!(phase(&journal, "e1")?, "proposed");
    assert_eq!(count(&journal, GRANT_SET)?, 0);
    Ok(())
}

/// Pins the edition decision (`OFFER` in `standing.rs`): the public build neither offers, records
/// nor honors a standing approval, and one plain approval still works.
#[cfg(feature = "public-edition")]
#[test]
fn the_public_edition_has_no_standing_approvals() -> Result<()> {
    let mut journal = scratch("public-tool")?;
    let run = journal.run.clone();
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    assert_eq!(standing::of(&journal.db, &run, "c1")?, Standing::EditionExcluded);
    let refused = approve(&mut journal, "c1", &first, ApprovalScope::Tool).err().context("refused")?;
    assert!(refused.to_string().contains("approval_grant_unavailable"), "{refused}");
    assert_eq!(phase(&journal, "c1")?, "proposed");
    assert_eq!(count(&journal, GRANT_SET)?, 0);
    let rule = Rule::Tool { tool: "create_file".into(), expires_at: u64::MAX };
    activate(&run, Recorded::New(ActiveGrant { seq: 1, rule, effect: "c1".into() }));
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    assert_eq!(phase(&journal, "c1")?, "proposed");
    approve(&mut journal, "c1", &first, ApprovalScope::Once)?;
    assert_eq!(actor(&journal, "c1")?, "local_owner");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_command_that_writes_hooks_through_a_link_is_the_owners() -> Result<()> {
    let mut journal = scratch("source-link")?;
    let run = journal.run.clone();
    // The project stands beside the journal's folder, which is the owner's under every name.
    let project = journal.directory.with_extension("project");
    std::fs::create_dir_all(project.join(".git/hooks"))?;
    std::fs::create_dir_all(project.join("out"))?;
    std::os::unix::fs::symlink(".git/hooks", project.join("scripts"))?;
    journal.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?1)", [project.to_string_lossy()])?;
    for (effect, writes, standing) in [("c1", "out", Standing::Allowed), ("c2", "scripts", Standing::ChangesAuthority)] {
        propose(&mut journal, effect)?;
        let card = format!(r#"{{"command":{{"argv":["make"]}},"writes":["{writes}"],"network":"off"}}"#);
        journal.db.execute("UPDATE effects SET body=?2 WHERE id=?1", [effect, &card])?;
        journal.db.execute("UPDATE file_actions SET action=?2 WHERE id=?1", [effect, &serde_json::to_string(&Action::CommandRun)?])?;
        assert_eq!(standing::of(&journal.db, &run, effect)?, standing, "{writes}");
    }
    std::fs::remove_dir_all(&project)?;
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_card_that_writes_synth_codes_own_state_is_the_owners() -> Result<()> {
    let mut journal = scratch("own-state")?;
    let run = journal.run.clone();
    // The project holds this runtime's state, as a project that is the home folder does.
    let project = std::env::temp_dir();
    let state = journal.directory.strip_prefix(&project)?.to_string_lossy().into_owned();
    journal.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?1)", [project.to_string_lossy()])?;
    let mut cards = 0;
    for (path, standing) in [
        (format!("{state}/new.json"), Standing::ChangesAuthority),
        (format!("{state}-notes.txt"), Standing::Allowed),
    ] {
        for action in [Action::Create, Action::Replace, Action::CommandRun] {
            cards += 1;
            let effect = format!("c{cards}");
            propose(&mut journal, &effect)?;
            let card = format!(r#"{{"command":{{"argv":["make"]}},"writes":["{path}"],"network":"off"}}"#);
            journal.db.execute("UPDATE effects SET name=?2,body=?3 WHERE id=?1", [&effect, &path, &card])?;
            journal.db.execute("UPDATE file_actions SET action=?2 WHERE id=?1", [&effect, &serde_json::to_string(&action)?])?;
            assert_eq!(standing::of(&journal.db, &run, &effect)?, standing, "{action:?} {path}");
        }
    }
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn the_source_edition_offers_a_standing_approval() -> Result<()> {
    let mut journal = scratch("source-tool")?;
    let run = journal.run.clone();
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    assert_eq!(standing::of(&journal.db, &run, "c1")?, Standing::Allowed);
    approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    assert_eq!(active(&run)?.len(), 1);
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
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
    // The automatic use is journaled as the standing approval's, the first card as the owner's.
    assert_eq!(actor(&journal, "c1")?, "local_owner");
    assert_eq!(actor(&journal, "c2")?, GRANT_ACTOR);
    Ok(())
}

/// A standing approval for `create_file` set on card `c1`.
fn standing_create_file(label: &str) -> Result<Scratch> {
    let mut journal = scratch(label)?;
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    Ok(journal)
}

fn create(journal: &mut Scratch, effect: &str) -> Result<()> {
    propose(journal, effect)?;
    from_tool(journal, effect, "create_file")
}

fn cleared_reason(journal: &Scratch) -> Result<String> {
    Ok(journal.db.query_row(
        "SELECT json_extract(payload,'$.reason') FROM events WHERE run=?1 AND kind=?2 ORDER BY seq DESC LIMIT 1",
        params![journal.run, GRANT_CLEARED],
        |row| row.get(0),
    )?)
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn a_standing_approval_expires_and_its_next_card_waits() -> Result<()> {
    let mut journal = standing_create_file("expiry")?;
    let run = journal.run.clone();
    let Rule::Tool { expires_at, .. } = active(&run)?.first().context("grant")?.rule.clone() else {
        anyhow::bail!("a standing approval names a tool");
    };
    assert!(expires_at <= now()?.saturating_add(STANDING_APPROVAL_SECONDS));
    create(&mut journal, "c2")?;
    assert!(approve_covered_at(&mut journal.db, &run, None, expires_at)?.is_empty());
    assert_eq!(phase(&journal, "c2")?, "proposed");
    assert_eq!(cleared_reason(&journal)?, "expired");
    assert!(active(&run)?.is_empty());
    // Recorded once: nothing is left to expire.
    assert!(approve_covered_at(&mut journal.db, &run, None, expires_at)?.is_empty());
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn a_standing_approval_is_in_force_until_the_second_it_expires() -> Result<()> {
    let mut journal = standing_create_file("in-force")?;
    let run = journal.run.clone();
    let Rule::Tool { expires_at, .. } = active(&run)?.first().context("grant")?.rule.clone() else {
        anyhow::bail!("a standing approval names a tool");
    };
    create(&mut journal, "c2")?;
    assert_eq!(approve_covered_at(&mut journal.db, &run, None, expires_at - 1)?, ["c2"]);
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn one_standing_approval_ends_without_the_others() -> Result<()> {
    let mut journal = standing_create_file("revoke-one")?;
    let second = propose(&mut journal, "r1")?;
    from_tool(&journal, "r1", "replace_file")?;
    let reply = approve(&mut journal, "r1", &second, ApprovalScope::Tool)?;
    let replace = reply["grant"]["seq"].as_u64().context("seq")?;
    let run = journal.run.clone();
    assert!(send(&mut journal, Command::ClearGrants { grant: Some(1) }).is_err());
    assert_eq!(active(&run)?.len(), 2);
    assert_eq!(send(&mut journal, Command::ClearGrants { grant: Some(replace) })?["cleared"], 1);
    let left = active(&run)?;
    assert_eq!(left.len(), 1);
    assert!(left.first().context("left")?.rule.names("create_file"));
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn a_tool_keeps_one_standing_approval_and_its_expiry() -> Result<()> {
    let mut journal = standing_create_file("one-per-tool")?;
    let run = journal.run.clone();
    let before = serde_json::to_string(&active(&run)?)?;
    let second = propose(&mut journal, "c2")?;
    from_tool(&journal, "c2", "create_file")?;
    approve(&mut journal, "c2", &second, ApprovalScope::Tool)?;
    assert_eq!(serde_json::to_string(&active(&run)?)?, before);
    assert_eq!(count(&journal, GRANT_SET)?, 1);
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn a_target_the_owner_refused_waits_for_the_owner() -> Result<()> {
    let mut journal = scratch("refused")?;
    let refused = propose(&mut journal, "keep")?;
    send(&mut journal, Command::Deny { effect: "keep".into(), digest: refused })?;
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    // The same file again, with other content: a new card for the target the owner refused.
    send(&mut journal, Command::Propose {
        cause: Some(1), action: Action::Create, before: None,
        effect: "again".into(), name: "keep.txt".into(), content: "y".into(),
    })?;
    from_tool(&journal, "again", "create_file")?;
    create(&mut journal, "other")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["other"]);
    assert_eq!(phase(&journal, "again")?, "proposed");
    // The owner's own later yes to that file settles it: later cards for it are covered again.
    let digest = digest("keep.txt", "y")?;
    approve(&mut journal, "again", &digest, ApprovalScope::Once)?;
    assert_eq!(standing::of(&journal.db, &run, "again")?, Standing::Allowed);
    Ok(())
}

#[test]
#[cfg_attr(feature = "public-edition", ignore = "SUB-583: not offered in the public edition")]
fn a_cleared_grant_approves_nothing() -> Result<()> {
    let mut journal = scratch("clear")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::Tool)?;
    let cleared = send(&mut journal, Command::ClearGrants { grant: None })?;
    assert_eq!(cleared["cleared"], 1);
    assert_eq!(cleared_reason(&journal)?, "owner");
    assert!(active(&journal.run)?.is_empty());
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    propose(&mut journal, "e2")?;
    let run = journal.run.clone();
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    assert_eq!(phase(&journal, "e2")?, "proposed");
    // Clearing with nothing in force records nothing.
    assert_eq!(send(&mut journal, Command::ClearGrants { grant: None })?["cleared"], 0);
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
    assert!(active(&run)?.is_empty());
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    Ok(())
}

#[test]
fn a_standing_approval_covers_its_tool_only_where_the_card_allows() -> Result<()> {
    let tool = Rule::Tool { tool: "create_file".into(), expires_at: 1 };
    assert!(tool.covers("create_file", || Ok(Standing::Allowed))?);
    assert!(!tool.covers("replace_file", || Ok(Standing::Allowed))?);
    assert!(!tool.covers("create_file", || Ok(Standing::Credential))?);
    assert!(Rule::All.covers("script_launch", || Ok(Standing::Spends))?);
    Ok(())
}
