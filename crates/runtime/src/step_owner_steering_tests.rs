//! Offline proof of exact owner operation and stepped provider receipt binding.

use super::*;
use anyhow::Context;
use crate::roles::DispatchProvider;
use crate::step_steering::{self, CAPABILITY};
use crate::turn_settlement::{self, steering};
use crate::turn_steps::{StepKey, rebuild_input, record_requested};
use serde_json::{Value, json};

const OPERATION: &str = "owner-steer";
const TEXT: &str = "Recalculate including refunds.";

fn turn_fact(tx: &rusqlite::Transaction<'_>, kind: &str, cause: i64, payload: Value) -> Result<i64> {
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
    crate::journal::append_explicit(
        tx, RUN, kind, cause, payload,
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::Turn(TURN),
            subject: SubjectId::Turn(TURN), turn: Some(TURN), kind_version: 1,
        },
    )
}

fn reserve(journal: &Journal, provider: DispatchProvider, capable: bool) -> Result<i64> {
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let reservation = turn_fact(
            &tx, "turn.reserved", journal.cause,
            json!({
                "id": TURN, "role":"core", "provider":provider.id(), "steerable":false,
                "capabilities": {"owner_steering": capable.then_some(CAPABILITY)},
            }),
        )?;
        tx.execute("INSERT OR IGNORE INTO turns VALUES(?1,?2,'core',?3,NULL)",
            params![RUN,TURN,journal.cause])?;
        tx.execute("INSERT OR REPLACE INTO jobs VALUES(?1,?2,?3,'r1',?4,?5)",
            params![RUN,TURN,reservation,provider.id(),crate::turn_actor::JobPhase::Running.as_str()])?;
        tx.commit()?;
        Ok(reservation)
    })
}

fn phase(db: &Connection) -> Result<String> {
    Ok(db.query_row(
        "SELECT phase FROM steering WHERE run=? AND id=? AND operation=?",
        params![RUN, TURN, OPERATION], |row| row.get(0),
    )?)
}

fn count(db: &Connection, kind: &str) -> Result<i64> {
    Ok(db.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?",
        params![RUN,kind], |row| row.get(0))?)
}

struct Provider<'a> {
    journal: &'a Journal,
    provider: DispatchProvider,
    model: &'a str,
    has_next: bool,
    wrong_key: bool,
    second_steer: bool,
    requests: Vec<String>,
}

impl StepTransport for Provider<'_> {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let body: Value = serde_json::from_str(request.get())?;
        let step = body["step"].as_u64().context("missing step")?;
        self.requests.push(request.get().to_owned());
        if step == 0 {
            locked(&self.journal.db, |db| {
                turn_settlement::steer(db, RUN, TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner)?;
                turn_settlement::steer(db, RUN, TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner)?;
                assert!(turn_settlement::steer(db, RUN, TURN, OPERATION, "changed", crate::turn_settlement::steering::Author::Owner).is_err());
                assert!(turn_settlement::steer(db, "other-run", TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner).is_err());
                if self.second_steer {
                    turn_settlement::steer(db, RUN, TURN, "owner-second", "Check fees too.", crate::turn_settlement::steering::Author::Owner)?;
                }
                let tx = db.transaction()?;
                assert!(steering::claim(&tx, RUN, TURN)?.is_none(), "old reader claimed it");
                Ok(())
            })?;
            assert!(!request.get().contains(TEXT));
        } else {
            locked(&self.journal.db, |db| {
                assert_eq!(phase(db)?, "step_claimed");
                assert_eq!(count(db, "input.steered")?, 0);
                let tx = db.transaction()?;
                steering::acknowledge(&tx, RUN, TURN, OPERATION, true)?;
                assert_eq!(phase(&tx)?, "step_claimed", "legacy pulse acknowledged it");
                tx.commit()?;
                Ok(())
            })?;
        }
        let calls = if step == 0 && self.has_next {
            vec![json!({"call_id":"more","name":"no_such_tool","arguments":"{}"})]
        } else {
            Vec::new()
        };
        Ok(serde_json::from_value(json!({
            "provider":self.provider.id(), "organization":null,
            "request_idempotency_key":if step > 0 && self.wrong_key {"wrong"} else {idempotency_key},
            "shoal_receipt_id":format!("rcpt_{step}"),
            "accounting":{"usage_record":{"status":"unreported","reason":"not_reported_by_shoal"},
                          "funding_source":{"status":"reported","value":"fs_1"}},
            "pricing":null, "model":self.model, "checkpoint":null,
            "turn":format!("resp_{step}"), "step":step,
            "messages":[{"message_id":format!("m{step}"),"index":0,"phase":"final",
                        "text":"answered the requested step","stream_final":true}],
            "usage":{"input_tokens":20,"output_tokens":5,"total_tokens":25},
            "fixture":false,"history_verified":false,"function_calls":calls,
        }))?)
    }
}

