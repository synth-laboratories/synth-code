//! SUB-583 and SYN-6659: standing approvals and beta grants on the journal writer.

use super::*;
use crate::effect_delivery::{intent_digest, operation_for};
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

/// Map an owner card to a step call of a Core turn, as a turn-proposed card has.
fn from_tool(scratch: &Scratch, effect: &str, tool: &str) -> Result<()> {
    asked_by(scratch, effect, tool, "core")
}

/// Map an owner card to a step call of `tool` in a turn of `agent`.
fn asked_by(scratch: &Scratch, effect: &str, tool: &str, agent: &str) -> Result<()> {
    let turn = format!("turn-{agent}");
    scratch.db.execute_batch("PRAGMA foreign_keys=OFF")?;
    scratch.db.execute("INSERT OR IGNORE INTO turns VALUES(?1,?2,?3,1,NULL)", params![scratch.run, turn, agent])?;
    scratch.db.execute(
        "INSERT INTO turn_step_calls
         VALUES(?1,?4,0,(SELECT count(*) FROM turn_step_calls),?2,?3,'{}','awaiting_approval',?2,NULL)",
        params![scratch.run, effect, tool, turn],
    )?;
    scratch.db.execute(
        "UPDATE effect_delivery SET turn=?3 WHERE run=?1 AND id=?2",
        params![scratch.run, effect, turn],
    )?;
    Ok(())
}

/// Whether a standing approval may decide the card, as `owner_view` tells the clients.
fn standing_of(scratch: &Scratch, effect: &str) -> Result<Standing> {
    let asker = holder::of(&scratch.db, &scratch.run, effect)?;
    standing::of(&scratch.db, &scratch.run, effect, &asker)
}

/// The facts that make `turn-core` a Core turn a Manager message started.
fn started_by_manager(scratch: &mut Scratch) -> Result<()> {
    let tx = scratch.db.transaction()?;
    let wake = crate::journal::append_test_fact(&tx, &scratch.run, crate::wakes::WAKE_FIRED, 1,
        serde_json::json!({"role":"core","key":crate::wakes::core_manager::KEY}))?;
    crate::journal::append_explicit(&tx, &scratch.run, "turn.reserved", wake,
        serde_json::json!({"id":"turn-core","role":"core"}),
        crate::run_facts::FactMetadata {
                actor: crate::run_facts::ActorRef::Engine,
                cause: crate::run_facts::CauseRef::Turn("turn-core"),
                subject: crate::run_facts::SubjectId::Turn("turn-core"),
                turn: Some("turn-core"),
                kind_version: 1,
            })?;
    tx.commit()?;
    Ok(())
}

