//! Who may ask for a write to GitHub, who alone allows it, and which answers settle it. What is checked
//! and what is sent is tested where it happens: `tests/test_outside_write.py`.
use super::*;
use crate::effect_delivery;
use crate::security_change::tests::{RUN, TURN, begin, cards, code, message, scratch};
use serde_json::json;

const PUSH: &str = r#"{"kind":"push","repo":"synth/code","branch":"fix","base":null,"number":null,"title":null,"body":null,"reason":"x"}"#;

fn asks(tx: &Transaction<'_>, turn: &str, call: &str, cause: i64, commit: &str) -> Result<ToolDispatch> {
    let write = Write {
        kind: Kind::Push, repo: "synth/code".into(), branch: Some("fix".into()), base: None, number: None, title: None, body: None,
    };
    let reply = Reply::Card { exact: json!({"commit": commit}), title: "Push 1 commit?".into(), text: "Where".into() };
    let request = Request { workspace: "/work".into(), write, reason: "you asked".into() };
    answered(tx, &StepKey { run: RUN, turn, step: 0 }, call, cause, request, Ok(reply))
}

fn phase(tx: &Transaction<'_>, id: &str) -> Result<String> {
    Ok(tx.query_row("SELECT phase FROM effects WHERE id=?", [id], |row| row.get(0))?)
}

/// SUB-1527, the attack: no mode and no other digest lets a write go, and a no holds until the person writes.
#[test]
fn only_the_persons_yes_to_this_very_write_allows_it() -> Result<()> {
    let mut scratch = scratch("outside")?;
    let tx = scratch.db.transaction()?;
    let reserved = begin(&tx, TURN, message(&tx, "m-1", None)?)?;
    let ToolDispatch::AwaitingApproval { effect_id, digest } = asks(&tx, TURN, "c1", reserved, "aaaa")? else {
        anyhow::bail!("no card");
    };
    let ToolDispatch::AwaitingApproval { digest: other, .. } = asks(&tx, TURN, "c2", reserved, "bbbb")? else {
        anyhow::bail!("no second card");
    };
    assert_ne!(digest, other, "another commit is another request");
    #[cfg(not(feature = "public-edition"))]
    assert!(!effect_delivery::approve_yolo(&tx, RUN, &effect_id)?);
    assert!(effect_delivery::deny(&tx, RUN, &effect_id, &other).is_err());
    assert_eq!(phase(&tx, &effect_id)?, "proposed");

    effect_delivery::deny(&tx, RUN, &effect_id, &digest)?;
    message(&tx, "m-outside", Some("outside_agent"))?;
    assert_eq!(code(asks(&tx, TURN, "c3", reserved, "cccc")?), "outside_write_declined");
    let reserved = begin(&tx, "turn-2", message(&tx, "m-2", None)?)?;
    assert!(matches!(asks(&tx, "turn-2", "c1", reserved, "cccc")?, ToolDispatch::AwaitingApproval { .. }));
    Ok(())
}

#[test]
fn no_other_agent_reaches_the_tool() -> Result<()> {
    let mut scratch = scratch("outside-others")?;
    let tx = scratch.db.transaction()?;
    let call = ToolCall { call_id: "c1", name: TOOL, arguments: PUSH };
    for actor in ["manager", "advisor", "side", "worker"] {
        let step = StepContext { run: RUN, identity: "j/r/t", step: 0, turn: TURN, actor, cause: 0 };
        let registry = crate::tool_registry::ToolRegistry::for_edition();
        assert_eq!(registry.dispatch(&tx, &step, &call)?, refused(ToolRefusalCode::UnknownTool), "{actor}");
    }
    assert!(crate::wakes::core_manager::out_of_reach(TOOL, PUSH).is_some());
    assert_eq!(cards(&tx)?, 0);
    Ok(())
}

/// Only a clear answer ends a write. Without one it stays in doubt, so it is looked for and not sent again.
#[test]
fn a_write_without_a_clear_answer_stays_in_doubt() -> Result<()> {
    let reply = |raw: serde_json::Value| -> Result<Reply> { Ok(serde_json::from_value(raw)?) };
    assert!(settled(Ok(reply(json!({"result": "applied", "text": "Pushed"}))?)).is_ok());
    let refused = settled(Ok(reply(json!({"result": "refused", "code": "outside_write_changed", "cause": "x"}))?));
    assert!(matches!(refused, Err(ApplyFailure::Refused(_))));
    for open in [
        Ok(reply(json!({"result": "unknown", "cause": "cut off"}))?),
        Ok(reply(json!({"result": "card", "exact": {}, "title": "t", "text": "t"}))?),
        Err(Unanswered { cause: "reply_too_late_or_too_long".into() }),
    ] {
        assert!(matches!(settled(open), Err(ApplyFailure::InDoubt(_))));
    }
    Ok(())
}
