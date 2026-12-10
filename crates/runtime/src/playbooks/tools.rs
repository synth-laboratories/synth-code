//! `playbook_*` lane tools (`agent_tools::LANE_TOOLS`, `// lane:playbook`).
//!
//! The registry checks the caller's class grant (`check_grant`) before routing here. Authority
//! over a target playbook is data from the applied agent set (§0.1):
//! - an agent appends lessons to its own playbook, citing facts of this run;
//! - a heuristic or scenario change, or a rollback, applies at once only on the agent's own
//!   playbook, marked provisional, with `self_tune` on its entry; otherwise it is a user approval
//!   (an `AgentProfile` effect whose card shows the line diff);
//! - an entry with `revise_others` (Manager by default) may propose changes to other playbooks.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::edit::{self, Section};
use super::store::{self, Author, Operation};
use super::{Playbook, PlaybookRefusal, ReadAt};
use crate::agent_tools::profile_diff::{FieldChange, PlaybookLines, ProfileDiff};
use crate::agent_tools::{LaneTool, once};
use crate::profile_agents::AgentEntry;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct LessonArgs {
    agent: String,
    text: String,
    cites: Vec<i64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReviseArgs {
    agent: String,
    section: Section,
    id: String,
    change: String,
    provisional: bool,
    /// Lesson numbers (1-based) this heuristic consolidates; they leave the Lessons section.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    consolidates: Vec<usize>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct RollbackArgs {
    agent: String,
    revision: i64,
}

#[derive(Serialize)]
struct Receipt<'a> {
    document: String,
    agent: &'a str,
    revision: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    warning: Option<store::WorkspacePlaybookWarning>,
}

#[derive(Serialize)]
struct RefusalOutput<'a> {
    status: &'static str,
    #[serde(flatten)]
    refusal: &'a PlaybookRefusal,
}

fn refusal_output(refusal: &PlaybookRefusal) -> Result<ToolDispatch> {
    Ok(ToolDispatch::Completed { output_json: serde_json::to_string(&RefusalOutput { status: "refused", refusal })? })
}

fn settle(tx: &Transaction, outcome: Result<Playbook, PlaybookRefusal>) -> Result<ToolDispatch> {
    match outcome {
        Ok(playbook) => {
            let warning = store::workspace_drift_warning(tx, &playbook.agent)?;
            complete(&Receipt {
                document: store::document_id(&playbook.agent),
                agent: &playbook.agent,
                revision: playbook.revision,
                warning,
            })
        }
        Err(refusal) => refusal_output(&refusal),
    }
}

/// Direct owner route to append or replace one bounded heuristic entry atomically.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn user_add_heuristic(
    tx: &Transaction,
    at: ReadAt<'_>,
    agent: &str,
    id: &str,
    change: &str,
    provisional: bool,
) -> Result<Result<store::PlaybookSnapshot, PlaybookRefusal>> {
    store::append_heuristic(tx, at, agent, id, change, provisional, Author::Owner)
}

/// Direct owner route to roll back to the previous playbook revision, refusing when absent.
#[cfg_attr(not(test), allow(dead_code))]
pub(crate) fn user_rollback_previous(
    tx: &Transaction,
    at: ReadAt<'_>,
    agent: &str,
) -> Result<Result<store::PlaybookSnapshot, PlaybookRefusal>> {
    store::rollback_previous(tx, at, agent, Author::Owner)
}

/// What the caller's entry allows for one change to `target`'s playbook.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Authority {
    Allowed,
    NeedsApproval,
    NotGranted,
}

/// Pure §0.1 check. `self_applied` is a change that may apply without approval when it is the
/// caller's own and the caller self-tunes (a provisional edit, or a rollback).
pub(crate) fn authority(caller: Option<&AgentEntry>, target: &str, self_applied: bool) -> Authority {
    let Some(caller) = caller else {
        return Authority::NotGranted;
    };
    let own = caller.name == target;
    if !own && !caller.grants.revise_others {
        return Authority::NotGranted;
    }
    if own && self_applied && caller.self_tune { Authority::Allowed } else { Authority::NeedsApproval }
}