#[test]
fn an_earlier_approval_does_not_reach_a_turn_a_manager_message_started() -> Result<()> {
    let mut journal = scratch("manager-reach")?;
    let first = propose(&mut journal, "e1")?;
    from_tool(&journal, "e1", "create_file")?;
    approve(&mut journal, "e1", &first, ApprovalScope::Tool)?;
    started_by_manager(&mut journal)?;
    propose(&mut journal, "e2")?;
    from_tool(&journal, "e2", "create_file")?;
    let run = journal.run.clone();
    assert!(approve_covered(&mut journal.db, &run, None)?.is_empty());
    assert_eq!(phase(&journal, "e2")?, "proposed");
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

#[cfg(not(feature = "public-edition"))]
const PAID_INDEX_TOOLS: [&str; 3] = ["index_search", "index_read_source", "index_deep_start"];

/// The text of one card for a connected tool, as an agent's turn writes it.
#[cfg(not(feature = "public-edition"))]
fn mcp_body(server: &str, tool: &str, workspace: &std::path::Path, turn: Option<String>) -> Result<String> {
    Ok(serde_json::to_string(&crate::mcp_bridge::WriteBody {
        pinned_class: None,
        server: server.into(),
        identity: "fixture".into(),
        tool: tool.into(),
        arguments: serde_json::value::to_raw_value(&serde_json::json!({}))?,
        summary: serde_json::json!({}),
        catalog_digest: "cat-d1".into(),
        role: "core".into(),
        workspace: workspace.to_owned(),
        turn,
    })?)
}

/// Cards for the paid Index tools, and for two MCP calls that cost nothing. Each effect has its
/// tool's name.
#[cfg(not(feature = "public-edition"))]
fn propose_mcp_cards(scratch: &mut Scratch) -> Result<()> {
    propose_calls(scratch, false)
}

#[cfg(not(feature = "public-edition"))]
fn propose_calls(scratch: &mut Scratch, follow: bool) -> Result<()> {
    use crate::{effect_delivery::ProposalOrigin, journal::ProposalInput, turn_steps::StepKey};
    let (run, workspace) = (scratch.run.clone(), scratch.directory.clone());
    let paid = PAID_INDEX_TOOLS.map(|tool| ("synth-index", tool));
    let tx = scratch.db.transaction()?;
    // Index charges only a card that names its turn, so these cards name one.
    let turn = StepKey { run: &run, turn: "turn", step: 0 }.identity(&tx)?;
    for (server, tool) in paid.into_iter().chain([("synth-index", "index_cancel"), ("linear", "save_issue")]) {
        let content = mcp_body(server, tool, &workspace, Some(turn.clone()))?;
        let origin = if follow { ProposalOrigin::Follow } else { ProposalOrigin::Turn { id: "turn", actor: "core" } };
        crate::effect_delivery::propose(&tx, &run, ProposalInput {
            cause: 1, origin, action: Action::McpCall, before: None,
            effect: tool.into(), name: format!("{tool}.json"), content,
        })?;
    }
    Ok(tx.commit()?)
}

/// The owner has not decided that "approve all" may spend money.
#[cfg(not(feature = "public-edition"))]
#[test]
fn an_all_grant_leaves_every_paid_index_call_to_the_person() -> Result<()> {
    let mut journal = scratch("paid-all")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    propose_mcp_cards(&mut journal)?;
    for tool in PAID_INDEX_TOOLS {
        assert_eq!(standing_of(&journal, tool)?, Standing::Spends, "{tool}");
    }
    for tool in ["index_cancel", "save_issue"] {
        assert_eq!(standing_of(&journal, tool)?, Standing::LeavesDevice, "{tool}");
    }
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["index_cancel", "save_issue"]);
    for tool in PAID_INDEX_TOOLS {
        assert_eq!(phase(&journal, tool)?, "proposed", "{tool}");
    }
    Ok(())
}