async fn run_case(
    journal: &Journal, provider: DispatchProvider, model: &str, has_next: bool, wrong_key: bool,
) -> Result<(Result<StepLoopOutcome>, Vec<String>, i64)> {
    let reservation = reserve(journal, provider, true)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"audit"}"#.into())?;
    let spec = StepTurn { cause: reservation, provider, model, ..turn(journal, &user) };
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut transport = Provider {
        journal, provider, model, has_next, wrong_key, second_steer: false, requests: Vec::new(),
    };
    let outcome = drive(&journal.db, &registry, &spec, &mut transport).await;
    Ok((outcome, transport.requests, reservation))
}

#[tokio::test]
async fn provider_acknowledges_the_exact_next_step_once() -> Result<()> {
    for (provider, model) in [
        (DispatchProvider::Inkling, crate::step_receipt::STEP_MODEL),
        (DispatchProvider::ChatGptSubscription, "gpt-5.4"),
    ] {
        let journal = journal(provider.id())?;
        let (outcome, requests, _) = run_case(&journal, provider, model, true, false).await?;
        assert!(matches!(outcome?, StepLoopOutcome::Finished(_)));
        assert_eq!(requests.len(), 2);
        assert_eq!(requests[1].matches(TEXT).count(), 1);
        assert!(requests[1].contains(&format!(r#""role":"user","content":"{TEXT}""#)));
        let sent: Value = serde_json::from_str(&requests[1])?;
        assert_eq!(sent["input"].as_array().and_then(|items| items.last()).map(|item| &item["content"]), Some(&json!(TEXT)),
            "what the owner added is not the newest message");
        locked(&journal.db, |db| {
            assert_eq!(phase(db)?, "delivered");
            assert_eq!(count(db, "input.received")?, 1);
            assert_eq!(count(db, "input.steer_step_included")?, 1);
            assert_eq!(count(db, "input.steered")?, 1);
            assert_eq!(serde_json::to_value(step_steering::snapshot(db, RUN)?)?, json!([{
                "turn": TURN, "operation": OPERATION, "status": "delivered",
            }]));
            let cause: String = db.query_row(
                "SELECT a.kind FROM events e JOIN events a ON a.run=e.run AND a.seq=e.cause
                 WHERE e.run=? AND e.kind='input.steered'",
                [RUN], |row| row.get(0),
            )?;
            assert_eq!(cause, "step.answered");
            Ok(())
        })?;
    }
    Ok(())
}

#[tokio::test]
async fn final_step_does_not_spawn_a_step_or_requeue_the_owner() -> Result<()> {
    let journal = journal("owner-final")?;
    let (outcome, requests, reservation) = run_case(
        &journal, DispatchProvider::Inkling, crate::step_receipt::STEP_MODEL, false, false,
    ).await?;
    assert!(matches!(outcome?, StepLoopOutcome::Finished(_)));
    assert_eq!(requests.len(), 1);
    locked(&journal.db, |db| {
        assert_eq!(phase(db)?, "step_pending");
        let tx = db.transaction()?;
        let terminal = turn_fact(
            &tx, "turn.finished", reservation,
            json!({"outcome":{"kind":"completed"},"role":"core","message_ids":[]}),
        )?;
        steering::finish(&tx, RUN, TURN, terminal, crate::input_queue::TurnEnd::Settled)?;
        assert_eq!(phase(&tx)?, "not_delivered");
        assert_eq!(count(&tx, "input.steered")?, 0);
        assert_eq!(count(&tx, "input.received")?, 1);
        tx.commit()?;
        Ok(())
    })
}

#[tokio::test]
async fn bad_provider_key_and_tampered_step_replay_never_deliver() -> Result<()> {
    let journal = journal("owner-bad-receipt")?;
    let (outcome, requests, reservation) = run_case(
        &journal, DispatchProvider::Inkling, crate::step_receipt::STEP_MODEL, true, true,
    ).await?;
    assert!(outcome.is_err());
    assert_eq!(requests.len(), 2);
    locked(&journal.db, |db| {
        assert_eq!(phase(db)?, "step_claimed");
        assert_eq!(count(db, "input.steered")?, 0);
        let key = StepKey { run: RUN, turn: TURN, step: 1 };
        let tx = db.transaction()?;
        let exact = RawValue::from_string(requests[1].clone())?;
        assert!(record_requested(&tx, &key, reservation, &exact)?.replayed);
        tx.execute("UPDATE steering SET message='tampered' WHERE run=? AND operation=?",
            params![RUN, OPERATION])?;
        let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"audit"}"#.into())?;
        let rebuilt = rebuild_input(&tx, &key, user, &crate::step_context::ContextPlan::WHOLE)?;
        let mut request: Value = serde_json::from_str(exact.get())?;
        request["input"] = serde_json::to_value(rebuilt)?;
        let tampered = RawValue::from_string(serde_json::to_string(&request)?)?;
        assert!(record_requested(&tx, &key, reservation, &tampered).is_err());
        Ok(())
    })
}

#[test]
fn reassignment_cannot_claim_the_old_operation() -> Result<()> {
    let journal = journal("owner-reassigned")?;
    let old = reserve(&journal, DispatchProvider::Inkling, true)?;
    locked(&journal.db, |db| {
        turn_settlement::steer(db, RUN, TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner)?;
        Ok(())
    })?;
    let new = reserve(&journal, DispatchProvider::ChatGptSubscription, true)?;
    assert_ne!(old, new);
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let key = StepKey { run: RUN, turn: TURN, step: 1 };
        step_steering::prepare(&tx, &key, new, "chatgpt-subscription")?;
        assert!(step_steering::journaled(&tx, &key)?.is_empty());
        assert_eq!(phase(&tx)?, "step_pending");
        assert_eq!(count(&tx, "input.steered")?, 0);
        Ok(())
    })
}

