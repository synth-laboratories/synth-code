//! SUB-583: permission goes up, never down. Every line of the owner's rule on the journal writer.

use super::*;
use crate::topology::NodePhase;

/// Every agent of the run [`family`] sets up, in the order [`ask_all`] has them ask.
const AGENTS: [&str; 11] =
    ["core", "planner", "scout", "twin", "hand", "advisor", "manager", "deputy", "helper", "aide", "page"];

fn open(journal: &Scratch, id: &str, parent: &str, kind: &str) -> Result<()> {
    journal.db.execute(
        "INSERT INTO nodes VALUES(?1,?2,?3,json_array(?3,?4,'goal'),1,1,?5,NULL)",
        params![journal.run, id, parent, kind, NodePhase::Open.as_str()],
    )?;
    Ok(())
}

/// An entry of the run's agent set, as the store keeps it.
fn side_agent(name: &str, enabled: bool) -> String {
    format!(
        concat!(
            r#"{{"name":"{name}","role":"side","enabled":{enabled},"tools":[],"context":{{"items":[]}},"#,
            r#""prompt":{{"document":{{"id":"agent.playbook/{name}"}}}},"wake":{{"cadence":"none","signals":[]}},"#,
            r#""grants":{{"queue_to":[],"revise_others":false,"workspace_write":false}}}}"#,
        ),
        name = name,
        enabled = enabled,
    )
}

/// Core opened `planner`, which opened `scout` and `twin`; `hand` works for `scout`. `advisor` and
/// `manager` are side agents without a node, `deputy` is one that Core's node list holds. `helper`
/// was opened under `advisor`, `aide` under `deputy`,
/// and `page` under `aide`.
fn family(label: &str) -> Result<Scratch> {
    let journal = scratch(label)?;
    let agents = format!("[{},{}]", side_agent("manager", true), side_agent("visualizer", false));
    journal.db.execute(
        "INSERT INTO agent_profile_versions VALUES(?1,1,?2,'{}','fixture','{}')",
        params![journal.run, agents],
    )?;
    for (id, parent, kind) in [
        ("planner", "core", "subagent"),
        ("scout", "planner", "subagent"),
        ("twin", "planner", "subagent"),
        ("hand", "scout", "worker"),
        ("deputy", "core", "side_agent"),
        ("helper", "advisor", "subagent"),
        ("aide", "deputy", "subagent"),
        ("page", "aide", "subagent"),
    ] {
        open(&journal, id, parent, kind)?;
    }
    Ok(journal)
}

/// A card of `create_file` from every agent.
fn ask_all(journal: &mut Scratch) -> Result<()> {
    for agent in AGENTS {
        ask(journal, agent)?;
    }
    Ok(())
}

fn ask(journal: &mut Scratch, agent: &str) -> Result<String> {
    let effect = format!("by-{agent}");
    let digest = propose(journal, &effect)?;
    asked_by(journal, &effect, "create_file", agent)?;
    Ok(digest)
}

/// Give `agent` a standing approval of `create_file`; its sequence.
fn grant(journal: &mut Scratch, agent: &str) -> Result<u64> {
    let effect = format!("first-{agent}");
    let digest = propose(journal, &effect)?;
    asked_by(journal, &effect, "create_file", agent)?;
    let reply = approve(journal, &effect, &digest, ApprovalScope::Tool)?;
    reply["grant"]["seq"].as_u64().context("grant seq")
}

#[test]
fn permission_goes_up_and_never_down_or_sideways() -> Result<()> {
    for (holder, also) in [
        ("core", &["advisor", "manager", "deputy"][..]),
        ("planner", &["core", "advisor", "manager", "deputy"]),
        ("scout", &["core", "planner", "advisor", "manager", "deputy"]),
        ("hand", &["core", "planner", "scout", "advisor", "manager", "deputy"]),
        ("advisor", &[]),
        ("manager", &[]),
        ("deputy", &[]),
        // Opened by a side agent: up to it and no further, also where Core opened that one.
        ("helper", &["advisor"]),
        ("aide", &["deputy"]),
        ("page", &["aide", "deputy"]),
    ] {
        let mut journal = family(&format!("up-{holder}"))?;
        grant(&mut journal, holder)?;
        ask_all(&mut journal)?;
        let run = journal.run.clone();
        let covered = approve_covered(&mut journal.db, &run, None)?;
        let expected: Vec<String> = AGENTS
            .iter()
            .filter(|agent| **agent == holder || also.contains(*agent))
            .map(|agent| format!("by-{agent}"))
            .collect();
        assert_eq!(covered, expected, "{holder}");
    }
    Ok(())
}

/// Break the record around `agent` so that its place cannot be known.
fn unplace(journal: &Scratch, agent: &str) -> Result<()> {
    match agent {
        "circle" => {
            open(journal, "circle", "round", "subagent")?;
            open(journal, "round", "circle", "subagent")
        }
        "orphan" => open(journal, "orphan", "gone", "subagent"),
        "itself" => open(journal, "itself", "itself", "subagent"),
        // Core may name a subagent as a side agent is named: the turn no longer says which it is.
        "advisor" => open(journal, "advisor", "core", "subagent"),
        // Its parent is that agent: the line may end there or lead on to Core.
        "helper" => open(journal, "advisor", "core", "subagent"),
        _ => Ok(()),
    }
}

