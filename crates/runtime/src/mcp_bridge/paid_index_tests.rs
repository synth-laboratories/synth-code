//! A paid hosted Index call waits for the person's card in beta's YOLO mode.

use super::super::paid_index::{INDEX_SERVER, may_charge};
use super::*;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// A core turn with `workspace_write`, whose host serves `tool` as a write tool of the Index server.
fn yolo_turn(tool: &str) -> Result<Fixture> {
    let mut fixture = Fixture::new(&format!("yolo-{tool}"))?;
    let host = fixture.dir.join("fake-host");
    let script = std::fs::read_to_string(&host)?;
    std::fs::write(&host, script.replace("linear", INDEX_SERVER).replace("save_issue", tool))?;
    let cause = fixture.cause;
    fixture.cause = fixture.with_db(|db| {
        let tx = db.transaction()?;
        let reserved = json!({"role": "core", "workspace_write": true});
        let metadata = FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("fixture"),
            subject: SubjectId::Turn(TURN),
            turn: Some(TURN),
            kind_version: 1,
        };
        let seq = crate::journal::append_explicit(&tx, RUN, "turn.reserved", cause, reserved, metadata)?;
        tx.commit()?;
        Ok(seq)
    })?;
    Ok(fixture)
}

#[tokio::test]
async fn a_paid_index_call_parks_a_yolo_turn_and_its_card_says_who_pays() -> Result<()> {
    let named = json!({"kind": "named", "organization": "Harbor Lights Lab", "org_id": "org_1", "person": null});
    let unknown = json!({"kind": "unknown", "cause": "service_unreachable"});
    for (tool, mode, payer) in [
        ("index_search", "ok", &named),
        ("index_read_source", "ok", &named),
        ("index_deep_start", "ok", &named),
        ("index_search", "unknown", &unknown),
    ] {
        let fixture = yolo_turn(tool)?;
        fixture.mode(mode)?;
        let call = mcp_call("c1", tool, "{}").replace("linear", INDEX_SERVER);
        let mut adapter = Adapter { script: vec![call], requests: Vec::new(), fail_at: None };
        let outcome = drive(&fixture, &fixture.registry(), &mut adapter).await?;
        assert!(matches!(outcome, StepLoopOutcome::AwaitingApproval { .. }), "{tool}");
        assert_eq!(fixture.count("effect.approved")?, 0, "{tool}");
        let body: String = fixture.with_db(|db| Ok(db.query_row("SELECT body FROM effects WHERE run=?", [RUN], |row| row.get(0))?))?;
        let body: serde_json::Value = serde_json::from_str(&body)?;
        assert_eq!(&body["summary"]["payer"], payer, "{tool} {mode}");
        assert_eq!(fixture.log(), ["catalog outside core", "check outside core"], "{tool}");
        // An approved call carries the payer of its card, so that no other organization is charged for it.
        assert!(deliver(&HostSource::Explicit(fixture.host()), RUN, &body.to_string(), None).is_ok(), "{tool} {mode}");
        let sent: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(fixture.dir.join("call.request"))?)?;
        assert_eq!(&sent["payer"], payer, "{tool} {mode}");
        // A follow-up proposes a new card. It must neither choose a new payer nor send a second call.
        let asked = serde_json::from_value(json!({
            "at": {"turn": TURN, "call": "c1"}, "tool": tool, "arguments": {"query": "different wording"},
        }))?;
        let summary = fixture.with_db(|db| {
            let tx = db.transaction()?;
            let receipt = super::super::follow::propose(&tx, RUN, asked)?;
            let encoded: String = tx.query_row(
                "SELECT body FROM effects WHERE run=?1 AND id=?2",
                [RUN, &receipt.effect],
                |row| row.get(0),
            )?;
            Ok(serde_json::from_str::<WriteBody>(&encoded)?.summary)
        })?;
        assert_eq!(&summary["payer"], payer, "{tool} {mode}");
        assert_eq!(fixture.count("effect.approved")?, 0);
    }
    Ok(())
}

/// A free read shows no card, so nobody has named a payer. The paid call that the owner asks for from its result
/// says so, and waits for the owner like any other.
#[tokio::test]
async fn a_paid_follow_up_on_a_free_read_names_no_payer_and_waits() -> Result<()> {
    let fixture = yolo_turn("index_search")?;
    let read = mcp_call("c1", "list_issues", "{}").replace("linear", INDEX_SERVER);
    let mut adapter = Adapter { script: vec![read], requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&fixture, &fixture.registry(), &mut adapter).await?, StepLoopOutcome::Finished(_)));
    assert_eq!(fixture.count("effect.proposed")?, 0, "a read needs no card");
    let asked = serde_json::from_value(json!({
        "at": {"turn": TURN, "call": "c1"}, "tool": "index_search", "arguments": {"query": "more like this"},
    }))?;
    let body = fixture.with_db(|db| {
        let tx = db.transaction()?;
        let receipt = super::super::follow::propose(&tx, RUN, asked)?;
        let body = tx.query_row(
            "SELECT body FROM effects WHERE run=?1 AND id=?2",
            [RUN, &receipt.effect],
            |row| row.get::<_, String>(0),
        )?;
        assert!(crate::effect_delivery::persons_alone(&tx, RUN, &receipt.effect)?, "no mode answers it");
        tx.commit()?;
        Ok(body)
    })?;
    let card: WriteBody = serde_json::from_str(&body)?;
    let unknown = json!({"kind": "unknown", "cause": "original_call_payer_unknown"});
    assert_eq!(card.summary["payer"], unknown);
    assert!(card.turn.is_some(), "the call stays with the account of the turn");
    assert!(may_charge(&body)?);
    assert_eq!((fixture.count("effect.proposed")?, fixture.count("effect.approved")?), (1, 0));
    Ok(())
}