#[test]
fn pre_feature_journal_reopens_without_changing_legacy_phases_or_header() -> Result<()> {
    let journal = journal("owner-reopen")?;
    reserve(&journal, DispatchProvider::Inkling, false)?;
    locked(&journal.db, |db| {
        turn_settlement::steer(db, RUN, TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner)?;
        db.execute("DROP TABLE step_owner_steering", [])?;
        assert_eq!(phase(db)?, "pending");
        Ok(())
    })?;
    let mut reopened = crate::journal::open(&journal.dir)?;
    let version = reopened.pragma_query_value(None, "user_version", |row| row.get::<_, u64>(0))?;
    assert_eq!(version, crate::history_startup::JOURNAL_VERSION);
    let tx = reopened.transaction()?;
    assert_eq!(phase(&tx)?, "pending");
    assert!(steering::claim(&tx, RUN, TURN)?.is_some());
    Ok(())
}


#[test]
fn owner_snapshot_recovers_status_beyond_history_without_text_or_viewer_access() -> Result<()> {
    let journal = journal("owner-snapshot")?;
    reserve(&journal, DispatchProvider::Inkling, true)?;
    locked(&journal.db, |db| {
        turn_settlement::steer(db, RUN, TURN, OPERATION, TEXT, crate::turn_settlement::steering::Author::Owner)?;
        let tx = db.transaction()?;
        for _ in 0..200 {
            append_test_fact(&tx, RUN, "qualified.test_noop", journal.cause, json!({}))?;
        }
        tx.commit()?;
        let owner = crate::history::reply(db, RUN, None, None)?.into_wire()?;
        assert_eq!(owner["steering"], json!([{
            "turn": TURN, "operation": OPERATION, "status": "pending",
        }]));
        let historical = crate::history::reply(db, RUN, Some(journal.cause.try_into()?), None)?
            .into_wire()?;
        assert!(historical.get("steering").is_none());
        let viewer = crate::journal::read(db, crate::protocol::Request {
            version: 2, viewer: Some("read-grant".into()), run: RUN.into(),
            command: crate::protocol::Command::Snapshot { at: None, before: None },
        });
        assert!(viewer.is_err());
        Ok(())
    })
}