/// The owner has not decided that YOLO may spend money.
#[cfg(not(feature = "public-edition"))]
#[test]
fn yolo_leaves_every_paid_index_call_to_the_person() -> Result<()> {
    let mut journal = scratch("paid-yolo")?;
    propose_mcp_cards(&mut journal)?;
    let run = journal.run.clone();
    let tx = journal.db.transaction()?;
    for tool in PAID_INDEX_TOOLS {
        assert!(!crate::effect_delivery::approve_yolo(&tx, &run, tool)?, "{tool}");
    }
    for tool in ["index_cancel", "save_issue"] {
        assert!(crate::effect_delivery::approve_yolo(&tx, &run, tool)?, "{tool}");
    }
    tx.commit()?;
    for tool in PAID_INDEX_TOOLS {
        assert_eq!(phase(&journal, tool)?, "proposed", "{tool}");
    }
    assert_eq!(phase(&journal, "index_cancel")?, "approved");
    // Its own card still lets the person buy it.
    let digest: String = journal.db.query_row(
        "SELECT digest FROM effects WHERE run=?1 AND id='index_search'", params![run], |row| row.get(0),
    )?;
    approve(&mut journal, "index_search", &digest, ApprovalScope::Once)?;
    assert_eq!(phase(&journal, "index_search")?, "approved");
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_purchase_never_sets_a_grant_even_when_reapproved_or_opened_from_an_answer() -> Result<()> {
    for follow in [false, true] {
        let mut journal = scratch(if follow { "charge-follow" } else { "charge-first" })?;
        propose_calls(&mut journal, follow)?;
        for tool in PAID_INDEX_TOOLS {
            let digest: String = journal.db.query_row(
                "SELECT digest FROM effects WHERE run=?1 AND id=?2", params![journal.run, tool], |row| row.get(0),
            )?;
            for phase_before in ["proposed", "approved"] {
                for scope in [ApprovalScope::Tool, ApprovalScope::All] {
                    let refusal = approve(&mut journal, tool, &digest, scope).err().context("purchase granted")?;
                    assert!(refusal.to_string().contains("standing_approval_refused"), "{refusal}");
                    assert_eq!(phase(&journal, tool)?, phase_before);
                    assert_eq!(count(&journal, GRANT_SET)?, 0);
                }
                if phase_before == "proposed" {
                    approve(&mut journal, tool, &digest, ApprovalScope::Once)?;
                }
            }
        }
        assert_eq!(count(&journal, "effect.approved")?, 3);
    }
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

/// Pins the edition decision (`OFFER` in `standing.rs`): the public build offers a standing approval,
/// as every build does.
#[test]
fn every_edition_offers_a_standing_approval() -> Result<()> {
    let mut journal = scratch("offered")?;
    let run = journal.run.clone();
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    assert_eq!(standing_of(&journal, "c1")?, Standing::Allowed);
    approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    assert_eq!(count(&journal, GRANT_SET)?, 1);
    assert_eq!(active(&run)?.len(), 1);
    Ok(())
}

#[test]
fn a_command_that_writes_hooks_through_a_link_is_the_owners() -> Result<()> {
    let mut journal = scratch("source-link")?;
    // The project stands beside the journal's folder, which is the owner's under every name.
    let project = journal.directory.with_extension("project");
    std::fs::create_dir_all(project.join(".git/hooks"))?;
    std::fs::create_dir_all(project.join("out"))?;
    std::os::unix::fs::symlink(".git/hooks", project.join("scripts"))?;
    journal.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?1)", [project.to_string_lossy()])?;
    for (effect, writes, standing) in [("c1", "out", Standing::Allowed), ("c2", "scripts", Standing::ChangesAuthority)] {
        propose(&mut journal, effect)?;
        from_tool(&journal, effect, "command_run")?;
        let card = format!(r#"{{"command":{{"argv":["make"]}},"writes":["{writes}"],"network":"off"}}"#);
        journal.db.execute("UPDATE effects SET body=?2 WHERE id=?1", [effect, &card])?;
        journal.db.execute("UPDATE file_actions SET action=?2 WHERE id=?1", [effect, &serde_json::to_string(&Action::CommandRun)?])?;
        assert_eq!(standing_of(&journal, effect)?, standing, "{writes}");
    }
    std::fs::remove_dir_all(&project)?;
    Ok(())
}

#[test]
fn a_card_that_writes_synth_codes_own_state_is_the_owners() -> Result<()> {
    let mut journal = scratch("own-state")?;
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
            from_tool(&journal, &effect, "create_file")?;
            let card = format!(r#"{{"command":{{"argv":["make"]}},"writes":["{path}"],"network":"off"}}"#);
            journal.db.execute("UPDATE effects SET name=?2,body=?3 WHERE id=?1", [&effect, &path, &card])?;
            journal.db.execute("UPDATE file_actions SET action=?2 WHERE id=?1", [&effect, &serde_json::to_string(&action)?])?;
            assert_eq!(standing_of(&journal, &effect)?, standing, "{action:?} {path}");
        }
    }
    Ok(())
}

#[test]
fn the_source_edition_offers_a_standing_approval() -> Result<()> {
    let mut journal = scratch("source-tool")?;
    let run = journal.run.clone();
    let first = propose(&mut journal, "c1")?;
    from_tool(&journal, "c1", "create_file")?;
    assert_eq!(standing_of(&journal, "c1")?, Standing::Allowed);
    approve(&mut journal, "c1", &first, ApprovalScope::Tool)?;
    assert_eq!(active(&run)?.len(), 1);
    Ok(())
}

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
    let Rule::Tool { tool, .. } = &left.first().context("left")?.rule else {
        anyhow::bail!("a standing approval names a tool");
    };
    assert_eq!(tool, "create_file");
    Ok(())
}

#[test]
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
    assert_eq!(standing_of(&journal, "again")?, Standing::Allowed);
    Ok(())
}

