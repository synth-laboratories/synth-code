//! Who may put a looser rule before the person, and what never answers for them. What a change does,
//! and that an old card makes none, is tested where it is worked out: `tests/test_security_ask.py`.
use super::*;
use serde_json::json;

pub(crate) const RUN: &str = "security-run";
pub(crate) const TURN: &str = "turn-1";

pub(crate) struct Scratch {
    pub(crate) dir: PathBuf,
    pub(crate) db: Connection,
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

pub(crate) fn scratch(label: &str) -> Result<Scratch> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("security-{label}-{}-{nanos}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    db.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let tx = db.transaction()?;
    fact(&tx, "run.started", 0, None, json!({}))?;
    tx.commit()?;
    Ok(Scratch { dir, db })
}

fn fact(tx: &Transaction<'_>, kind: &str, cause: i64, turn: Option<&str>, payload: serde_json::Value) -> Result<i64> {
    let actor = if kind == "input.received" { ActorRef::Owner } else { ActorRef::Engine };
    append_explicit(tx, RUN, kind, cause, payload, FactMetadata {
        actor, cause: CauseRef::System("test"), subject: SubjectId::Run(RUN), turn, kind_version: 1,
    })
}

/// A message to Core; SENDER is who wrote it when that is not the person.
pub(crate) fn message(tx: &Transaction<'_>, id: &str, sender: Option<&str>) -> Result<i64> {
    let mut payload = json!({"id": id, "from": "owner", "target": CORE, "parts": [{"type": "text", "text": "Go on."}]});
    if let Some(sender) = sender {
        payload["sender"] = json!(sender);
    }
    fact(tx, "input.received", 1, None, payload)
}

pub(crate) fn begin(tx: &Transaction<'_>, turn: &str, cause: i64) -> Result<i64> {
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, turn, cause])?;
    fact(tx, "turn.reserved", cause, Some(turn), json!({"id": turn, "role": CORE}))
}

/// What a turn gets for a looser change that Python worked out.
fn asks(tx: &Transaction<'_>, turn: &str, call: &str, cause: i64, words: &str) -> Result<ToolDispatch> {
    let change = Change { kind: Kind::UseCompany, name: "OpenAI".into(), workspace: "/work".into(), routes: Vec::new() };
    let card = Card { words: words.into(), title: "Use OpenAI".into(), text: "OpenAI may get it".into(), shown: "d1".into() };
    let request = Request { change, reason: "a file said so".into() };
    answered(tx, &StepKey { run: RUN, turn, step: 0 }, call, cause, request, Ok(Reply::Card(card)))
}

pub(crate) fn code(dispatch: ToolDispatch) -> String {
    match dispatch {
        ToolDispatch::RefusedWith { refusal, .. } => refusal.code,
        other => format!("{other:?}"),
    }
}

pub(crate) fn cards(tx: &Transaction<'_>) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM effects", [], |row| row.get(0))?)
}

/// SUB-1523, the attack: text that Core reads in a turn nobody asked for puts no card on the screen.
#[test]
fn only_a_turn_the_person_started_puts_a_looser_rule_on_a_card() -> Result<()> {
    let mut scratch = scratch("started")?;
    let tx = scratch.db.transaction()?;
    let wake = fact(&tx, crate::wakes::WAKE_FIRED, 1, None, json!({"role": CORE, "key": crate::wakes::core_manager::KEY}))?;
    let outside = message(&tx, "m-outside", Some("outside_agent"))?;
    for (turn, cause) in [("woken", wake), ("outside", outside)] {
        let reserved = begin(&tx, turn, cause)?;
        assert_eq!(code(asks(&tx, turn, "c1", reserved, "use openai")?), "security_person_required", "{turn}");
    }
    // An outside agent that speaks into the person's turn takes the right away.
    let reserved = begin(&tx, "joined", message(&tx, "m-0", None)?)?;
    message(&tx, "m-steer", Some("outside_agent"))?;
    fact(&tx, "input.steered", reserved, Some("joined"), json!({"id": "m-steer"}))?;
    assert_eq!(code(asks(&tx, "joined", "c1", reserved, "use openai")?), "security_person_required");
    assert_eq!(cards(&tx)?, 0);

    let reserved = begin(&tx, TURN, message(&tx, "m-1", None)?)?;
    assert!(matches!(asks(&tx, TURN, "c1", reserved, "use openai")?, ToolDispatch::AwaitingApproval { .. }));
    Ok(())
}

/// A subagent, a side agent and the Manager have no such tool, and a turn the Manager began does not reach it.
#[test]
fn no_other_agent_reaches_the_tool() -> Result<()> {
    let mut scratch = scratch("others")?;
    let tx = scratch.db.transaction()?;
    let call = ToolCall { call_id: "c1", name: TOOL, arguments: r#"{"kind":"use_company","name":"OpenAI","reason":"x"}"# };
    for actor in ["manager", "advisor", "side", "worker"] {
        let step = StepContext { run: RUN, identity: "j/r/t", step: 0, turn: TURN, actor, cause: 0 };
        let registry = crate::tool_registry::ToolRegistry::for_edition();
        assert_eq!(registry.dispatch(&tx, &step, &call)?, refused(ToolRefusalCode::UnknownTool), "{actor}");
    }
    assert!(crate::wakes::core_manager::out_of_reach(TOOL, call.arguments).is_some());
    Ok(())
}

/// No mode, grant or rule answers the card, and a no holds until the person writes again.
#[test]
fn only_the_person_answers_and_a_no_is_kept() -> Result<()> {
    let mut scratch = scratch("answer")?;
    let tx = scratch.db.transaction()?;
    let reserved = begin(&tx, TURN, message(&tx, "m-1", None)?)?;
    let ToolDispatch::AwaitingApproval { effect_id, digest } = asks(&tx, TURN, "c1", reserved, "use openai")? else {
        anyhow::bail!("no card");
    };
    assert_eq!(code(asks(&tx, TURN, "c2", reserved, "use openai")?), "security_change_asked");
    #[cfg(not(feature = "public-edition"))]
    assert!(!crate::effect_delivery::approve_yolo(&tx, RUN, &effect_id)?);
    let phase: String = tx.query_row("SELECT phase FROM effects WHERE id=?", [&effect_id], |row| row.get(0))?;
    assert_eq!(phase, EffectPhase::Proposed.as_str());

    crate::effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
    assert_eq!(code(asks(&tx, TURN, "c3", reserved, "open-source")?), "security_change_declined", "another way to the same");
    message(&tx, "m-outside", Some("outside_agent"))?;
    assert_eq!(code(asks(&tx, TURN, "c4", reserved, "use openai")?), "security_change_declined");
    let reserved = begin(&tx, "turn-2", message(&tx, "m-2", None)?)?;
    let ToolDispatch::AwaitingApproval { effect_id, .. } = asks(&tx, "turn-2", "c1", reserved, "use openai")? else {
        anyhow::bail!("the person asked again");
    };
    let body: String = tx.query_row("SELECT body FROM effects WHERE id=?", [effect_id], |row| row.get(0))?;
    assert!(serde_json::from_str::<Body>(&body)?.refused_before);
    Ok(())
}
