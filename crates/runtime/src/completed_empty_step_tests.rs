use super::*;
use crate::fault::{EngineFault, FaultCode};
use crate::step_receipt::{
    StepDisposition, admit_step,
    tests::{expect, wire},
};
use anyhow::ensure;
use serde_json::json;

const EXHAUSTED_ID: &str = "resp_2";
const READ_PATH: &str = "notes/read-source.txt";

fn bind_read_workspace(journal: &Journal) -> Result<Workspace> {
    let workspace = bind_workspace(journal)?;
    std::fs::write(READ_PATH, "A settled read supplies progress for the next step.\n")?;
    Ok(workspace)
}

struct CompletedEmptyAdapter {
    script: Vec<Reply>,
    requests: Vec<(u32, String, String)>,
}

#[derive(Clone, Copy)]
enum Reply {
    Empty,
    /// The output limit ended the step inside its reasoning or a tool call.
    Cut,
    Tool(&'static str),
    Read,
    Text,
}

impl StepTransport for CompletedEmptyAdapter {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        #[derive(serde::Deserialize)]
        struct Requested {
            step: u32,
        }
        let requested: Requested = serde_json::from_str(request.get())?;
        let response = self
            .script
            .get(usize::try_from(requested.step)?)
            .ok_or_else(|| anyhow::anyhow!("unexpected_step_sent"))?;
        self.requests.push((
            requested.step,
            idempotency_key.to_owned(),
            request.get().to_owned(),
        ));
        let mut receipt: StepReceipt = match response {
            Reply::Empty | Reply::Cut => serde_json::from_str(&wire(requested.step, "", ""))?,
            Reply::Tool(call) => serde_json::from_str(&wire(requested.step, call, ""))?,
            Reply::Read => {
                let call = json!({
                    "call_id": format!("read-{}", requested.step), "name": "read_file",
                    "arguments": json!({"path": READ_PATH}).to_string(),
                });
                serde_json::from_str(&wire(requested.step, &call.to_string(), ""))?
            }
            Reply::Text => serde_json::from_str(&wire(requested.step, "", "done"))?,
        };
        if matches!(response, Reply::Empty) {
            receipt.disposition = Some(StepDisposition::CompletedEmpty);
            receipt.usage = Some(serde_json::from_value(json!({
                "input_tokens": 20, "output_tokens": 1, "total_tokens": 21,
                "output_tokens_details": {"reasoning_tokens": 1}
            }))?);
            receipt.pricing = Some(serde_json::from_value(
                json!({"charge": "0.25", "currency": "USD"}),
            )?);
        }
        if matches!(response, Reply::Cut) {
            receipt.disposition = Some(StepDisposition::OutputLimit);
            receipt.usage = Some(serde_json::from_value(json!({
                "input_tokens": 20, "output_tokens": 32_768, "total_tokens": 32_788,
                "output_tokens_details": {"reasoning_tokens": 12_000}
            }))?);
            receipt.pricing = Some(serde_json::from_value(
                json!({"charge": "0.25", "currency": "USD"}),
            )?);
        }
        receipt.request_idempotency_key = idempotency_key.to_owned();
        Ok(receipt)
    }
}

fn register_core(journal: &Journal) -> Result<()> {
    locked(&journal.db, |db| {
        db.execute(
            "INSERT INTO turns(run,id,role,cause,result) VALUES(?1,?2,'core',?3,NULL)",
            rusqlite::params![RUN, TURN, journal.cause],
        )?;
        Ok(())
    })
}

fn facts(journal: &Journal, name: &str) -> Result<u32> {
    locked(&journal.db, |db| {
        Ok(db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
            [RUN, name],
            |row| row.get(0),
        )?)
    })
}