#[test]
fn an_agent_without_a_known_place_is_never_covered_and_holds_nothing() -> Result<()> {
    // `visualizer` is a side agent that is switched off.
    for agent in ["ghost", "visualizer", "swarm-dispatch", "circle", "orphan", "itself", "advisor", "helper"] {
        let mut journal = family(&format!("place-{agent}"))?;
        for holder in ["core", "scout"] {
            grant(&mut journal, holder)?;
        }
        unplace(&journal, agent)?;
        let digest = ask(&mut journal, agent)?;
        let run = journal.run.clone();
        assert!(approve_covered(&mut journal.db, &run, None)?.is_empty(), "{agent}");
        let effect = format!("by-{agent}");
        assert_eq!(standing_of(&journal, &effect)?, Standing::Unplaced, "{agent}");
        let refused = approve(&mut journal, &effect, &digest, ApprovalScope::Tool).err().context("refused")?;
        assert!(refused.to_string().contains("standing_approval_refused"), "{refused}");
        assert_eq!((phase(&journal, &effect)?.as_str(), active(&run)?.len()), ("proposed", 2), "{agent}");
        // The owner's yes to this one card still works.
        approve(&mut journal, &effect, &digest, ApprovalScope::Once)?;
    }
    Ok(())
}

#[test]
fn a_card_no_agent_asked_for_is_never_covered_and_sets_nothing() -> Result<()> {
    let mut journal = family("owners-own")?;
    let digest = propose(&mut journal, "mine")?;
    assert_eq!(standing_of(&journal, "mine")?, Standing::Unplaced);
    assert!(approve(&mut journal, "mine", &digest, ApprovalScope::Tool).is_err());
    assert_eq!(phase(&journal, "mine")?, "proposed");
    // The rule itself says so too, before the card is looked at.
    for agent in ["core", "scout", "advisor"] {
        ask(&mut journal, agent)?;
        let holder::Asker::Agent(holder) = holder::of(&journal.db, &journal.run, &format!("by-{agent}"))? else {
            anyhow::bail!("{agent} has a place");
        };
        assert!(!holder.covers(&holder::Asker::Unplaced), "{agent}");
    }
    Ok(())
}

#[test]
fn another_agent_gets_its_own_approval_and_each_ends_alone() -> Result<()> {
    let mut journal = family("own")?;
    let run = journal.run.clone();
    let core = grant(&mut journal, "core")?;
    let scout = grant(&mut journal, "scout")?;
    assert_ne!(core, scout);
    // The same agent and tool again: the approval in force stays, with its own expiry.
    let digest = ask(&mut journal, "scout")?;
    let again = approve(&mut journal, "by-scout", &digest, ApprovalScope::Tool)?;
    assert_eq!(again["grant"]["seq"].as_u64(), Some(scout));
    assert_eq!(active(&run)?.len(), 2);
    send(&mut journal, Command::ClearGrants { grant: Some(scout) })?;
    let left = active(&run)?;
    assert_eq!(left.iter().map(|grant| grant.seq).collect::<Vec<_>>(), [core]);
    // Core's own approval does not keep the subagent's cards going.
    ask(&mut journal, "twin")?;
    ask(&mut journal, "core")?;
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["by-core"]);
    Ok(())
}

#[test]
fn an_agent_covered_for_one_tool_still_asks_for_another() -> Result<()> {
    let mut journal = family("other-tool")?;
    grant(&mut journal, "scout")?;
    propose(&mut journal, "swap")?;
    asked_by(&journal, "swap", "replace_file", "core")?;
    ask(&mut journal, "core")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["by-core"]);
    Ok(())
}

#[test]
fn an_approval_that_ran_out_covers_nobody_above() -> Result<()> {
    let mut journal = family("up-expired")?;
    let run = journal.run.clone();
    grant(&mut journal, "scout")?;
    ask(&mut journal, "core")?;
    let Rule::Tool { expires_at, .. } = active(&run)?.first().context("grant")?.rule.clone() else {
        anyhow::bail!("a standing approval names a tool");
    };
    assert!(approve_covered_at(&mut journal.db, &run, None, expires_at)?.is_empty());
    assert_eq!(phase(&journal, "by-core")?, "proposed");
    Ok(())
}

#[test]
#[expect(clippy::disallowed_types, reason = "inspect the journaled approval in tests")]
fn an_automatic_approval_records_who_asked_and_which_grant_covered_it() -> Result<()> {
    let mut journal = family("fact")?;
    grant(&mut journal, "manager")?;
    let scout = grant(&mut journal, "scout")?;
    ask(&mut journal, "planner")?;
    let run = journal.run.clone();
    assert_eq!(approve_covered(&mut journal.db, &run, None)?, ["by-planner"]);
    let fact = |effect: &str| -> Result<Value> {
        let payload: String = journal.db.query_row(
            "SELECT payload FROM events
             WHERE run=?1 AND kind='effect.approved' AND json_extract(payload,'$.effect')=?2",
            params![run, effect],
            |row| row.get(0),
        )?;
        Ok(serde_json::from_str(&payload)?)
    };
    let covered = fact("by-planner")?;
    assert_eq!(covered["grant"].as_u64(), Some(scout));
    let planner = serde_json::json!({"place": "agent", "agent": "planner", "level": "subagent", "above": ["core"]});
    assert_eq!(covered["asked_by"], planner);
    // The card the owner decided was covered by nothing.
    let decided = fact("first-scout")?;
    assert!(decided.get("grant").is_none() && decided.get("asked_by").is_none());
    // The grant's own fact names its holder and everyone above it.
    let set: String = journal.db.query_row(
        "SELECT json_extract(payload,'$.holder') FROM events WHERE run=?1 AND seq=?2",
        params![run, scout],
        |row| row.get(0),
    )?;
    let holder = serde_json::json!({"agent": "scout", "level": "subagent", "above": ["planner", "core"]});
    assert_eq!(serde_json::from_str::<Value>(&set)?, holder);
    Ok(())
}
