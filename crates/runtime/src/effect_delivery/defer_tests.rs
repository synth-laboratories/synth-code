use anyhow::{Context, Result};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

use crate::{
    effect_delivery::{ProposalOrigin, propose},
    fault::{Refusal, RefusalCode},
    files::Action,
    journal::ProposalInput,
};
use crate::domain_refusal::DomainRefusalCode;

const RUN: &str = "defer-run";
const FILE: &str = "defer-other.txt";

fn directory(label: &str) -> Result<PathBuf> {
    let directory = std::env::temp_dir().canonicalize()?.join(format!("effect-defer-{label}-{}", std::process::id()));
    std::fs::create_dir_all(&directory)?;
    Ok(directory)
}

fn journal(directory: &Path) -> Result<Connection> {
    let mut db = crate::journal::open(directory)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.commit()?;
    Ok(db)
}

fn apply(db: &mut Connection, command: Value) -> Result<Value> {
    crate::journal::apply(db, serde_json::from_value(json!({"version": 1, "run": RUN, "command": command}))?)
}

/// The digest of the open card `effect`.
fn offer(db: &mut Connection, effect: &str, action: Action, name: &str) -> Result<String> {
    let tx = db.transaction()?;
    let receipt = propose(&tx, RUN, ProposalInput {
        cause: 1,
        origin: ProposalOrigin::Turn { id: "turn-1", actor: "core" },
        action,
        before: None,
        effect: effect.to_owned(),
        name: name.to_owned(),
        content: r#"{"pack":"econ","verb":"enable"}"#.to_owned(),
    })?;
    tx.commit()?;
    Ok(receipt.digest)
}

fn phase(db: &Connection, effect: &str) -> Result<String> {
    Ok(db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", [RUN, effect], |row| row.get(0))?)
}

fn count(db: &Connection, kind: &str) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind=?2", [RUN, kind], |row| row.get(0))?)
}

fn code(result: Result<Value>) -> Result<DomainRefusalCode> {
    let error = result.err().context("the command was accepted")?;
    match error.downcast_ref::<Refusal>().map(|refusal| refusal.code) {
        Some(RefusalCode::Domain(code)) => Ok(code),
        _ => Err(error),
    }
}

#[test]
fn later_closes_an_offer_once_without_denying_or_enabling_and_survives_a_reopen() -> Result<()> {
    let directory = directory("offer")?;
    let checked = (|| -> Result<()> {
        let mut db = journal(&directory)?;
        let digest = offer(&mut db, "offer", Action::EnablePack, "synth-plugin-econ.json")?;
        let later = json!({"op": "defer", "effect": "offer", "digest": digest});
        let stale = json!({"op": "defer", "effect": "offer", "digest": "0".repeat(64)});
        assert!(code(apply(&mut db, stale))? == DomainRefusalCode::ApprovalDigestConflict);
        assert_eq!(phase(&db, "offer")?, "proposed");

        let first = apply(&mut db, later.clone())?;
        assert_eq!(first["outcome"], "deferred");
        assert_eq!(apply(&mut db, later)?, first, "a repeat wrote a second answer");
        drop(db);
        let mut db = crate::journal::open(&directory)?;
        assert_eq!(phase(&db, "offer")?, "deferred");
        assert_eq!((count(&db, "effect.deferred")?, count(&db, "effect.denied")?, count(&db, "effect.approved")?), (1, 0, 0));
        let fact: String = db.query_row("SELECT payload FROM events WHERE run=?1 AND kind='effect.deferred'", [RUN], |row| row.get(0))?;
        let fact: Value = serde_json::from_str(&fact)?;
        assert_eq!((&fact["actor"], &fact["change"]), (&json!("local_owner"), &json!("defer")));

        let listed = apply(&mut db, json!({"op": "approvals.list", "limit": 10}))?;
        assert_eq!(listed["pending"], json!([]));
        assert_eq!(listed["decisions"][0]["decision"], "deferred");
        for op in ["approve", "deny"] {
            let answer = json!({"op": op, "effect": "offer", "digest": digest});
            assert!(code(apply(&mut db, answer))? == DomainRefusalCode::ApprovalDeferred, "{op}");
        }
        assert!(apply(&mut db, json!({"op": "execute", "effect": "offer"})).is_err(), "a put off offer ran");
        assert_eq!(phase(&db, "offer")?, "deferred");
        Ok(())
    })();
    std::fs::remove_dir_all(&directory)?;
    checked
}

#[test]
fn only_an_open_pack_offer_can_be_put_off() -> Result<()> {
    let directory = directory("refused")?;
    let checked = (|| -> Result<()> {
        let mut db = journal(&directory)?;
        let file = offer(&mut db, "file", Action::Create, FILE)?;
        let refused = code(apply(&mut db, json!({"op": "defer", "effect": "file", "digest": file})))?;
        assert!(refused == DomainRefusalCode::DeferNotOffered);
        assert_eq!(phase(&db, "file")?, "proposed");
        for (effect, pack, op) in [("no", "econ", "deny"), ("yes", "harbor", "approve")] {
            let digest = offer(&mut db, effect, Action::EnablePack, &format!("synth-plugin-{pack}.json"))?;
            apply(&mut db, json!({"op": op, "effect": effect, "digest": digest}))?;
            let refused = code(apply(&mut db, json!({"op": "defer", "effect": effect, "digest": digest})))?;
            assert!(refused == DomainRefusalCode::ApprovalAlreadyAnswered, "{op}");
        }
        assert_eq!((phase(&db, "no")?, phase(&db, "yes")?), ("denied".to_owned(), "approved".to_owned()));
        assert_eq!(count(&db, "effect.deferred")?, 0);
        Ok(())
    })();
    std::fs::remove_dir_all(&directory)?;
    checked
}