fn caller_entry(tx: &Transaction, step: &StepContext<'_>) -> Result<Option<AgentEntry>> {
    Ok(crate::profile_agents::store::active(tx, step.run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == step.actor)))
}

fn read_at<'a>(step: &StepContext<'a>) -> ReadAt<'a> {
    ReadAt { run: step.run, cause: step.cause, turn: Some(step.turn) }
}

/// The cited seqs must be facts of this run.
fn check_cites(tx: &Transaction, run: &str, cites: &[i64]) -> Result<Result<(), PlaybookRefusal>> {
    for &seq in cites {
        let found: Option<i64> =
            tx.query_row("SELECT seq FROM events WHERE run=? AND seq=?", rusqlite::params![run, seq], |row| row.get(0)).optional()?;
        if found.is_none() {
            return Ok(Err(PlaybookRefusal::CiteUnknown { seq }));
        }
    }
    Ok(Ok(()))
}

fn append_lesson(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<LessonArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    // Lessons are the agent's own notes: no other caller writes them.
    if args.agent != step.actor || caller_entry(tx, step)?.is_none() {
        return Ok(refused(ToolRefusalCode::AgentChangeNotGranted));
    }
    once(tx, step, call, |_| {
        let current = match store::current_or_seed(tx, read_at(step), &args.agent)? {
            Ok(current) => current,
            Err(refusal) => return refusal_output(&refusal),
        };
        if let Err(refusal) = check_cites(tx, step.run, &args.cites)? {
            return refusal_output(&refusal);
        }
        let body = match edit::append_lesson(&current.body, step.run, &args.text, &args.cites) {
            Ok(body) => body,
            Err(refusal) => return refusal_output(&refusal),
        };
        let author = Author::Agent(step.actor);
        settle(tx, Ok(store::write(tx, step.run, &args.agent, &body, author, Operation::Lesson, step.cause, Some(step.turn))?))
    })
}

/// The edited body of a revise or rollback, without writing it.
fn edited(tx: &Transaction, run: &str, change: &Change, cause: i64, turn: Option<&str>) -> Result<Result<(Playbook, String, Operation), PlaybookRefusal>> {
    let current = match store::current_or_seed(tx, ReadAt { run, cause, turn }, change.agent())? {
        Ok(current) => current,
        Err(refusal) => return Ok(Err(refusal)),
    };
    Ok(match change {
        Change::Revise(args) => edit::consolidate_lessons(&current.body, &args.consolidates)
            .and_then(|body| edit::revise_item(&body, args.section, &args.id, &args.change, args.provisional))
            .map(|body| (current, body, Operation::Revise)),
        Change::Rollback(args) => match store::at(tx, change.agent(), args.revision)? {
            Some(old) => Ok((current, old.body, Operation::Rollback { to: args.revision })),
            None => Err(PlaybookRefusal::RevisionUnknown { revision: args.revision }),
        },
    })
}

enum Change {
    Revise(ReviseArgs),
    Rollback(RollbackArgs),
}

impl Change {
    fn agent(&self) -> &str {
        match self {
            Self::Revise(args) => &args.agent,
            Self::Rollback(args) => &args.agent,
        }
    }

    fn self_applied(&self) -> bool {
        match self {
            // A consolidation drops lessons, so it is always the user's call.
            Self::Revise(args) => args.provisional && args.consolidates.is_empty(),
            Self::Rollback(_) => true,
        }
    }

    fn parse(tool: &str, arguments: &str) -> Result<Option<Self>> {
        Ok(match tool {
            "playbook_revise" => serde_json::from_str(arguments).ok().map(Self::Revise),
            "playbook_rollback" => serde_json::from_str(arguments).ok().map(Self::Rollback),
            other => anyhow::bail!("playbook_tool_unknown tool={other}"),
        })
    }

