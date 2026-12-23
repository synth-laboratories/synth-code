//! Playbook store and tools on a real journal (SYN-6432). Seeds are the pack files, read at
//! runtime from the crate root (the test working directory).

use anyhow::Result;
use rusqlite::{Connection, Transaction, params};
use serde::Serialize;
use std::path::PathBuf;

use super::edit::{self, Section};
use super::{JournalPlaybooks, PlaybookRefusal, PlaybookSource, ReadAt, store};
use crate::profile_agents::{ToolCatalog, parse, store as agents_store};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface, refused};
use engine_core::limits::{PLAYBOOK_LESSONS_MAX, PLAYBOOK_LINES_MAX};

const RUN: &str = "playbook-run-1";
const NEXT_RUN: &str = "playbook-run-2";
const TURN: &str = "turn-1";
const IDENTITY: &str = "playbook-run-1/turn-1";

#[derive(Serialize)]
struct Empty {}

fn agents(self_tune: bool) -> String {
    let entry = |name: &str, revise_others: bool| {
        format!(
            r#"{{"name":"{name}","role":"side","enabled":true,"prompt":{{"document":{{"id":"agent.playbook/{name}"}}}},
            "tools":["playbook_append_lesson","playbook_revise","playbook_rollback"],
            "wake":{{"cadence":"none","signals":[]}},"context":{{"items":[]}},"self_tune":{self_tune},
            "grants":{{"queue_to":[],"revise_others":{revise_others},"workspace_write":false}}}}"#
        )
    };
    format!("[{},{}]", entry("manager", true), entry("advisor", false))
}

struct Journal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn start_run(db: &mut Connection, run: &str, self_tune: bool) -> Result<i64> {
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [run])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [run])?;
    let cause = crate::journal::append_test_fact(&tx, run, "run.started", 0, Empty {})?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![run, TURN, cause])?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    agents_store::seed(&tx, run, &parse(&agents(self_tune))?, &catalog, &agents_store::ChangeActor::User)?;
    tx.commit()?;
    Ok(cause)
}

fn journal(label: &str, self_tune: bool) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "playbooks-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    // The shipped policy: the playbook tools are in `[temper.tools.sideagent]`.
    std::fs::write(dir.join("synth-code.toml"), include_str!("../../synth-code.toml"))?;
    let mut db = crate::journal::open(&dir)?;
    let cause = start_run(&mut db, RUN, self_tune)?;
    Ok(Journal { dir, db, cause })
}

fn step<'a>(run: &'a str, actor: &'a str, cause: i64) -> StepContext<'a> {
    StepContext { run, identity: IDENTITY, step: 0, turn: TURN, actor, cause }
}

fn call<'a>(call_id: &'a str, name: &'a str, arguments: &'a str) -> ToolCall<'a> {
    ToolCall { call_id, name, arguments }
}

fn dispatch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(tx, step, call)
}

fn output(dispatch: ToolDispatch) -> Result<serde_json::Value> {
    let text = dispatch.settled_output().ok_or_else(|| anyhow::anyhow!("playbook tool awaited approval"))?;
    Ok(serde_json::from_str(&text)?)
}

fn current(tx: &Transaction, agent: &str) -> Result<super::Playbook> {
    store::current(tx, agent)?.ok_or_else(|| anyhow::anyhow!("no playbook revision"))
}

