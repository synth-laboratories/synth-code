use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, Transaction, params};
use serde_json::json;

use super::{AskAgain, StandingAnswer, offerable, standing_answer};
use crate::files::Action;

const RUN: &str = "pack-offer-run";

fn declined(db: &Connection, run: &str, pack: &str) -> Result<bool> {
    Ok(standing_answer(db, run, pack, None)? == Some(StandingAnswer::Declined))
}

fn journal(directory: &std::path::Path) -> Result<Connection> {
    std::fs::create_dir_all(directory)?;
    let mut db = crate::journal::open(directory)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    owner_writes(&tx, "ask")?;
    tx.commit()?;
    Ok(db)
}

fn owner_writes(tx: &Transaction<'_>, id: &str) -> Result<()> {
    let received = json!({"id": id, "from": "owner", "target": "core", "parts": [{"type": "text", "text": id}]});
    crate::journal::append_test_fact(tx, RUN, "input.received", 1, received)?;
    Ok(())
}

fn settle(db: &mut Connection, pack: &str, id: &str, action: &Action, phase: EffectPhase) -> Result<()> {
    let tx = db.transaction()?;
    let at = crate::journal::append_test_fact(&tx, RUN, "effect.settled", 1, json!({"effect": id}))?;
    let name = format!("synth-plugin-{pack}.json");
    tx.execute("INSERT INTO effects VALUES(?1,?2,?3,'{}',?2,?4,?5)", params![RUN, id, name, phase.as_str(), at])?;
    tx.execute("INSERT INTO file_actions VALUES(?1,?2,?3,NULL,NULL)", params![RUN, id, serde_json::to_string(action)?])?;
    tx.commit()?;
    Ok(())
}

#[test]
fn a_denied_offer_stands_until_the_owner_writes_and_only_for_its_pack() -> Result<()> {
    let name = format!("pack-offer-{}", std::process::id());
    let directory = std::env::temp_dir().canonicalize()?.join(name);
    let checked = (|| -> Result<()> {
        let mut db = journal(&directory)?;
        assert!(!declined(&db, RUN, "econ")?);
        settle(&mut db, "econ", "shown", &Action::EnablePack, EffectPhase::Proposed)?;
        settle(&mut db, "econ", "file", &Action::Create, EffectPhase::Denied)?;
        assert!(!declined(&db, RUN, "econ")?, "an open card and a denied file are no answer to the offer");
        settle(&mut db, "econ", "no", &Action::EnablePack, EffectPhase::Denied)?;
        assert!(declined(&db, RUN, "econ")?);
        assert!(!declined(&db, RUN, "harbor")? && !declined(&db, "another-run", "econ")?);
        let tx = db.transaction()?;
        crate::journal::append_test_fact(&tx, RUN, "clock.ticked", 1, json!({"id": "tick"}))?;
        tx.commit()?;
        assert!(declined(&db, RUN, "econ")?, "a wake is not the owner");
        let tx = db.transaction()?;
        owner_writes(&tx, "again")?;
        tx.commit()?;
        assert!(!declined(&db, RUN, "econ")?, "the owner may ask for it now");
        Ok(())
    })();
    std::fs::remove_dir_all(&directory).context("remove_journal")?;
    checked
}

#[test]
fn later_outlasts_the_next_message_and_yields_only_to_a_reason_after_it() -> Result<()> {
    let name = format!("pack-offer-later-{}", std::process::id());
    let directory = std::env::temp_dir().canonicalize()?.join(name);
    let checked = (|| -> Result<()> {
        let later = Some(StandingAnswer::Later);
        let asked = Some(AskAgain::OwnerAsked);
        let mut db = journal(&directory)?;
        settle(&mut db, "econ", "later", &Action::EnablePack, EffectPhase::Deferred)?;
        assert_eq!(standing_answer(&db, RUN, "econ", None)?, later);
        assert_eq!(standing_answer(&db, RUN, "econ", asked)?, later, "nobody wrote, so nobody asked");
        assert_eq!(standing_answer(&db, RUN, "harbor", None)?, None);
        assert_eq!(standing_answer(&db, "another-run", "econ", None)?, None, "the next session may offer it");
        let tx = db.transaction()?;
        owner_writes(&tx, "something else")?;
        tx.commit()?;
        assert_eq!(standing_answer(&db, RUN, "econ", None)?, later, "a message alone brings no second offer");
        let offered = offerable(&db, RUN)?;
        assert!(!offered.contains(&"econ") && offered.contains(&"harbor"), "core is told of no pack it may not offer");
        assert_eq!(standing_answer(&db, RUN, "econ", asked)?, None);
        assert_eq!(standing_answer(&db, RUN, "econ", Some(AskAgain::InputsChanged))?, None);
        settle(&mut db, "econ", "no", &Action::EnablePack, EffectPhase::Denied)?;
        assert_eq!(standing_answer(&db, RUN, "econ", asked)?, Some(StandingAnswer::Declined), "a denial after Later stands");
        Ok(())
    })();
    std::fs::remove_dir_all(&directory).context("remove_journal")?;
    checked
}