    /// The approval card's one-line diff.
    fn diff(&self, before: &Playbook, after: &str) -> ProfileDiff {
        // Lines only in one side: what the user approves removing and adding.
        let only = |ours: &str, theirs: &str| -> Vec<String> {
            let theirs: Vec<&str> = theirs.lines().collect();
            ours.lines().filter(|line| !theirs.contains(line)).map(str::to_owned).collect()
        };
        let (was, now) = match self {
            Self::Revise(args) => {
                let item = format!("{}.{}", args.section.name(), args.id);
                (item.clone(), item)
            }
            Self::Rollback(args) => (format!("revision {}", before.revision), format!("revision {}", args.revision)),
        };
        ProfileDiff {
            entry: self.agent().to_owned(),
            change: FieldChange::Playbook {
                before: PlaybookLines { item: was, lines: only(&before.body, after) },
                after: PlaybookLines { item: now, lines: only(after, &before.body) },
            },
        }
    }
}

/// Gate, then apply once or propose for approval.
fn gated(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Some(change) = Change::parse(call.name, call.arguments)? else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let caller = caller_entry(tx, step)?;
    match authority(caller.as_ref(), change.agent(), change.self_applied()) {
        Authority::NotGranted => Ok(refused(ToolRefusalCode::AgentChangeNotGranted)),
        Authority::NeedsApproval => propose(tx, step, call, &change),
        Authority::Allowed => once(tx, step, call, |_| {
            settle(tx, apply(tx, step.run, &change, Author::Agent(step.actor), step.cause, Some(step.turn))?)
        }),
    }
}

fn apply(tx: &Transaction, run: &str, change: &Change, author: Author<'_>, cause: i64, turn: Option<&str>) -> Result<Result<Playbook, PlaybookRefusal>> {
    Ok(match edited(tx, run, change, cause, turn)? {
        Ok((_, body, operation)) => Ok(store::write(tx, run, change.agent(), &body, author, operation, cause, turn)?),
        Err(refusal) => Err(refusal),
    })
}

/// The proposal body; the same shape as `agent_tools::profile`'s, so its card and its
/// `AgentProfile` delivery arm serve both.
#[derive(Serialize)]
struct Proposal<'a> {
    tool: &'a str,
    actor: &'a str,
    arguments: &'a RawValue,
    diff: Vec<ProfileDiff>,
}

