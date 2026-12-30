//! Who may ask for an install, what the person alone answers, and that a refused check leaves no card. What the
//! check says about a package is tested where it is worked out: `tests/test_package_install.py`.
use super::*;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use serde_json::json;

const RUN: &str = "install-run";
const TURN: &str = "turn-1";
const ALONE: &str = "turn-2";

struct Scratch {
    dir: PathBuf,
    db: Connection,
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn scratch(label: &str) -> Result<Scratch> {
    let dir = std::env::temp_dir().join(format!("install-{label}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let tx = db.transaction()?;
    let started = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    // The person asked for TURN. Nobody asked for ALONE.
    let said = crate::journal::append_explicit(
        &tx, RUN, "input.received", started, json!({"id": "said", "target": "core", "parts": [{"type": "text", "text": "Install it."}]}),
        FactMetadata { actor: ActorRef::Owner, cause: CauseRef::System("fixture"), subject: SubjectId::Input("said"), turn: None, kind_version: 1 },
    )?;
    for (turn, cause) in [(TURN, said), (ALONE, started)] {
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, turn, cause])?;
    }
    tx.commit()?;
    Ok(Scratch { dir, db })
}

fn waiting_for(dir: &std::path::Path, call: &str) -> Waiting {
    let request = Request {
        workspace: dir.to_path_buf(), cwd: ".".into(), manager: Manager::Npm, packages: vec!["left".into()], scripts: false, timeout_seconds: 60,
    };
    Waiting { call: call.into(), actor: "core".into(), request, cause: 1 }
}

fn checked(asks: serde_json::Value) -> Result<Reply, Unanswered> {
    Ok(Reply::Card {
        argv: vec!["npm".into(), "install".into()],
        writes: vec!["node_modules".into()],
        install: json!({"manager": "npm", "asks": asks, "packages": []}),
    })
}

/// SUB-1545: a new name, a version of today and an install script stay the person's under every mode.
#[test]
fn only_the_person_answers_what_the_check_asks() -> Result<()> {
    let mut scratch = scratch("person")?;
    let dir = scratch.dir.clone();
    let tx = scratch.db.transaction()?;
    let key = StepKey { run: RUN, turn: TURN, step: 0 };
    for (call, asks, persons) in [("c1", json!(["new"]), true), ("c2", json!(["scripts"]), true), ("c3", json!([]), false), ("c4", json!(null), true)] {
        let ToolDispatch::AwaitingApproval { effect_id, .. } = answered(&tx, &key, &waiting_for(&dir, call), checked(asks))? else {
            anyhow::bail!("no card for {call}");
        };
        #[cfg(not(feature = "public-edition"))]
        assert_eq!(!crate::effect_delivery::approve_yolo(&tx, RUN, &effect_id)?, persons, "{call}");
        let body: String = tx.query_row("SELECT body FROM effects WHERE id=?", [&effect_id], |row| row.get(0))?;
        assert!(!crate::command_run::is_read_only(&body)?);
        assert_eq!(asks_person(crate::command_run::StoredCard::read(&body)?.install.as_ref()), persons);
    }
    // The same install in a turn that the person did not start waits for them, although the check has nothing to ask.
    #[cfg(not(feature = "public-edition"))]
    {
        let alone = StepKey { run: RUN, turn: ALONE, step: 0 };
        let ToolDispatch::AwaitingApproval { effect_id, .. } = answered(&tx, &alone, &waiting_for(&dir, "c6"), checked(json!([])))? else {
            anyhow::bail!("no card for c6");
        };
        assert!(!crate::effect_delivery::approve_yolo(&tx, RUN, &effect_id)?);
    }
    let refused = Reply::Refused { code: "install_package_missing".into(), stage: "package_install".into(), cause: "npm has no package".into() };
    let before: i64 = tx.query_row("SELECT count(*) FROM effects", [], |row| row.get(0))?;
    for reply in [Ok(refused), Err(Unanswered { cause: "reply_too_late_or_too_long".into() })] {
        assert!(matches!(answered(&tx, &key, &waiting_for(&dir, "c5"), reply)?, ToolDispatch::RefusedWith { .. }));
    }
    assert_eq!(tx.query_row("SELECT count(*) FROM effects", [], |row| row.get::<_, i64>(0))?, before);
    Ok(())
}

/// A plain command that installs is sent to the checked form, or is the person's own card.
#[test]
fn a_plain_install_command_does_not_pass_for_an_ordinary_one() -> Result<()> {
    let card = |command: &str, network: &str| -> Result<CommandCard> {
        let raw = json!({"argv": null, "command": command, "cwd": ".", "timeout_seconds": 60, "writes": ["out"], "network": network});
        crate::command_run::validated(&raw.to_string(), None).map_err(|refusal| anyhow::anyhow!(refusal.cause))
    };
    let told = plain(&mut card("npm install left", "on")?).context("not seen")?;
    let ToolDispatch::RefusedWith { refusal, .. } = told else { anyhow::bail!("no refusal") };
    assert_eq!(refusal.code, "install_use_checked_form");
    assert!(refusal.cause.contains(r#""manager":"npm""#) && !refusal.cause.ends_with('…'), "{}", refusal.cause);
    let mut unchecked = card("npx cowsay", "listed")?;
    assert!(plain(&mut unchecked).is_none());
    assert_eq!(unchecked.unchecked_install.as_deref(), Some("npx"));
    for (command, network) in [("npm install left", "off"), ("make", "on")] {
        let mut usual = card(command, network)?;
        assert!(plain(&mut usual).is_none() && usual.unchecked_install.is_none(), "{command}");
    }
    Ok(())
}