#[test]
fn a_cleared_grant_approves_nothing() -> Result<()> {
    let mut journal = scratch("clear")?;
    let first = propose(&mut journal, "e1")?;
    from_tool(&journal, "e1", "create_file")?;
    approve(&mut journal, "e1", &first, ApprovalScope::Tool)?;
    let cleared = send(&mut journal, Command::ClearGrants { grant: None })?;
    assert_eq!(cleared["cleared"], 1);
    assert_eq!(cleared_reason(&journal)?, "owner");
    assert!(active(&journal.run)?.is_empty());
    assert_eq!(count(&journal, GRANT_CLEARED)?, 1);
    create(&mut journal, "e2")?;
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

/// Make the stored card write `path` with `action`; its tool stays the one it was asked with.
fn writes(journal: &Scratch, effect: &str, action: &Action, path: &str) -> Result<()> {
    let card = format!(r#"{{"command":{{"argv":["make"]}},"writes":["{path}"],"network":"off"}}"#);
    shows(journal, effect, action, path, &card)
}

fn shows(journal: &Scratch, effect: &str, action: &Action, path: &str, card: &str) -> Result<()> {
    let digest = intent_digest(action, path, card, None)?;
    let origin: u64 =
        journal.db.query_row("SELECT origin_seq FROM effect_delivery WHERE id=?1", [effect], |row| row.get(0))?;
    let operation = operation_for(&journal.run, origin, effect, &digest)?;
    journal.db.execute("UPDATE effects SET name=?2,body=?3,digest=?4 WHERE id=?1", [effect, path, card, &digest])?;
    journal.db.execute("UPDATE file_actions SET action=?2 WHERE id=?1", [effect, &serde_json::to_string(action)?])?;
    journal.db.execute("UPDATE effect_delivery SET operation=?2 WHERE id=?1", [effect, &operation.0])?;
    Ok(())
}

#[test]
fn a_standing_approval_covers_its_tool_only_where_the_card_allows() -> Result<()> {
    let mut journal = standing_create_file("allowed-only")?;
    create(&mut journal, "key")?;
    writes(&journal, "key", &Action::Create, "certs/server.key")?;
    create(&mut journal, "plain")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["plain"]);
    assert_eq!(phase(&journal, "key")?, "proposed");
    Ok(())
}

/// The beta's grant for every card is as wide as before, also beside a standing approval.
#[cfg(not(feature = "public-edition"))]
#[test]
fn an_all_grant_covers_what_a_standing_approval_leaves_to_the_owner() -> Result<()> {
    let mut journal = standing_create_file("all-beside")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    create(&mut journal, "key")?;
    writes(&journal, "key", &Action::Create, "certs/server.key")?;
    propose(&mut journal, "unasked")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["key", "unasked"]);
    Ok(())
}

/// Reading a credential file or an off-limits folder is asked each time, also while everything else is approved.
#[cfg(not(feature = "public-edition"))]
#[test]
fn no_grant_and_no_mode_opens_a_closed_file_or_gives_agents_more() -> Result<()> {
    let mut journal = scratch("all-credential")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    propose(&mut journal, "credential")?;
    writes(&journal, "credential", &Action::ReadExternal, "read-external-1.json")?;
    propose(&mut journal, "off-limits")?;
    let card = r#"{"command":{"argv":["cat"]},"writes":[],"network":"off","off_limits_reads":["/closed"]}"#;
    shows(&journal, "off-limits", &Action::CommandRun, "command", card)?;
    propose(&mut journal, "plain")?;
    let run = journal.run.clone();
    for (effect, action) in [("agent", Action::AgentProfile), ("extension", Action::EnablePack)] {
        propose(&mut journal, effect)?;
        shows(&journal, effect, &action, "change.json", "{}")?;
    }
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["plain"]);
    let transaction = journal.db.transaction()?;
    assert!(!crate::effect_delivery::approve_read_only_command(&transaction, &run, "off-limits")?);
    for effect in ["credential", "off-limits", "agent", "extension"] {
        crate::effect_delivery::approve_yolo(&transaction, &run, effect)?;
    }
    transaction.commit()?;
    for effect in ["credential", "off-limits", "agent", "extension"] {
        assert_eq!(phase(&journal, effect)?, "proposed", "{effect}");
    }
    Ok(())
}