fn propose(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>, change: &Change) -> Result<ToolDispatch> {
    let id = crate::tool_registry::effect_id(step.identity, step.step, call.call_id);
    let effect = format!("agent-playbook-{}", &id[..32]);
    if let Some(digest) = tx
        .query_row("SELECT digest FROM effects WHERE run=? AND id=?", [step.run, effect.as_str()], |row| row.get(0))
        .optional()?
    {
        return Ok(ToolDispatch::AwaitingApproval { effect_id: effect, digest });
    }
    // A proposal that could never apply is refused now, not after the user approves it.
    let (before, after) = match edited(tx, step.run, change, step.cause, Some(step.turn))? {
        Ok((before, after, _)) => (before, after),
        Err(refusal) => return once(tx, step, call, |_| refusal_output(&refusal)),
    };
    let arguments = RawValue::from_string(call.arguments.to_owned())?;
    let content = serde_json::to_string_pretty(&Proposal {
        tool: call.name,
        actor: step.actor,
        arguments: &arguments,
        diff: vec![change.diff(&before, &after)],
    })?;
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        crate::journal::ProposalInput {
            cause: step.cause,
            origin: crate::effect_delivery::ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: crate::files::Action::AgentProfile,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// Delivery for an approved playbook proposal, inside the settling transaction (called from
/// `agent_tools::profile::deliver`). The change applies against the current revision.
pub(crate) fn deliver(tx: &Transaction, run: &str, tool: &str, proposer: &str, arguments: &str) -> Result<Result<Box<RawValue>, String>> {
    let Some(change) = Change::parse(tool, arguments)? else {
        anyhow::bail!("playbook_proposal_arguments_invalid tool={tool}");
    };
    let cause: i64 = tx.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
    Ok(match apply(tx, run, &change, Author::Approved { proposer }, cause, None)? {
        Ok(playbook) => {
            let warning = store::workspace_drift_warning(tx, &playbook.agent)?;
            Ok(serde_json::value::to_raw_value(&Receipt {
                document: store::document_id(&playbook.agent),
                agent: &playbook.agent,
                revision: playbook.revision,
                warning,
            })?)
        }
        Err(refusal) => Err(serde_json::to_string(&refusal)?),
    })
}

fn revise(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    gated(tx, step, call)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PromoteArgs {
    agent: String,
    id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct StrikeArgs {
    agent: String,
    id: String,
    reason: String,
    cites: Vec<i64>,
}

/// Who may promote or strike on `target`'s playbook. Promotion is the user's or an eval's call,
/// made through core: no profile agent ever promotes (the class grant excludes side agents; this
/// is the typed second check). A profile agent may strike only its own items.
fn curator<'a>(tx: &Transaction, step: &StepContext<'a>, target: &str, promote: bool) -> Result<Option<Author<'a>>> {
    Ok(match caller_entry(tx, step)? {
        None => Some(Author::Core(step.actor)),
        Some(entry) if !promote && entry.name == target => Some(Author::Agent(step.actor)),
        Some(_) => None,
    })
}

/// Apply `edit` to the current revision of `agent` as `operation` by `author`, once.
fn curate(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    agent: &str,
    author: Author<'_>,
    operation: Operation,
    edit: impl FnOnce(&str) -> Result<String, PlaybookRefusal>,
) -> Result<ToolDispatch> {
    once(tx, step, call, |_| {
        let current = match store::current_or_seed(tx, read_at(step), agent)? {
            Ok(current) => current,
            Err(refusal) => return refusal_output(&refusal),
        };
        match edit(&current.body) {
            Ok(body) => settle(tx, Ok(store::write(tx, step.run, agent, &body, author, operation, step.cause, Some(step.turn))?)),
            Err(refusal) => refusal_output(&refusal),
        }
    })
}

fn promote(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<PromoteArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Some(author) = curator(tx, step, &args.agent, true)? else {
        return Ok(refused(ToolRefusalCode::AgentChangeNotGranted));
    };
    curate(tx, step, call, &args.agent, author, Operation::Promote, |body| edit::promote_item(body, &args.id))
}

fn strike(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<StrikeArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Some(author) = curator(tx, step, &args.agent, false)? else {
        return Ok(refused(ToolRefusalCode::AgentChangeNotGranted));
    };
    if let Err(refusal) = check_cites(tx, step.run, &args.cites)? {
        return once(tx, step, call, |_| refusal_output(&refusal));
    }
    curate(tx, step, call, &args.agent, author, Operation::Strike, |body| {
        edit::strike_item(body, &args.id, step.run, &args.reason, &args.cites)
    })
}

pub(crate) const PROMOTE: LaneTool = LaneTool {
    name: "playbook_promote",
    description: "Promote a provisional heuristic or scenario (by stable id) in an agent's playbook: clears its provisional mark. For the user or an evaluation, through core; side agents are never granted it.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"id":{"type":"string"}},"required":["agent","id"],"additionalProperties":false}"#,
    handler: promote,
};

pub(crate) const STRIKE: LaneTool = LaneTool {
    name: "playbook_strike",
    description: "Strike out a heuristic or scenario (by stable id) that journal facts contradict. Give the reason in one line and cite the contradicting facts (seq). The struck line stays as a record.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"id":{"type":"string"},"reason":{"type":"string"},"cites":{"type":"array","items":{"type":"integer"},"minItems":1}},"required":["agent","id","reason","cites"],"additionalProperties":false}"#,
    handler: strike,
};

pub(crate) const APPEND_LESSON: LaneTool = LaneTool {
    name: "playbook_append_lesson",
    description: "Append one lesson to your own playbook's Lessons. Cite the journal facts (seq) that taught it. Past the lesson limit this is refused with consolidate_required: propose a playbook_revise heuristic that lists the lesson numbers it consolidates.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"text":{"type":"string"},"cites":{"type":"array","items":{"type":"integer"},"minItems":1}},"required":["agent","text","cites"],"additionalProperties":false}"#,
    handler: append_lesson,
};

pub(crate) const REVISE: LaneTool = LaneTool {
    name: "playbook_revise",
    description: "Replace or add one heuristic or scenario (by stable id) in a playbook. A provisional change to your own playbook applies at once when your profile allows self-tuning; any other change becomes a user approval. consolidates lists the 1-based lesson numbers the change folds in: they leave Lessons, and the change always needs approval.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"section":{"enum":["heuristics","scenarios"]},"id":{"type":"string"},"change":{"type":"string"},"provisional":{"type":"boolean"},"consolidates":{"type":"array","items":{"type":"integer","minimum":1}}},"required":["agent","section","id","change","provisional"],"additionalProperties":false}"#,
    handler: revise,
};

pub(crate) const ROLLBACK: LaneTool = LaneTool {
    name: "playbook_rollback",
    description: "Restore an earlier playbook revision as a new revision. Applies at once on your own playbook when your profile allows self-tuning; otherwise it becomes a user approval.",
    parameters: r#"{"type":"object","properties":{"agent":{"type":"string"},"revision":{"type":"integer"}},"required":["agent","revision"],"additionalProperties":false}"#,
    handler: revise,
};

#[cfg(test)]
mod drift_and_owner_tests {
    use super::*;
    use crate::profile_agents::{ToolCatalog, parse, store as agents_store};
    use crate::tool_registry::{ToolRegistry, ToolSurface};
    use rusqlite::{Connection, params};
    use std::path::PathBuf;

    struct Fixture {
        root: PathBuf,
        workspace: PathBuf,
        db: Connection,
        cause: i64,
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn setup_fixture(label: &str) -> Result<Fixture> {
        let root = std::env::temp_dir().join(format!(
            "playbooks-f4-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace)?;
        std::fs::write(root.join("synth-code.toml"), include_str!("../../synth-code.toml"))?;
        let mut db = crate::journal::open(&root)?;
        let tx = db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [workspace.to_string_lossy()])?;
        tx.execute("INSERT INTO runs VALUES('run-1')", [])?;
        tx.execute("INSERT INTO run_state VALUES('run-1','active')", [])?;
        let cause = crate::journal::append_test_fact(&tx, "run-1", "run.started", 0, serde_json::json!({}))?;
        tx.execute("INSERT INTO turns VALUES('run-1','turn-1','side',?,NULL)", params![cause])?;
        let agents_json = r#"[{"name":"advisor","role":"side","enabled":true,"prompt":{"document":{"id":"agent.playbook/advisor"}},"tools":["playbook_append_lesson","playbook_revise","playbook_rollback"],"wake":{"cadence":"none","signals":[]},"context":{"items":[]},"self_tune":false,"grants":{"queue_to":[],"revise_others":false,"workspace_write":false}}]"#;
        let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
        agents_store::seed(&tx, "run-1", &parse(agents_json)?, &catalog, &agents_store::ChangeActor::User)?;
        tx.commit()?;
        Ok(Fixture { root, workspace, db, cause })
    }

    #[test]
    fn post_first_turn_workspace_playbook_edit_emits_structured_warning() -> Result<()> {
        let mut fixture = setup_fixture("drift")?;
        let playbook_dir = fixture.workspace.join("synth_code_plugins/subagents/playbooks");
        std::fs::create_dir_all(&playbook_dir)?;
        let ws_file = playbook_dir.join("advisor.md");
        let initial = "# Advisor\n\n## Heuristics\n\n- **A-H1.** Initial rule.\n\n## Scenarios\n\n## Lessons\n";
        std::fs::write(&ws_file, initial)?;
        let at = ReadAt { run: "run-1", cause: fixture.cause, turn: Some("turn-1") };

        let tx = fixture.db.transaction()?;
        let seeded = store::current_or_seed_with_warning(&tx, at, "advisor")?.map_err(|r| anyhow::anyhow!("{r}"))?;
        assert_eq!(seeded.playbook.revision, 1);
        assert!(seeded.workspace_warning.is_none());

        let edited = "# Advisor\n\n## Heuristics\n\n- **A-H1.** Edited after turn one.\n\n## Scenarios\n\n## Lessons\n";
        std::fs::write(&ws_file, edited)?;
        let after = store::current_or_seed_with_warning(&tx, at, "advisor")?.map_err(|r| anyhow::anyhow!("{r}"))?;
        let warning = after
            .workspace_warning
            .ok_or_else(|| anyhow::anyhow!("expected drift warning after post-turn edit"))?;
        assert_eq!(warning.code, store::WORKSPACE_PLAYBOOK_DIVERGED);
        assert_eq!(warning.agent, "advisor");
        assert_eq!(warning.latched_revision, 1);
        assert_ne!(warning.latched_sha256, warning.workspace_sha256);

        let step = StepContext { run: "run-1", identity: "run-1/turn-1", step: 0, turn: "turn-1", actor: "advisor", cause: fixture.cause };
        let args = format!(r#"{{"agent":"advisor","text":"captured after drift","cites":[{}]}}"#, fixture.cause);
        let dispatch = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(
            &tx,
            &step,
            &ToolCall { call_id: "c-drift", name: "playbook_append_lesson", arguments: &args },
        )?;
        let settled = dispatch
            .settled_output()
            .ok_or_else(|| anyhow::anyhow!("append_lesson did not settle immediately"))?;
        let payload: serde_json::Value = serde_json::from_str(&settled)?;
        assert_eq!(payload["output"]["warning"]["code"], store::WORKSPACE_PLAYBOOK_DIVERGED);
        assert_eq!(payload["output"]["warning"]["latched_revision"], 1);
        Ok(())
    }

    #[test]
    fn user_add_heuristic_and_rollback_previous_fail_closed_without_prior_revision() -> Result<()> {
        let mut fixture = setup_fixture("owner-ops")?;
        let at = ReadAt { run: "run-1", cause: fixture.cause, turn: None };
        let tx = fixture.db.transaction()?;

        assert_eq!(
            user_rollback_previous(&tx, at, "advisor")?,
            Err(PlaybookRefusal::RevisionUnknown { revision: 0 })
        );
        let seeded = store::current_or_seed(&tx, at, "advisor")?.map_err(|r| anyhow::anyhow!("{r}"))?;
        assert_eq!(
            user_rollback_previous(&tx, at, "advisor")?,
            Err(PlaybookRefusal::RevisionUnknown { revision: 0 })
        );
        assert_eq!(
            user_add_heuristic(&tx, at, "advisor", "bad id!", "text", false)?,
            Err(PlaybookRefusal::ItemIdInvalid)
        );
        let added = user_add_heuristic(&tx, at, "advisor", "A-H99", "Always check baseline variance.", false)?
            .map_err(|r| anyhow::anyhow!("{r}"))?;
        assert_eq!(added.playbook.revision, 2);
        assert!(added.playbook.body.contains("- **A-H99.** Always check baseline variance."));
        let author: String = tx.query_row("SELECT author FROM playbook_revisions WHERE agent='advisor' AND rev=2", [], |r| r.get(0))?;
        assert_eq!(author, "owner");

        let rolled = user_rollback_previous(&tx, at, "advisor")?.map_err(|r| anyhow::anyhow!("{r}"))?;
        assert_eq!(rolled.playbook.revision, 3);
        assert_eq!(rolled.playbook.body, seeded.body);
        assert!(store::at(&tx, "advisor", 2)?.is_some(), "revision 2 stays preserved in history");
        Ok(())
    }
}