fn lesson(cause: i64) -> String {
    format!(r#"{{"agent":"manager","text":"steers on retry loops were heeded","cites":[{cause}]}}"#)
}

#[test]
fn appended_lesson_survives_into_a_new_run_in_the_same_workspace() -> Result<()> {
    let mut journal = journal("persist", false)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    let first = output(dispatch(&tx, &manager, &call("c1", "playbook_append_lesson", &lesson(journal.cause)))?)?;
    assert_eq!(first["output"]["revision"], 2, "{first}");
    // Replay: the same call key returns the recorded receipt and writes nothing.
    let again = output(dispatch(&tx, &manager, &call("c1", "playbook_append_lesson", &lesson(journal.cause)))?)?;
    assert_eq!(again, first);
    let revised: i64 =
        tx.query_row(
            "SELECT count(*) FROM events e JOIN playbook_revisions p ON p.run=e.run AND p.seq=e.seq
             JOIN surface_fact_heads h ON h.run=e.run AND h.kind='agent.playbook.revised'
             WHERE e.kind='source.fact'",
            [],
            |r| r.get(0),
        )?;
    assert_eq!(revised, 2, "seed + one lesson");
    tx.commit()?;

    let next_cause = start_run(&mut journal.db, NEXT_RUN, false)?;
    let tx = journal.db.transaction()?;
    let at = ReadAt { run: NEXT_RUN, cause: next_cause, turn: None };
    let playbook = JournalPlaybooks.current(&tx, at, "manager")?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
    assert_eq!(playbook.revision, 2);
    assert!(playbook.body.contains(&format!("- [{RUN}] steers on retry loops were heeded (facts: {})", journal.cause)));
    Ok(())
}

#[test]
fn uncited_or_miscited_lesson_is_refused() -> Result<()> {
    // Guards: `LessonUncited` in `edit::append_lesson`, `check_cites` in `tools::append_lesson`.
    let mut journal = journal("uncited", false)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    let uncited = r#"{"agent":"manager","text":"a hunch","cites":[]}"#;
    assert_eq!(
        output(dispatch(&tx, &manager, &call("c1", "playbook_append_lesson", uncited))?)?,
        serde_json::json!({"status":"refused","code":"lesson_uncited"})
    );
    let ghost = r#"{"agent":"manager","text":"a hunch","cites":[999999]}"#;
    assert_eq!(
        output(dispatch(&tx, &manager, &call("c2", "playbook_append_lesson", ghost))?)?,
        serde_json::json!({"status":"refused","code":"cite_unknown","seq":999999})
    );
    // Only the agent itself appends lessons, even with `revise_others`.
    let other = format!(r#"{{"agent":"advisor","text":"x","cites":[{}]}}"#, journal.cause);
    assert_eq!(dispatch(&tx, &manager, &call("c3", "playbook_append_lesson", &other))?, refused(ToolRefusalCode::AgentChangeNotGranted));
    assert_eq!(current(&tx, "manager")?.revision, 1, "only the seed");
    Ok(())
}

const PROVISIONAL: &str = r#"{"agent":"manager","section":"heuristics","id":"M-H3","change":"Quote the goal back when work drifts.","provisional":true}"#;

#[test]
fn provisional_self_tuned_edit_applies_and_rolls_back() -> Result<()> {
    // Guard: `own && self_applied && caller.self_tune` in `tools::authority`.
    let mut journal = journal("provisional", true)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    let applied = output(dispatch(&tx, &manager, &call("c1", "playbook_revise", PROVISIONAL))?)?;
    assert_eq!(applied["output"]["revision"], 2, "{applied}");
    let seed = store::at(&tx, "manager", 1)?.ok_or_else(|| anyhow::anyhow!("seed"))?;
    let edited = current(&tx, "manager")?;
    assert!(edited.body.contains("- **M-H3.** Quote the goal back when work drifts. *(provisional)*"));
    assert!(!edited.body.contains("Treat drift from the goal"), "the old item and its continuation are replaced");
    let rolled = output(dispatch(&tx, &manager, &call("c2", "playbook_rollback", r#"{"agent":"manager","revision":1}"#))?)?;
    assert_eq!(rolled["output"]["revision"], 3);
    assert_eq!(current(&tx, "manager")?.body, seed.body, "rollback restores the seed as a new revision");
    let authors: Vec<String> = tx
        .prepare("SELECT author||'/'||operation FROM playbook_revisions WHERE agent='manager' ORDER BY rev")?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(authors, ["seed/seed", "agent:manager/revise", "agent:manager/rollback"]);
    let unknown = output(dispatch(&tx, &manager, &call("c3", "playbook_rollback", r#"{"agent":"manager","revision":9}"#))?)?;
    assert_eq!(unknown, serde_json::json!({"status":"refused","code":"revision_unknown","revision":9}));
    Ok(())
}

#[test]
fn non_provisional_edit_becomes_an_approval_that_applies_on_delivery() -> Result<()> {
    // Guard: the NeedsApproval arm of `tools::authority`, and the `// lane:playbook` arm in
    // `agent_tools::profile::deliver`.
    let mut journal = journal("approval", true)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    let firm = PROVISIONAL.replace("\"provisional\":true", "\"provisional\":false");
    let ToolDispatch::AwaitingApproval { effect_id, digest } = dispatch(&tx, &manager, &call("c1", "playbook_revise", &firm))? else {
        anyhow::bail!("non-provisional edit did not propose");
    };
    assert_eq!(current(&tx, "manager")?.revision, 1, "nothing applies before approval");
    // Manager proposes to Advisor's playbook even when provisional: other playbooks need approval.
    let other = PROVISIONAL.replace("\"manager\"", "\"advisor\"").replace("M-H3", "A-H1");
    assert!(matches!(dispatch(&tx, &manager, &call("c2", "playbook_revise", &other))?, ToolDispatch::AwaitingApproval { .. }));
    // Advisor has no `revise_others`: Manager's playbook is not its to change.
    let advisor = step(RUN, "advisor", journal.cause);
    assert_eq!(dispatch(&tx, &advisor, &call("c3", "playbook_revise", PROVISIONAL))?, refused(ToolRefusalCode::AgentChangeNotGranted));
    crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
    tx.commit()?;
    let crate::effect_delivery::Step::Perform(pending) = crate::effect_delivery::execute(&mut journal.db, RUN, &effect_id, &|| {})? else {
        anyhow::bail!("approved playbook effect did not dispatch");
    };
    let db = &mut journal.db;
    let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
    let tx = journal.db.transaction()?;
    let applied = current(&tx, "manager")?;
    assert_eq!(applied.revision, 2);
    assert!(applied.body.contains("- **M-H3.** Quote the goal back when work drifts.\n"));
    let author: String = tx.query_row("SELECT author FROM playbook_revisions WHERE agent='manager' AND rev=2", [], |r| r.get(0))?;
    assert_eq!(author, "owner:approved:manager");
    Ok(())
}

#[test]
fn self_tune_off_keeps_provisional_edits_behind_approval() -> Result<()> {
    // Guard: `caller.self_tune` (default false) in `tools::authority`.
    let mut journal = journal("no-self-tune", false)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    assert!(matches!(dispatch(&tx, &manager, &call("c1", "playbook_revise", PROVISIONAL))?, ToolDispatch::AwaitingApproval { .. }));
    Ok(())
}

#[test]
fn lesson_and_line_caps_hold() -> Result<()> {
    let seed = std::fs::read_to_string(pack_seed("manager"))?;
    // Guard: the `PLAYBOOK_LESSONS_MAX` check in `edit::append_lesson`.
    let mut body = seed.clone();
    for i in 0..PLAYBOOK_LESSONS_MAX {
        body = edit::append_lesson(&body, RUN, &format!("lesson {i}"), &[1])?;
    }
    assert_eq!(edit::lesson_count(&body)?, PLAYBOOK_LESSONS_MAX);
    assert_eq!(
        edit::append_lesson(&body, RUN, "one more", &[1]),
        Err(PlaybookRefusal::ConsolidateRequired { lessons: PLAYBOOK_LESSONS_MAX, max: PLAYBOOK_LESSONS_MAX })
    );
    // Guard: the `PLAYBOOK_LINES_MAX` check in `edit::join`, on revise.
    let mut long = seed.clone();
    let mut id = 0;
    let refusal = loop {
        id += 1;
        match edit::revise_item(&long, Section::Heuristics, &format!("X-H{id}"), "filler", false) {
            Ok(next) => long = next,
            Err(refusal) => break refusal,
        }
    };
    assert_eq!(refusal, PlaybookRefusal::SizeExceeded { lines: PLAYBOOK_LINES_MAX + 1, max: PLAYBOOK_LINES_MAX });
    assert_eq!(long.lines().count(), PLAYBOOK_LINES_MAX);
    Ok(())
}

#[test]
fn unknown_agent_never_reads_a_seed_path() -> Result<()> {
    // Guard: `is_agent` in `store::current_or_seed` (also bounds the seed path).
    let mut journal = journal("unknown", false)?;
    let tx = journal.db.transaction()?;
    let at = ReadAt { run: RUN, cause: journal.cause, turn: None };
    assert_eq!(JournalPlaybooks.current(&tx, at, "../README")?, Err(PlaybookRefusal::AgentUnknown));
    // A workspace policy naming a seed that resolves in no root is the typed absence.
    let shipped = include_str!("../../synth-code.toml");
    std::fs::write(
        journal.dir.join("synth-code.toml"),
        shipped.replace("playbooks/manager.md", "playbooks/absent-manager.md"),
    )?;
    assert_eq!(JournalPlaybooks.current(&tx, at, "manager")?, Err(PlaybookRefusal::SeedMissing));
    Ok(())
}

fn pack_seed(agent: &str) -> std::path::PathBuf {
    let rel = format!("synth_code_plugins/subagents/playbooks/{agent}.md");
    let manifest_dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let direct = manifest_dir.join(&rel);
    if direct.exists() {
        direct
    } else {
        manifest_dir.join("../../python/src").join(rel)
    }
}

/// Bind the workspace target to `root` (outside the repo), as `/bind` does.
fn bind(tx: &Transaction, root: &std::path::Path) -> Result<()> {
    tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [root.to_string_lossy()])?;
    Ok(())
}

#[test]
fn a_workspace_outside_the_repo_still_seeds_from_the_runtime_pack() -> Result<()> {
    // Guard: seeds resolve through `docs::playbook_seed` (workspace target, then the pack compiled
    // into the runtime), never a cwd-relative path; the bound workspace has no pack files.
    let mut journal = journal("outside", false)?;
    let outside = journal.dir.join("elsewhere");
    std::fs::create_dir_all(&outside)?;
    let tx = journal.db.transaction()?;
    bind(&tx, &outside)?;
    let seed = crate::turn_context::docs::playbook_seed(&tx, "manager")?;
    assert!(
        matches!(&seed.lookup, crate::turn_context::docs::DocLookup::Found { origin: crate::turn_context::docs::DocOrigin::Pack, .. }),
        "{seed:?}"
    );
    let at = ReadAt { run: RUN, cause: journal.cause, turn: None };
    let playbook = JournalPlaybooks.current(&tx, at, "manager")?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
    assert_eq!((playbook.revision, playbook.body), (1, std::fs::read_to_string(pack_seed("manager"))?));
    // A workspace copy of the seed wins over the pack (the role-doc resolution order).
    let own = outside.join("synth_code_plugins/subagents/playbooks");
    std::fs::create_dir_all(&own)?;
    std::fs::write(own.join("advisor.md"), "# advisor (workspace)\n")?;
    let advisor = JournalPlaybooks.current(&tx, at, "advisor")?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
    assert_eq!(advisor.body, "# advisor (workspace)\n");
    Ok(())
}

fn provisional(cause: i64) -> String {
    format!(r#"{{"agent":"manager","section":"heuristics","id":"M-H9","change":"steer at 2 identical failures (fact {cause})","provisional":true}}"#)
}

#[test]
fn core_promotes_a_provisional_heuristic_and_side_agents_never_can() -> Result<()> {
    let mut journal = journal("promote", true)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    output(dispatch(&tx, &manager, &call("c1", "playbook_revise", &provisional(journal.cause)))?)?;
    assert!(current(&tx, "manager")?.body.contains("*(provisional)*"));
    let promote = r#"{"agent":"manager","id":"M-H9"}"#;
    // Guard: the class grant (`[temper.tools.sideagent]` has no playbook_promote).
    assert_eq!(dispatch(&tx, &manager, &call("c2", "playbook_promote", promote))?, refused(ToolRefusalCode::ToolNotGranted));
    // Guard: `curator` refuses any profile agent even when its class were granted.
    let side_ctx = step(RUN, "manager", journal.cause);
    assert_eq!(
        (super::tools::PROMOTE.handler)(&tx, &side_ctx, &call("c3", "playbook_promote", promote))?,
        refused(ToolRefusalCode::AgentChangeNotGranted)
    );
    let core = step(RUN, "core", journal.cause);
    let receipt = output(dispatch(&tx, &core, &call("c4", "playbook_promote", promote))?)?;
    assert_eq!(receipt["output"]["revision"], 3, "{receipt}");
    let body = current(&tx, "manager")?.body;
    assert!(body.contains("- **M-H9.** steer at 2 identical failures") && !body.contains("*(provisional)*"), "{body}");
    let author: (String, String) = tx.query_row(
        "SELECT author,operation FROM playbook_revisions WHERE agent='manager' AND rev=3",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    assert_eq!(author, ("core:core".to_owned(), "promote".to_owned()));
    // Guard: `promote_item` refuses a non-provisional item and an unknown id.
    let again = output(dispatch(&tx, &core, &call("c5", "playbook_promote", promote))?)?;
    assert_eq!(again["code"], "not_provisional", "{again}");
    let unknown = output(dispatch(&tx, &core, &call("c6", "playbook_promote", r#"{"agent":"manager","id":"M-H99"}"#))?)?;
    assert_eq!(unknown["code"], "item_unknown", "{unknown}");
    Ok(())
}

#[test]
fn strike_records_reason_and_cites_and_is_attributed() -> Result<()> {
    let mut journal = journal("strike", false)?;
    let tx = journal.db.transaction()?;
    let core = step(RUN, "core", journal.cause);
    let cause = journal.cause;
    let strike = format!(r#"{{"agent":"manager","id":"M-H4","reason":"user asked for steers on approvals","cites":[{cause}]}}"#);
    let receipt = output(dispatch(&tx, &core, &call("c1", "playbook_strike", &strike))?)?;
    assert_eq!(receipt["output"]["revision"], 2, "{receipt}");
    let body = current(&tx, "manager")?.body;
    assert!(body.contains(&format!("- ~~**M-H4.**~~ struck [{RUN}]: user asked for steers on approvals (facts: {cause})")), "{body}");
    assert!(!body.contains("- **M-H4.**"));
    let fact: String = tx.query_row(
        "SELECT p.author FROM playbook_revisions p JOIN events e ON e.run=p.run AND e.seq=p.seq WHERE p.agent='manager' AND p.rev=2",
        [],
        |r| r.get(0),
    )?;
    assert_eq!(fact, "core:core");
    // Guard: strike again is AlreadyStruck, not a silent rewrite.
    let again = output(dispatch(&tx, &core, &call("c2", "playbook_strike", &strike))?)?;
    assert_eq!(again["code"], "already_struck", "{again}");
    // Guard: cites must be facts of this run; an empty cite list is StrikeUncited.
    let bad = r#"{"agent":"manager","id":"M-H5","reason":"r","cites":[999999]}"#;
    assert_eq!(output(dispatch(&tx, &core, &call("c3", "playbook_strike", bad))?)?["code"], "cite_unknown");
    let none = r#"{"agent":"manager","id":"M-H5","reason":"r","cites":[]}"#;
    assert_eq!(output(dispatch(&tx, &core, &call("c4", "playbook_strike", none))?)?["code"], "strike_uncited");
    // Guard: a side agent strikes only its own playbook (`curator`).
    let advisor = step(RUN, "advisor", cause);
    assert_eq!(
        (super::tools::STRIKE.handler)(&tx, &advisor, &call("c5", "playbook_strike", &strike))?,
        refused(ToolRefusalCode::AgentChangeNotGranted)
    );
    Ok(())
}

#[test]
fn playbook_read_lists_revisions_for_the_side_pane() -> Result<()> {
    let mut journal = journal("read", false)?;
    let tx = journal.db.transaction()?;
    let manager = step(RUN, "manager", journal.cause);
    output(dispatch(&tx, &manager, &call("c1", "playbook_append_lesson", &lesson(journal.cause)))?)?;
    let history = super::read::history(&tx, "manager")?;
    assert_eq!(history.document, "agent.playbook/manager");
    let ops: Vec<_> = history.revisions.iter().map(|r| (r.revision, r.operation.as_str(), r.author.as_str())).collect();
    assert_eq!(ops, [(1, "seed", "seed"), (2, "lesson", "agent:manager")]);
    assert!(super::read::history(&tx, "advisor")?.revisions.is_empty(), "the read never seeds");
    let wire = serde_json::to_value(crate::journal_reply::CommandReply::from(history))?;
    assert_eq!(wire["revisions"][1]["revision"], 2);
    Ok(())
}

/// Past the lesson limit the agent proposes a consolidation: a heuristic that names the lessons
/// it folds in. Even provisional and self-tuned, it is an approval; once approved the lessons
/// leave the current revision (the previous one keeps them) and lessons append again.
#[test]
fn a_full_lessons_section_consolidates_through_an_approval() -> Result<()> {
    let mut journal = journal("consolidate", true)?;
    let tx = journal.db.transaction()?;
    let seeded = store::current_or_seed(&tx, ReadAt { run: RUN, cause: journal.cause, turn: None }, "manager")?
        .map_err(|r| anyhow::anyhow!("{r:?}"))?;
    let mut body = seeded.body;
    for i in 0..PLAYBOOK_LESSONS_MAX {
        body = edit::append_lesson(&body, RUN, &format!("lesson {i}"), &[journal.cause])?;
    }
    store::write(&tx, RUN, "manager", &body, store::Author::Agent("manager"), store::Operation::Lesson, journal.cause, None)?;
    let manager = step(RUN, "manager", journal.cause);
    let full = output(dispatch(&tx, &manager, &call("c1", "playbook_append_lesson", &lesson(journal.cause)))?)?;
    assert_eq!(full["code"], "consolidate_required", "{full}");
    let numbers: Vec<String> = (1..=PLAYBOOK_LESSONS_MAX).map(|n| n.to_string()).collect();
    let consolidate = format!(
        r#"{{"agent":"manager","section":"heuristics","id":"M-H9","change":"Retry loops: steer once, then escalate.","provisional":true,"consolidates":[{}]}}"#,
        numbers.join(",")
    );
    // Guard: `Change::self_applied` keeps a consolidation behind approval even when self-tuned.
    let ToolDispatch::AwaitingApproval { effect_id, digest } = dispatch(&tx, &manager, &call("c2", "playbook_revise", &consolidate))? else {
        anyhow::bail!("a consolidation applied without approval");
    };
    // Guard: `edit::consolidate_lessons` refuses a lesson number the section does not hold.
    let past = consolidate.replace(&format!("{}]", PLAYBOOK_LESSONS_MAX), &format!("{}]", PLAYBOOK_LESSONS_MAX + 1));
    let unknown = output(dispatch(&tx, &manager, &call("c3", "playbook_revise", &past))?)?;
    assert_eq!(unknown["code"], "lesson_unknown", "{unknown}");
    crate::effect_delivery::approve(&tx, RUN, &effect_id, &digest)?;
    tx.commit()?;
    let crate::effect_delivery::Step::Perform(pending) = crate::effect_delivery::execute(&mut journal.db, RUN, &effect_id, &|| {})? else {
        anyhow::bail!("approved consolidation did not dispatch");
    };
    let db = &mut journal.db;
    let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
    let tx = journal.db.transaction()?;
    let applied = current(&tx, "manager")?;
    assert_eq!(edit::lesson_count(&applied.body)?, 0);
    assert!(applied.body.contains("- **M-H9.** Retry loops: steer once, then escalate. *(provisional)*"));
    assert_eq!(edit::lesson_count(&store::at(&tx, "manager", applied.revision - 1)?.map(|p| p.body).unwrap_or_default())?, PLAYBOOK_LESSONS_MAX);
    let manager = step(RUN, "manager", journal.cause);
    let again = output(dispatch(&tx, &manager, &call("c4", "playbook_append_lesson", &lesson(journal.cause)))?)?;
    assert_eq!(again["output"]["revision"], applied.revision + 1, "{again}");
    Ok(())
}