/// A free check on a result is pinned by the runtime. Delivery must repeat that class at the host.
#[tokio::test]
async fn free_index_follow_up_keeps_the_read_class_through_delivery() -> Result<()> {
    let fixture = yolo_turn("index_search")?;
    let host = fixture.dir.join("fake-host");
    let script = std::fs::read_to_string(&host)?;
    std::fs::write(&host, script.replace("list_issues", "index_prices"))?;
    let read = mcp_call("c1", "index_prices", "{}").replace("linear", INDEX_SERVER);
    let mut adapter = Adapter { script: vec![read], requests: Vec::new(), fail_at: None };
    assert!(matches!(drive(&fixture, &fixture.registry(), &mut adapter).await?, StepLoopOutcome::Finished(_)));
    let asked = serde_json::from_value(json!({
        "at": {"turn": TURN, "call": "c1"}, "tool": "index_prices", "arguments": {},
    }))?;
    let body = fixture.with_db(|db| {
        let tx = db.transaction()?;
        let receipt = super::super::follow::propose(&tx, RUN, asked)?;
        let body: String = tx.query_row("SELECT body FROM effects WHERE run=?1 AND id=?2",
                                        [RUN, &receipt.effect], |row| row.get(0))?;
        tx.commit()?;
        Ok(body)
    })?;
    assert!(!may_charge(&body)?);
    let mut changed: serde_json::Value = serde_json::from_str(&body)?;
    assert_eq!(changed["pinned_class"], "read");
    assert!(changed["summary"].get("payer").is_none());
    let mut unbound = changed.clone();
    unbound["catalog_digest"] = json!(" ");
    assert!(may_charge(&unbound.to_string())?);
    let mut charged = changed.clone();
    charged["summary"]["payer"] = json!({"kind": "unknown", "cause": "offline"});
    assert!(may_charge(&charged.to_string())?);
    changed["pinned_class"] = json!("write");
    assert!(may_charge(&changed.to_string())?);
    assert!(deliver(&HostSource::Explicit(fixture.host()), RUN, &body, None).is_ok());
    let sent: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(fixture.dir.join("call.request"))?)?;
    assert_eq!(sent["class"], "read");
    assert_eq!(sent["digest"], "cat-d1");
    Ok(())
}

/// An unreadable stored follow-up remains in the journal until the owner denies it.
#[test]
fn malformed_follow_up_stays_pending_and_can_be_denied() -> Result<()> {
    let fixture = Fixture::new("malformed-follow")?;
    fixture.with_db(|db| {
        let tx = db.transaction()?;
        let receipt = effect_delivery::propose(&tx, RUN, ProposalInput {
            cause: fixture.cause,
            origin: ProposalOrigin::Follow,
            action: Action::McpCall,
            before: None,
            name: "mcp-follow-malformed.json".to_owned(),
            effect: "mcp-follow-malformed".to_owned(),
            content: "{".to_owned(),
        })?;
        let list = serde_json::to_value(crate::history_views::approvals_list(&tx, RUN, None, 10)?)?;
        let pending = &list["pending"][0];
        assert_eq!(pending["effect_id"], receipt.effect);
        assert_eq!(pending["persons_alone"], true);
        match effect_delivery::approve_yolo(&tx, RUN, &receipt.effect) {
            Ok(approved) => assert!(!approved),
            Err(error) => assert!(error.to_string().contains("mcp_write_body_invalid"), "{error}"),
        }
        let (_, wake) = effect_delivery::deny(&tx, RUN, &receipt.effect, &receipt.digest)?;
        tx.commit()?;
        drop(wake);
        let after = serde_json::to_value(crate::history_views::approvals_list(db, RUN, None, 10)?)?;
        assert_eq!(after["pending"], json!([]));
        assert!(effect_delivery::execute(db, RUN, &receipt.effect, &|| {}).is_err());
        Ok(())
    })?;
    assert_eq!(fixture.count("effect.approved")?, 0);
    assert_eq!(fixture.count("effect.denied")?, 1);
    assert!(fixture.log().is_empty());
    Ok(())
}

/// The pack answers before the card. A check that itself fails shows no card and makes no call.
#[tokio::test]
async fn arguments_the_index_pack_refuses_never_reach_a_card() -> Result<()> {
    for (mode, code) in [("invalid", "mcp_arguments_invalid"), ("unchecked", "mcp_host_failed"), ("nopayer", "mcp_host_failed")] {
        let fixture = yolo_turn("index_search")?;
        fixture.mode(mode)?;
        let call = mcp_call("c1", "index_search", r#"{"query":" "}"#).replace("linear", INDEX_SERVER);
        let mut adapter = Adapter { script: vec![call], requests: Vec::new(), fail_at: None };
        assert!(matches!(drive(&fixture, &fixture.registry(), &mut adapter).await?, StepLoopOutcome::Finished(_)), "{mode}");
        assert_eq!(fixture.count("effect.proposed")?, 0, "{mode}");
        assert_eq!(fixture.log(), ["catalog outside core", "check outside core"], "{mode}");
        assert!(adapter.requests[1].contains(code), "{mode}: {}", adapter.requests[1]);
        let asked: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(fixture.dir.join("check.request"))?)?;
        let expected = json!({"server": INDEX_SERVER, "tool": "index_search", "arguments": {"query": " "}, "digest": "cat-d1"});
        assert_eq!(asked, expected, "{mode}");
    }
    Ok(())
}

#[test]
fn a_card_that_cannot_be_read_is_an_error_and_not_a_free_call() {
    assert!(may_charge("{}").is_err());
}
