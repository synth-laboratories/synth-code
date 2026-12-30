//! A person forks the conversation with Core: the new run goes on from it, the original stays as it was.

use super::{apply, shared_conversation::fixture};
use crate::protocol::Request;
use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use serde_json::{Value, json};

const SOURCE: &str = "routing";
const PROVIDER: &str = "inkling-2-mini";

fn in_child(name: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let test = format!("journal::routing_tests::forked_run::{name}");
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &test])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its provider child");
    Ok(true)
}

fn send(db: &mut Connection, run: &str, command: Value) -> Result<()> {
    let request: Request = serde_json::from_value(json!({"version":2,"run":run,"command":command}))?;
    apply(db, request)?;
    Ok(())
}

fn fork(db: &mut Connection, run: &str, into: &str) -> Result<Value> {
    send(db, run, json!({"op":"fork","into":into}))?;
    let raw: String = db.query_row(
        "SELECT payload FROM events WHERE run=? AND kind='run.forked'", [into], |row| row.get(0))?;
    Ok(serde_json::from_str(&raw)?)
}

#[cfg(not(feature = "public-edition"))]
#[test]
fn a_branch_does_not_inherit_permission_to_write() -> Result<()> {
    use crate::profiles::{WorkspacePermissions, configure, load_active};

    if in_child("a_branch_does_not_inherit_permission_to_write")? {
        return Ok(());
    }
    let mut db = fixture()?;
    ask(&mut db, SOURCE, "one", "Which trial failed?")?;
    answer(&mut db, SOURCE, "one", "The third.")?;
    let (revision, mut profile) = load_active(&db, SOURCE)?;
    profile.permissions = Some(WorkspacePermissions::Yolo);
    configure(&mut db, SOURCE, profile, Some(&revision))?;
    fork(&mut db, SOURCE, "branch")?;
    assert_eq!(load_active(&db, SOURCE)?.1.permissions, Some(WorkspacePermissions::Yolo));
    assert_eq!(load_active(&db, "branch")?.1.permissions, Some(WorkspacePermissions::Manual));
    Ok(())
}

/// The owner's words to Core in `run`; the context that its turn is dispatched with.
fn ask(db: &mut Connection, run: &str, id: &str, text: &str) -> Result<String> {
    send(db, run, json!({"op":"submit_input","id":id,"target":"core",
        "parts":[{"type":"text","text":text}],"expected_turn_id":null}))?;
    let Some(crate::advice::jobs::Claim::Dispatch { id: claimed, work, .. }) = crate::input_queue::claim(db)? else {
        anyhow::bail!("the input {id} did not dispatch");
    };
    assert_eq!(claimed, id);
    Ok(work.context().to_owned())
}

fn answer(db: &mut Connection, run: &str, id: &str, text: &str) -> Result<()> {
    let receipt = serde_json::from_value(json!({
        "provider":PROVIDER,"thread":"thread","turn":format!("provider-{id}"),
        "messages":[{"message_id":format!("reply-{id}"),"index":0,"phase":"final","text":text,"stream_final":true}],
        "usage":{"input_tokens":20,"output_tokens":5,"total_tokens":25}
    }))?;
    crate::turn_settlement::finish(db, run, id, crate::worker::AdapterOutcome::Complete(receipt))?;
    Ok(())
}

fn stop(db: &mut Connection, run: &str, id: &str) -> Result<()> {
    send(db, run, json!({"op":"cancel","id":id}))?;
    let stopped = crate::fault::EngineFault::new("engine", crate::fault::Stage::Provider,
        crate::fault::FaultCode::CancelRequested, "stopped", crate::fault::FaultIds::turn(run, id));
    crate::turn_settlement::finish(db, run, id, crate::worker::AdapterOutcome::failure(stopped))?;
    Ok(())
}