#[tokio::test]
async fn completed_empty_recovers_with_a_fresh_tool_step_after_restart() -> Result<()> {
    let journal = journal("completed-empty-resume")?;
    let _workspace = bind_read_workspace(&journal)?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let script = vec![
        Reply::Tool(CREATE),
        Reply::Empty,
        Reply::Read,
        Reply::Text,
    ];
    let mut initial = CompletedEmptyAdapter {
        script: script.clone(),
        requests: Vec::new(),
    };
    let effects = parked(drive(&journal.db, &registry, &spec, &mut initial).await?)?;
    ensure!(effects.len() == 1);
    locked(&journal.db, |db| {
        let delivery = DeliveryReceipt::Complete {
            seq: 2,
            output: None,
        };
        settle_decision(
            db,
            RUN,
            TURN,
            &effects[0],
            StepVerdict::Delivered(&delivery),
        )
    })?;

    // End the driver immediately after the empty response commits. The resumed driver
    // has no in-memory recovery state, so it must use the journal and a fresh step ID.
    let phase = Phase {
        turn: std::sync::Arc::new(OwnedStepTurn::new(&spec)),
        registry: registry.clone(),
    };
    run_step(&journal.db, &phase, 1, &mut initial).await?;
    ensure!(facts(&journal, "step.completed_empty")? == 1);
    let mut resumed = CompletedEmptyAdapter {
        script,
        requests: Vec::new(),
    };
    let StepLoopOutcome::Finished(receipt) =
        drive(&journal.db, &registry, &spec, &mut resumed).await?
    else {
        anyhow::bail!("expected_final_answer");
    };
    ensure!(receipt.steps.len() == 4);
    ensure!(receipt.steps[1].disposition == Some(StepDisposition::CompletedEmpty));
    ensure!(receipt.steps[1].shoal_receipt_id.as_deref() == Some("rcpt_1"));
    ensure!(receipt.messages.len() == 1 && receipt.messages[0].text == "done");
    ensure!(resumed.requests.iter().map(|request| request.0).eq([2, 3]));
    let (_, continuation_key, continuation) = &resumed.requests[0];
    ensure!(continuation_key != &initial.requests[1].1);
    ensure!(continuation.contains(crate::completed_empty_step::CONTINUATION_INSTRUCTION));
    ensure!(continuation.contains(r#""type":"function_call_output","call_id":"c1""#));
    ensure!(continuation.contains(r#""tool_choice":"auto""#));
    ensure!(
        resumed.requests[1]
            .2
            .contains(r#""type":"function_call_output","call_id":"read-2""#)
    );
    ensure!(
        !resumed.requests[1]
            .2
            .contains(crate::completed_empty_step::CONTINUATION_INSTRUCTION)
    );
    ensure!(facts(&journal, "effect.proposed")? == 1);
    ensure!(facts(&journal, "step.completed_empty")? == 1);
    Ok(())
}

#[tokio::test]
async fn completed_empty_staging_sequence_resumes_after_steps_30_and_32() -> Result<()> {
    let journal = journal("completed-empty-staging-5b")?;
    let _workspace = bind_read_workspace(&journal)?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let phase = Phase {
        turn: std::sync::Arc::new(OwnedStepTurn::new(&spec)),
        registry: registry.clone(),
    };
    let mut script = vec![Reply::Tool(CREATE)];
    script.extend([Reply::Read; 29]);
    script.extend([Reply::Empty, Reply::Read, Reply::Empty, Reply::Text]);
    let mut adapter = CompletedEmptyAdapter {
        script,
        requests: Vec::new(),
    };
    let effects = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    ensure!(effects.len() == 1);
    locked(&journal.db, |db| {
        let delivery = DeliveryReceipt::Complete {
            seq: 2,
            output: None,
        };
        settle_decision(
            db,
            RUN,
            TURN,
            &effects[0],
            StepVerdict::Delivered(&delivery),
        )
    })?;
    for step in 1..=32 {
        run_step(&journal.db, &phase, step, &mut adapter).await?;
        locked(&journal.db, |db| {
            let tx = db.transaction()?;
            let action = next_action(&tx, RUN, TURN)?;
            tx.commit()?;
            match action {
                NextAction::DispatchCalls { step, cause, calls } => {
                    dispatch_calls(db, &registry, &spec, step, cause, &calls)
                }
                NextAction::BuildNextStep { step: next } if next == step + 1 => Ok(()),
                _ => anyhow::bail!("unexpected staging replay action at step {step}: {action:?}"),
            }
        })?;
    }
    ensure!(
        adapter.requests[31]
            .2
            .contains(crate::completed_empty_step::CONTINUATION_INSTRUCTION)
    );
    let history = std::sync::Mutex::new(crate::journal::open(&journal.dir)?);
    let mut resumed = CompletedEmptyAdapter {
        script: adapter.script,
        requests: Vec::new(),
    };
    let StepLoopOutcome::Finished(receipt) =
        drive(&history, &registry, &spec, &mut resumed).await?
    else {
        anyhow::bail!("expected the restarted turn to finish");
    };
    ensure!(resumed.requests.len() == 1);
    ensure!(resumed.requests[0].0 == 33 && resumed.requests[0].1 != adapter.requests[32].1);
    ensure!(
        resumed.requests[0]
            .2
            .contains(crate::completed_empty_step::CONTINUATION_INSTRUCTION)
    );
    ensure!(
        resumed.requests[0]
            .2
            .contains(r#""type":"function_call_output","call_id":"read-31""#)
    );
    ensure!(receipt.steps.len() == 34 && receipt.messages[0].text == "done");
    for step in [30, 32] {
        let step = &receipt.steps[step];
        ensure!(step.confirmed_unanswered());
        ensure!(serde_json::to_value(&step.pricing)?["charge"] == "0.25");
    }
    ensure!(facts(&journal, "effect.proposed")? == 1);
    ensure!(facts(&journal, "tool.settled")? == 31);
    ensure!(facts(&journal, "step.completed_empty")? == 2);
    Ok(())
}

#[tokio::test]
async fn completed_empty_exhaustion_after_intervening_refusal_keeps_receipts_without_resend()
-> Result<()> {
    let journal = journal("completed-empty-exhaustion")?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let call = r#"{"call_id":"c1","name":"unknown_tool","arguments":"{}"}"#;
    let mut adapter = CompletedEmptyAdapter {
        script: vec![Reply::Empty, Reply::Tool(call), Reply::Empty],
        requests: Vec::new(),
    };
    let spec = turn(&journal, &user);
    for _ in 0..2 {
        let outcome = drive(&journal.db, &registry, &spec, &mut adapter).await;
        let Err(error) = outcome else {
            anyhow::bail!("expected_empty_output_exhaustion")
        };
        let fault = error.downcast::<EngineFault>()?;
        ensure!(fault.detail.code == FaultCode::EmptyStepOutputRecoveryExhausted);
        ensure!(fault.detail.shoal_response_id.as_deref() == Some(EXHAUSTED_ID));
        ensure!(!fault.in_doubt && !fault.detail.retryable);
        ensure!(adapter.requests.len() == 3);
        ensure!(facts(&journal, "step.completed_empty")? == 2);
        ensure!(facts(&journal, "tool.settled")? == 1);
    }
    locked(&journal.db, |db| {
        let observed: u32 = db.query_row(
            "SELECT count(*) FROM turn_steps WHERE state=?1 AND json_extract(receipt,'$.disposition')='completed_empty'
             AND json_extract(receipt,'$.usage.total_tokens')=21 AND json_extract(receipt,'$.pricing.charge')='0.25'",
            [crate::turn_steps::StepState::Closed.as_str()],
            |row| row.get(0),
        )?;
        ensure!(observed == 2);
        Ok(())
    })
}

#[tokio::test]
async fn completed_empty_consecutive_and_turn_limit_stop_without_another_request() -> Result<()> {
    use crate::completed_empty_step::Continuation;
    let limit = usize::from(engine_core::limits::COMPLETED_EMPTY_CONTINUATIONS_MAX);
    let mut capped = Vec::with_capacity(2 * limit + 1);
    for _ in 0..limit {
        capped.extend([Reply::Empty, Reply::Read]);
    }
    capped.push(Reply::Empty);
    for (label, script, reason) in [
        (
            "completed-empty-consecutive",
            vec![Reply::Empty; 2],
            Continuation::NoSettledProgress,
        ),
        ("completed-empty-capped", capped, Continuation::LimitReached),
    ] {
        let journal = journal(label)?;
        let _workspace = bind_read_workspace(&journal)?;
        register_core(&journal)?;
        let user =
            RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
        let spec = turn(&journal, &user);
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let request_count = script.len();
        let mut adapter = CompletedEmptyAdapter {
            script,
            requests: Vec::new(),
        };
        for _ in 0..2 {
            let Err(error) = drive(&journal.db, &registry, &spec, &mut adapter).await else {
                anyhow::bail!("expected bounded recovery fault for {label}");
            };
            let fault = error.downcast::<EngineFault>()?;
            ensure!(fault.detail.code == FaultCode::EmptyStepOutputRecoveryExhausted);
            ensure!(
                fault.detail.cause == reason.cause(),
                "{label}: expected {}, observed {}",
                reason.cause(),
                fault.detail.cause
            );
            ensure!(adapter.requests.len() == request_count);
        }
    }
    Ok(())
}

#[tokio::test]
async fn completed_empty_keeps_unknown_effect_without_replaying_it() -> Result<()> {
    let journal = journal("completed-empty-unknown-effect")?;
    let _workspace = bind_read_workspace(&journal)?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = CompletedEmptyAdapter {
        script: vec![Reply::Tool(CREATE), Reply::Read, Reply::Empty],
        requests: Vec::new(),
    };
    let effects = parked(drive(&journal.db, &registry, &spec, &mut adapter).await?)?;
    ensure!(effects.len() == 1);
    locked(&journal.db, |db| {
        let delivery = DeliveryReceipt::Unknown {
            seq: 2,
            op_id: engine_core::lifecycle::OperationId("uncertain-delivery".to_owned()),
        };
        settle_decision(
            db,
            RUN,
            TURN,
            &effects[0],
            StepVerdict::Delivered(&delivery),
        )
    })?;
    for _ in 0..2 {
        let Err(error) = drive(&journal.db, &registry, &spec, &mut adapter).await else {
            anyhow::bail!("expected uncertain-history recovery fault");
        };
        let fault = error.downcast::<EngineFault>()?;
        ensure!(fault.detail.code == FaultCode::EmptyStepOutputRecoveryExhausted);
        ensure!(
            fault.detail.cause
                == crate::completed_empty_step::Continuation::UncertainHistory.cause()
        );
        ensure!(adapter.requests.len() == 3);
        ensure!(facts(&journal, "effect.proposed")? == 1);
    }
    Ok(())
}

#[test]
fn completed_empty_local_stop_is_bound_to_the_request_and_engine() -> Result<()> {
    let key = "a".repeat(64);
    let expected = ExpectedStep {
        provider: crate::roles::DispatchProvider::OnDevice,
        model: "Inkling-2-Mini-UD-Q4_K_M".to_owned(),
        request_idempotency_key: key.clone(),
        ..expect(0)
    };
    let mut fields: serde_json::Value = serde_json::from_str(&wire(0, "", ""))?;
    fields["provider"] = json!("on-device");
    fields["model"] = json!(expected.model);
    fields["request_idempotency_key"] = json!(key);
    fields["turn"] = json!(format!("on_device_{key}"));
    fields["shoal_receipt_id"] = json!(null);
    fields["accounting"] = json!({
        "usage_record": {"status":"unreported","reason":"on_device"},
        "funding_source": {"status":"reported","value":"local"}
    });
    fields["usage"] = json!({"input_tokens":24799,"output_tokens":1,"total_tokens":24800});
    let mut receipt: StepReceipt = serde_json::from_value(fields)?;
    ensure!(admit_step(receipt.clone(), &expected).is_err());
    receipt.disposition = Some(StepDisposition::CompletedEmpty);
    ensure!(admit_step(receipt.clone(), &expected).is_ok());
    for (pointer, value) in [
        ("/turn", json!(format!("on_device_{}", "b".repeat(64)))),
        ("/usage", json!(null)),
        ("/usage/total_tokens", json!(24801)),
        (
            "/usage",
            json!({"input_tokens":20,"output_tokens":2,"total_tokens":22}),
        ),
        (
            "/usage",
            json!({"input_tokens":0,"output_tokens":1,"total_tokens":1}),
        ),
        (
            "/accounting/usage_record/reason",
            json!("not_reported_by_shoal"),
        ),
        ("/accounting/funding_source/value", json!("hosted")),
        ("/shoal_receipt_id", json!("rcpt_1")),
        ("/checkpoint", json!("summary")),
        ("/fixture", json!(true)),
    ] {
        let mut wrong = serde_json::to_value(&receipt)?;
        let slot = wrong
            .pointer_mut(pointer)
            .ok_or_else(|| anyhow::anyhow!("missing {pointer}"))?;
        *slot = value;
        ensure!(
            admit_step(serde_json::from_value(wrong)?, &expected).is_err(),
            "{pointer}"
        );
    }
    let other = StepReceipt {
        model: "unknown".to_owned(),
        ..receipt.clone()
    };
    ensure!(!other.confirmed_unanswered());
    let limit = StepReceipt {
        disposition: Some(StepDisposition::OutputLimit),
        ..receipt.clone()
    };
    ensure!(!limit.confirmed_unanswered());
    let side = ExpectedStep {
        allow_completed_empty: false,
        ..expected
    };
    ensure!(admit_step(receipt, &side).is_err());
    Ok(())
}

#[test]
fn completed_empty_disposition_is_pinned_to_confirmed_inkling_core() -> Result<()> {
    let mut receipt: StepReceipt = serde_json::from_str(&wire(0, "", ""))?;
    receipt.disposition = Some(StepDisposition::CompletedEmpty);
    receipt.usage = Some(serde_json::from_value(json!({
        "input_tokens": 20, "output_tokens": 1, "total_tokens": 21,
        "output_tokens_details": {"reasoning_tokens": 1},
    }))?);
    ensure!(admit_step(receipt.clone(), &expect(0)).is_ok());
    let denied = ExpectedStep {
        allow_completed_empty: false,
        ..expect(0)
    };
    ensure!(admit_step(receipt.clone(), &denied).is_err());
    let checkpoint = ExpectedStep {
        checkpoint_request: true,
        ..expect(0)
    };
    ensure!(admit_step(receipt.clone(), &checkpoint).is_err());
    receipt.model = "ember-1.1".to_owned();
    let ember = ExpectedStep {
        model: "ember-1.1".to_owned(),
        ..expect(0)
    };
    ensure!(admit_step(receipt, &ember).is_err());
    Ok(())
}

#[tokio::test]
async fn completed_empty_restart_rejects_spoofed_model_before_dispatch() -> Result<()> {
    let journal = journal("completed-empty-restart-spoof")?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = CompletedEmptyAdapter {
        script: vec![Reply::Empty, Reply::Text],
        requests: Vec::new(),
    };
    let phase = Phase {
        turn: std::sync::Arc::new(OwnedStepTurn::new(&spec)),
        registry: registry.clone(),
    };
    run_step(&journal.db, &phase, 0, &mut adapter).await?;
    locked(&journal.db, |db| {
        db.execute(
            "UPDATE turn_steps SET receipt=json_set(receipt,'$.model','ember-1.1')",
            [],
        )?;
        Ok(())
    })?;
    let Err(error) = drive(&journal.db, &registry, &spec, &mut adapter).await else {
        anyhow::bail!("expected_completed_empty_replay_refusal");
    };
    ensure!(error.to_string() == "completed_empty_replay_receipt_invalid");
    ensure!(adapter.requests.len() == 1);
    Ok(())
}

/// Only the owner asks again: no request follows, and the cut step keeps its receipt.
#[tokio::test]
async fn an_answer_cut_at_the_output_limit_ends_the_turn_and_keeps_its_charge() -> Result<()> {
    let journal = journal("output-limit-ends")?;
    let _workspace = bind_read_workspace(&journal)?;
    register_core(&journal)?;
    let user =
        RawValue::from_string(r#"{"type":"message","role":"user","content":"hi"}"#.to_owned())?;
    let spec = turn(&journal, &user);
    let registry = ToolRegistry::new(ToolSurface::Workspace);
    let mut adapter = CompletedEmptyAdapter {
        script: vec![Reply::Read, Reply::Cut, Reply::Text],
        requests: Vec::new(),
    };
    let Err(error) = drive(&journal.db, &registry, &spec, &mut adapter).await else {
        anyhow::bail!("expected the turn to end");
    };
    let fault = error.downcast::<EngineFault>()?;
    ensure!(fault.detail.code == FaultCode::OutputLimitReached, "{fault:?}");
    ensure!(fault.label == "The answer was too long");
    ensure!(fault.detail.shoal_response_id.as_deref() == Some("resp_1"));
    ensure!(adapter.requests.len() == 2);
    ensure!(facts(&journal, "step.output_limit")? == 1);
    let charge: String = journal.db.lock().map_err(|_| anyhow::anyhow!("poisoned"))?.query_row(
        "SELECT json_extract(receipt,'$.pricing.charge') FROM turn_steps WHERE step=1", [], |row| row.get(0),
    )?;
    ensure!(charge == "0.25");
    Ok(())
}

#[test]
fn an_output_limit_receipt_has_to_prove_that_nothing_was_answered() -> Result<()> {
    let mut receipt: StepReceipt = serde_json::from_str(&wire(0, "", ""))?;
    receipt.disposition = Some(StepDisposition::OutputLimit);
    ensure!(admit_step(receipt.clone(), &expect(0)).is_ok());
    let mut unmeasured = receipt.clone();
    unmeasured.usage = None;
    ensure!(admit_step(unmeasured, &expect(0)).is_err());
    for wire in [wire(0, r#"{"call_id":"c","name":"x","arguments":"{}"}"#, ""), wire(0, "", "half")] {
        let mut answered: StepReceipt = serde_json::from_str(&wire)?;
        answered.disposition = Some(StepDisposition::OutputLimit);
        ensure!(admit_step(answered, &expect(0)).is_err());
    }
    Ok(())
}