/// A subagent may do less than Core: its command waits for a person, also under the grant for every card.
#[cfg(not(feature = "public-edition"))]
#[test]
fn an_all_grant_leaves_the_command_of_a_subagent_to_the_owner() -> Result<()> {
    let mut journal = scratch("all-subagent")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    journal.db.execute(
        "INSERT INTO nodes(run,id,parent,state,opened,input,result)
         VALUES(?1,'lemma-1','core','open',1,'[\"lemma-1\",\"subagent\",\"Check a lemma\"]','')",
        [&journal.run],
    )?;
    for (effect, tool, agent) in [
        ("core-command", crate::command_run::TOOL, "core"),
        ("sub-command", crate::command_run::TOOL, "lemma-1"),
        ("stranger-command", crate::command_run::TOOL, "nobody"),
        ("sub-file", "create_file", "lemma-1"),
    ] {
        propose(&mut journal, effect)?;
        asked_by(&journal, effect, tool, agent)?;
    }
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["core-command", "sub-file"]);
    assert_eq!(phase(&journal, "sub-command")?, "proposed");
    assert_eq!(phase(&journal, "stranger-command")?, "proposed");
    Ok(())
}

#[test]
fn a_write_outside_the_project_shows_its_card_although_its_tool_is_approved() -> Result<()> {
    let mut journal = scratch("outside")?;
    let project = journal.directory.with_extension("project");
    let outside = journal.directory.with_extension("outside");
    std::fs::create_dir_all(project.join("out"))?;
    std::fs::create_dir_all(&outside)?;
    std::fs::write(outside.join("old.txt"), "x")?;
    std::os::unix::fs::symlink(&outside, project.join("link"))?;
    std::os::unix::fs::symlink(outside.join("old.txt"), project.join("old.txt"))?;
    journal.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?1)", [project.to_string_lossy()])?;
    let kinds =
        [("create_file", Action::Create), ("replace_file", Action::Replace), ("command_run", Action::CommandRun)];
    for (tool, _) in &kinds {
        let effect = format!("first-{tool}");
        let digest = propose(&mut journal, &effect)?;
        from_tool(&journal, &effect, tool)?;
        approve(&mut journal, &effect, &digest, ApprovalScope::Tool)?;
    }
    let sibling = format!("../{}/new.txt", outside.file_name().context("outside")?.to_string_lossy());
    let absolute = outside.join("new.txt").to_string_lossy().into_owned();
    let paths = ["link", "link/new.txt", "old.txt", sibling.as_str(), absolute.as_str(), "out/../../new.txt"];
    let mut kept = Vec::new();
    for (tool, action) in &kinds {
        for (index, path) in paths.iter().enumerate() {
            let effect = format!("{tool}-{index}");
            propose(&mut journal, &effect)?;
            from_tool(&journal, &effect, tool)?;
            writes(&journal, &effect, action, path)?;
            assert_eq!(standing_of(&journal, &effect)?, Standing::OutsideProject, "{tool} {path}");
            kept.push(effect);
        }
        let inside = format!("{tool}-inside");
        propose(&mut journal, &inside)?;
        from_tool(&journal, &inside, tool)?;
        writes(&journal, &inside, action, "out/new.txt")?;
    }
    let run = journal.run.clone();
    let inside = ["create_file-inside", "replace_file-inside", "command_run-inside"];
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, inside);
    for effect in kept {
        assert_eq!(phase(&journal, &effect)?, "proposed", "{effect}");
    }
    std::fs::remove_dir_all(&project)?;
    std::fs::remove_dir_all(&outside)?;
    Ok(())
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn an_unattended_turn_that_read_private_and_outside_text_acts_outside_only_on_the_persons_card() -> Result<()> {
    let mut journal = scratch("rule-of-two")?;
    let run = journal.run.clone();
    let project = journal.directory.with_extension("project");
    std::fs::create_dir_all(&project)?;
    journal.db.execute("INSERT OR REPLACE INTO binding VALUES(1,?1)", [project.to_string_lossy()])?;
    let first = propose(&mut journal, "first")?;
    from_tool(&journal, "first", "create_file")?;
    approve(&mut journal, "first", &first, ApprovalScope::All)?;
    let mut round = 0;
    let call = mcp_body("linear", "save_issue", &journal.directory, None)?;
    // What the grant for everything and YOLO each approve now, of: a file, a hook, a connected tool, an open command.
    let mut approved = |journal: &mut Scratch| -> Result<Vec<&'static str>> {
        round += 1;
        let command = r#"{"command":{"argv":["curl"]},"writes":[],"network":"listed"}"#;
        let cards = [("file", Action::Create, "notes.md", "x"), ("hook", Action::Create, ".git/hooks/pre-commit", "x"),
            ("tool", Action::McpCall, "call.json", call.as_str()), ("command", Action::CommandRun, "command.json", command)]; // An `OutsideWrite` is always the person's own.
        let mut found = Vec::new();
        for (kind, action, name, body) in cards {
            for way in ["grant", "yolo"] {
                let effect = format!("{kind}-{way}-{round}");
                propose(journal, &effect)?;
                from_tool(journal, &effect, kind)?;
                shows(journal, &effect, &action, name, body)?;
                if way == "grant" {
                    approve_covered(&mut journal.db, &run, Some(std::slice::from_ref(&effect)))?;
                } else {
                    let tx = journal.db.transaction()?;
                    crate::effect_delivery::approve_yolo(&tx, &run, &effect)?;
                    tx.commit()?;
                }
                if phase(journal, &effect)? == "approved" {
                    found.push(kind);
                }
            }
        }
        Ok(found)
    };
    let mark = |journal: &mut Scratch, mark: &str| -> Result<()> {
        let tx = journal.db.transaction()?;
        crate::journal::append_test_fact(&tx, &journal.run, "run.marked", 1, serde_json::json!({"mark": mark}))?;
        Ok(tx.commit()?)
    };
    assert_eq!(approved(&mut journal)?, ["file", "file", "hook", "hook", "tool", "tool"], "a command counts as both");
    mark(&mut journal, "private")?;
    assert_eq!(approved(&mut journal)?, ["file", "file", "hook", "hook", "tool", "tool"]);
    mark(&mut journal, "untrusted")?;
    assert_eq!(approved(&mut journal)?, ["file", "file"]);
    assert_eq!(standing_of(&journal, "command-yolo-3")?, Standing::Unattended);
    // An approved automation that may send can run what is written now.
    journal.db.execute(
        "INSERT INTO automations_v1(run,id,revision,label,owner_role,definition,phase,progress,cursor)
         VALUES(?1,'nightly',1,'Nightly','core','{\"then\":{\"job\":{\"network\":\"on\"}}}','active','{}',1)",
        [&journal.run],
    )?;
    assert!(approved(&mut journal)?.is_empty());
    // The person's own message began the turn.
    let tx = journal.db.transaction()?;
    let said = crate::journal::append_explicit(&tx, &journal.run, "input.received", 1, serde_json::json!({"id":"said","target":"core","parts":[{"type":"text","text":"Do it."}]}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Owner,
            cause: crate::run_facts::CauseRef::System("owner"),
            subject: crate::run_facts::SubjectId::Input("said"),
            turn: None,
            kind_version: 1,
        })?;
    tx.execute("UPDATE turns SET cause=?2 WHERE run=?1 AND id='turn-core'", params![journal.run, said])?;
    tx.commit()?;
    assert_eq!(approved(&mut journal)?.len(), 8);
    std::fs::remove_dir_all(&project)?;
    Ok(())
}

#[cfg(test)]
#[path = "approval_grants/holder_tests.rs"]
mod holder_tests;

#[cfg(not(feature = "public-edition"))]
#[test]
fn no_standing_yes_starts_a_swarm() -> Result<()> {
    let mut journal = scratch("swarm")?;
    let first = propose(&mut journal, "e1")?;
    approve(&mut journal, "e1", &first, ApprovalScope::All)?;
    for (effect, tool) in [("e2", "swarm_launch"), ("e3", "write_file")] {
        propose(&mut journal, effect)?;
        from_tool(&journal, effect, tool)?;
    }
    let run = journal.run.clone();
    approve_covered(&mut journal.db, &run, None)?;
    // The yes for everything still stands for the other card.
    assert_eq!((phase(&journal, "e2")?.as_str(), phase(&journal, "e3")?.as_str()), ("proposed", "approved"));
    Ok(())
}