/// Every fact of `run`, as the journal holds it.
fn journal(db: &Connection, run: &str) -> Result<Vec<(i64, String, String)>> {
    Ok(db
        .prepare("SELECT seq,kind,payload FROM events WHERE run=? ORDER BY seq")?
        .query_map([run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

fn carried(db: &Connection, run: &str) -> Result<Vec<Value>> {
    journal(db, run)?
        .into_iter()
        .filter(|(_, kind, _)| kind == "history.carried")
        .map(|(_, _, payload)| Ok(serde_json::from_str(&payload)?))
        .collect()
}

#[test]
fn a_fork_goes_on_from_the_conversation_and_the_original_is_unchanged() -> Result<()> {
    if in_child("a_fork_goes_on_from_the_conversation_and_the_original_is_unchanged")? {
        return Ok(());
    }
    let mut db = fixture()?;
    ask(&mut db, SOURCE, "one", "Is curious better than baseline?")?;
    answer(&mut db, SOURCE, "one", "Curious is better on train.")?;
    ask(&mut db, SOURCE, "two", "Try seed 6.")?;
    stop(&mut db, SOURCE, "two")?;
    // A running answer does not hold the fork up, and is not part of it.
    ask(&mut db, SOURCE, "three", "Try seed 7.")?;
    let before = journal(&db, SOURCE)?;

    let receipt = fork(&mut db, SOURCE, "branch")?;
    assert_eq!((&receipt["source"], &receipt["exchanges"], &receipt["unfinished"]), (&json!(SOURCE), &json!(2), &json!(1)));
    assert_eq!(journal(&db, SOURCE)?, before, "the original has no new fact");
    let said = carried(&db, "branch")?;
    assert_eq!(said[0], json!({"speaker":"owner","source_turn":"one","text":"Is curious better than baseline?"}));
    assert_eq!(said[1], json!({"speaker":"core","source_turn":"one","outcome":"completed","text":"Curious is better on train."}));
    assert_eq!((&said[3]["outcome"], said[3].get("text")), (&json!("cancelled"), None), "a stopped answer stays stopped");
    let acting: i64 = db.query_row(
        "SELECT (SELECT count(*) FROM turns WHERE run=?1)+(SELECT count(*) FROM jobs WHERE run=?1)
              +(SELECT count(*) FROM input_queue WHERE run=?1)+(SELECT count(*) FROM effects WHERE run=?1)",
        ["branch"], |row| row.get(0))?;
    assert_eq!(acting, 0, "nothing that acts, and no usage, is taken over");

    // Both go on, and neither hears the other.
    let context = ask(&mut db, "branch", "four", "Which seed regressed?")?;
    for line in ["Owner: Is curious better than baseline?", "You: Curious is better on train.", "Owner: Try seed 6."] {
        assert!(context.contains(line), "{line} is missing: {context}");
    }
    assert!(!context.contains("Try seed 7."), "{context}");
    answer(&mut db, "branch", "four", "Seed 6 regressed.")?;
    answer(&mut db, SOURCE, "three", "Seed 7 held.")?;
    let context = ask(&mut db, SOURCE, "five", "And now?")?;
    assert!(context.contains("Seed 7 held.") && !context.contains("Seed 6 regressed."), "{context}");
    Ok(())
}

#[test]
fn a_fork_of_a_fork_carries_both_parts_and_long_answers() -> Result<()> {
    if in_child("a_fork_of_a_fork_carries_both_parts_and_long_answers")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let long = "seed 6 regressed\n".repeat(crate::budgets::LIMITS.inline_text_bytes / 16);
    ask(&mut db, SOURCE, "one", "First?")?;
    answer(&mut db, SOURCE, "one", &long)?;
    fork(&mut db, SOURCE, "branch")?;
    ask(&mut db, "branch", "two", "Second?")?;
    answer(&mut db, "branch", "two", "Two.")?;
    assert_eq!(fork(&mut db, "branch", "twig")?["exchanges"], json!(2));
    let said = carried(&db, "twig")?;
    let digest = said[1]["text_ref"]["sha256"].as_str().context("a long answer is stored once")?;
    let readable: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM run_blobs WHERE run=? AND sha256=?)",
        params!["twig", digest], |row| row.get(0))?;
    assert!(readable, "the new run may read it");
    let context = ask(&mut db, "twig", "three", "Third?")?;
    let (first, second) = (context.find("Owner: First?"), context.find("Owner: Second?"));
    assert!(first.is_some() && first < second, "{context}");
    Ok(())
}

#[test]
fn a_fork_is_made_once_and_refused_with_its_reason() -> Result<()> {
    if in_child("a_fork_is_made_once_and_refused_with_its_reason")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let refused = |db: &mut Connection, run: &str, into: &str, code: &str| -> Result<()> {
        let error = fork(db, run, into).err().context("not refused")?;
        assert!(format!("{error:?}").contains(code), "{error:?}");
        Ok(())
    };
    refused(&mut db, SOURCE, "branch", "fork_history_empty")?;
    let exists: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM runs WHERE run='branch')", [], |row| row.get(0))?;
    assert!(!exists, "a refused fork leaves no run");
    ask(&mut db, SOURCE, "one", "First?")?;
    answer(&mut db, SOURCE, "one", "One.")?;
    let made = fork(&mut db, SOURCE, "branch")?;
    let facts = journal(&db, "branch")?;
    assert_eq!(fork(&mut db, SOURCE, "branch")?, made, "asked again, it is the same fork");
    assert_eq!(journal(&db, "branch")?, facts);
    refused(&mut db, "branch", SOURCE, "identity_conflict")?;
    refused(&mut db, "absent", "other", "unknown_run")
}

fn project_command(db: &mut Connection, run: &str, command: Value) -> Result<Value> {
    apply(db, serde_json::from_value(json!({"version":2,"run":run,"command":command}))?)
}

fn upload(db: &mut Connection, run: &str, snapshot: &Value) -> Result<Value> {
    use sha2::{Digest, Sha256};

    let data = serde_json::to_string(snapshot)?;
    let mut pages = Vec::new();
    for bytes in data.as_bytes().chunks(4096) {
        let page = project_command(db, run, json!({"op":"put_input_blob","text":std::str::from_utf8(bytes)?}))?;
        pages.push(page["sha256"].clone());
    }
    Ok(json!({"op":"project_continue","pages":pages,"sha256":format!("{:x}",Sha256::digest(data.as_bytes()))}))
}

#[test]
fn moving_is_an_atomic_copy_of_only_settled_dialogue() -> Result<()> {
    use crate::profiles::{WorkspacePermissions, load_active};
    use crate::turn_marks::{self, Mark};

    if in_child("moving_is_an_atomic_copy_of_only_settled_dialogue")? {
        return Ok(());
    }
    let mut db = fixture()?;
    let export = json!({"op":"project_history"});
    assert!(project_command(&mut db, SOURCE, export.clone()).is_err());
    let goal = "Recheck the confirmation sample";
    let tx = db.transaction()?;
    crate::agent_tools::plan::set_goal(&tx, SOURCE, goal, 0)?;
    tx.commit()?;
    ask(&mut db, SOURCE, "trial", "What did we observe?")?;
    assert!(project_command(&mut db, SOURCE, export.clone()).is_err());
    let answer_text = format!("{}end-of-receipt", "paired ".repeat(1800));
    answer(&mut db, SOURCE, "trial", &answer_text)?;
    fork(&mut db, SOURCE, "local-branch")?;
    assert_eq!(crate::agent_tools::plan::pinned_goal(&db, "local-branch")?.as_deref(), Some(goal));
    let mut source = project_command(&mut db, "local-branch", export.clone())?;
    assert_eq!(source["lines"][1]["text"], answer_text);
    assert_eq!(source["goal"], goal);
    source["workspace"] = json!("/old-project");
    source["projects"] = json!(["/reading-room"]);
    source["label"] = json!("private");
    let mut destination = fixture()?;
    let into = "code-new";
    send(&mut destination, into, json!({"op":"start"}))?;
    let request = upload(&mut destination, into, &source)?;
    assert!(request["pages"].as_array().context("pages")?.len() > 1);
    let mut broken = request.clone();
    broken["pages"].as_array_mut().context("pages")?.pop();
    assert!(project_command(&mut destination, into, broken).is_err());
    let mut corrupt = source.clone();
    corrupt["lines"][1]["speaker"] = json!("owner");
    let invalid = upload(&mut destination, into, &corrupt)?;
    assert!(project_command(&mut destination, into, invalid.clone()).is_err());
    corrupt["lines"][1]["speaker"] = json!("core");
    corrupt["goal"] = json!("not\none line");
    let late_failure = upload(&mut destination, into, &corrupt)?;
    assert!(project_command(&mut destination, into, late_failure).is_err());
    let rows = |db: &Connection| db.query_row("SELECT COUNT(*) FROM events WHERE run=?", [into], |r| r.get::<_,usize>(0));
    assert_eq!(rows(&destination)?, 1, "a failed import wrote partial rows");
    assert!(project_command(&mut destination, SOURCE, request.clone()).is_err());
    let other = project_command(&mut destination, into, json!({"op":"put_input_blob","text":"another upload"}))?;
    let receipt = project_command(&mut destination, into, request.clone())?;
    assert_eq!(receipt["exchanges"], 1);
    assert_eq!(receipt["transfer"]["sha256"], request["sha256"]);
    let n = rows(&destination)?;
    assert_eq!(project_command(&mut destination, into, request.clone())?, receipt);
    assert_eq!(rows(&destination)?, n);
    assert!(project_command(&mut destination, into, invalid).is_err());
    let profile = load_active(&destination, into)?.1;
    assert_eq!(profile.permissions, Some(WorkspacePermissions::Manual));
    assert!(profile.agents.is_none() && profile.machines.is_none() && profile.plugins.is_none());
    assert_eq!(profile.wake, "manual");
    assert_eq!(turn_marks::of(&destination, into)?, [Mark::Private, Mark::Untrusted].into_iter().collect());
    let read = project_command(&mut destination, into, export)?;
    assert_eq!(read["projects"], json!(["/old-project","/reading-room"]));
    assert_eq!(read["goal"], goal);
    assert_eq!(read["lines"], source["lines"]);
    assert_eq!(read["label"], "private");
    let moved = |db: &Connection, run: &str| db.query_row(
        "SELECT json_extract(payload, '$.moved') FROM events WHERE run=? AND seq=2",
        [run], |r| r.get::<_, Option<bool>>(0),
    );
    assert_eq!(moved(&destination, into)?, Some(true));
    fork(&mut destination, into, "local-again")?;
    assert_eq!(moved(&destination, "local-again")?, None);
    let staged = |page: &str| destination.query_row(
        "SELECT COUNT(*) FROM input_blob_uploads WHERE run=? AND sha256=?",
        (into, page), |r| r.get::<_, usize>(0),
    );
    assert_eq!(staged(other["sha256"].as_str().context("unrelated page")?)?, 1);
    for page in request["pages"].as_array().context("pages")? {
        assert_eq!(staged(page.as_str().context("transfer page")?)?, 0);
    }
    let context = ask(&mut destination, into, "next", "Continue in the new project")?;
    assert!(context.contains("What did we observe?") && context.contains("paired"));
    Ok(())
}