#[tokio::test]
async fn reassignment_rejects_replay_of_an_already_included_owner_steer() -> Result<()> {
    let journal = journal("owner-reassigned-inflight")?;
    let (outcome, _, old) = run_case(
        &journal, DispatchProvider::Inkling, crate::step_receipt::STEP_MODEL, true, true,
    ).await?;
    assert!(outcome.is_err());
    let new = reserve(&journal, DispatchProvider::Inkling, true)?;
    assert_ne!(old, new);
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let key = StepKey { run: RUN, turn: TURN, step: 1 };
        assert!(step_steering::prepare(&tx, &key, new, "inkling-2-mini").is_err());
        assert_eq!(count(&tx, "input.steered")?, 0);
        Ok(())
    })
}


#[tokio::test]
async fn simultaneous_controls_settle_independently_without_forcing_another_step() -> Result<()> {
    let journal = journal("owner-simultaneous")?;
    let provider = DispatchProvider::Inkling;
    let model = crate::step_receipt::STEP_MODEL;
    let reservation = reserve(&journal, provider, true)?;
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"audit"}"#.into())?;
    let spec = StepTurn { cause: reservation, provider, model, ..turn(&journal, &user) };
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut transport = Provider {
        journal: &journal, provider, model, has_next: true, wrong_key: false,
        second_steer: true, requests: Vec::new(),
    };
    assert!(matches!(
        drive(&journal.db, &registry, &spec, &mut transport).await?,
        StepLoopOutcome::Finished(_)
    ));
    assert_eq!(transport.requests.len(), 2);
    assert_eq!(transport.requests[1].matches(TEXT).count(), 1);
    assert!(!transport.requests[1].contains("Check fees too."));
    locked(&journal.db, |db| {
        let tx = db.transaction()?;
        let terminal = turn_fact(
            &tx, "turn.finished", reservation,
            json!({"outcome":{"kind":"completed"},"role":"core","message_ids":[]}),
        )?;
        steering::finish(&tx, RUN, TURN, terminal, crate::input_queue::TurnEnd::Settled)?;
        assert_eq!(phase(&tx)?, "delivered");
        assert_eq!(count(&tx, "input.steered")?, 1);
        assert_eq!(count(&tx, "input.not_delivered")?, 1);
        assert_eq!(count(&tx, "input.received")?, 2);
        assert_eq!(serde_json::to_value(step_steering::snapshot(&tx, RUN)?)?, json!([
            {"turn": TURN, "operation": "owner-second", "status": "not_delivered"},
            {"turn": TURN, "operation": OPERATION, "status": "delivered"},
        ]));
        tx.commit()?;
        Ok(())
    })
}
