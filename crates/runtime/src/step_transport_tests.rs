use super::*;
use anyhow::Context;

use std::{os::unix::fs::PermissionsExt, path::Path};

const KEY: &str = "loop-run/turn-1/step-0";

/// A temp state directory with `pgids/` custody and `adapters/` logs, plus a
/// fake adapter: a shell script ignoring `-I -m synth_code.provider`.
struct Fixture {
    state: PathBuf,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.state);
    }
}

impl Fixture {
    fn new(label: &str, body: &str) -> Result<Self> {
        let state = std::env::temp_dir().join(format!(
            "step-transport-{label}-{}-{}",
            std::process::id(),
            SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(state.join("pgids"))?;
        std::fs::create_dir_all(state.join("adapters"))?;
        let script = state.join("adapter.sh");
        std::fs::write(&script, format!("#!/bin/sh\nread -r request\n{body}\n"))?;
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755))?;
        Ok(Self { state })
    }

    fn transport<S: StepSink>(&self, sink: S) -> AdapterStepTransport<S> {
        AdapterStepTransport::new(
            self.state.join("adapter.sh").into_os_string(),
            self.state.join("pgids"),
            "loop-run-turn-1".to_owned(),
            sink,
        )
    }

    fn marker(&self) -> PathBuf {
        self.state.join("survived")
    }
}

fn receipt(key: &str, calls: &str) -> String {
    format!(
        r#"{{"version":2,"kind":"step.receipt","provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_0","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_0","step":0,"messages":[{{"message_id":"m0","index":0,"phase":"final","text":"hello world","stream_final":true}}],"usage":null,"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
    )
}

fn echo(line: &str) -> String {
    format!("cat <<'FRAME'\n{line}\nFRAME")
}

fn request() -> Result<Box<RawValue>> {
    Ok(RawValue::from_string(r#"{"version":3,"kind":"step"}"#.to_owned())?)
}

fn delta(offset: usize, text: &str) -> String {
    format!(
        r#"{{"version":2,"kind":"message.delta","message_id":"m0","phase":"final","offset":{offset},"text":"{text}"}}"#
    )
}

/// The surface's view of an event, reading every forwarded field.
fn describe(event: StepEvent) -> String {
    match event {
        StepEvent::MessageDelta { message_id, phase, offset, text } => {
            format!("{message_id}/{phase:?}@{offset}:{text}")
        }
        StepEvent::MessageCompleted(message) => format!("done:{}", message.message_id),
        StepEvent::ReasoningDelta { item, offset, text } => format!("{item}@{offset}:{text}"),
        StepEvent::ReasoningSummary { item, text } => format!("{item}:summary:{text}"),
        StepEvent::Progress { label } => format!("progress:{label}"),
        StepEvent::Retrying { fault, progress } => {
            format!("retrying:{:?}/{:?}:{}", progress.attempt, progress.limit, fault.cause)
        }
        StepEvent::StepStarted => "step".to_owned(),
    }
}

fn typed(error: &anyhow::Error) -> Option<&StepTransportError> {
    error.downcast_ref::<StepTransportError>()
}

#[tokio::test]
async fn step_transport_reports_waiting_before_provider_request() -> Result<()> {
    let fixture = Fixture::new("queued-progress", &echo(&receipt(KEY, "")))?;
    let (notice, received) = tokio::sync::oneshot::channel();
    let mut notice = Some(notice);
    let mut progress = Vec::new();
    let provider = crate::roles::DispatchProvider::Inkling;
    let mut transport = fixture.transport(|event: StepEvent| {
        if let StepEvent::Progress { label } = event {
            progress.push(label);
            if let Some(sender) = notice.take() {
                let _ = sender.send(());
            }
        }
        Ok(())
    }).with_provider(provider).with_inkling_max_in_flight(1);
    let credential = format!("{}:{}", transport.program.to_string_lossy(), provider.id());
    let lane = crate::credential_gate::STEP_CREDENTIALS.lane_key(&credential, transport.role);
    let permit = crate::credential_gate::STEP_CREDENTIALS.admit_with_limit(&lane, transport.priority, 1).await?;
    let payload = request()?;
    let (result, waited) = tokio::join!(transport.send(&payload, KEY), async {
        let received = time::timeout(Duration::from_secs(3), received).await;
        drop(permit);
        received
    });
    waited??;
    result?;
    drop(transport);
    assert_eq!(progress, ["Waiting for an available provider slot…", "Sending provider request…"]);
    Ok(())
}

#[tokio::test]
async fn step_transport_returns_receipt_and_forwards_deltas_in_order() -> Result<()> {
    let body = [
        echo(r#"{"version":2,"kind":"retrying","attempt":2,"limit":4,"fault":{"code":"provider_disconnected","stage":"provider","retryable":true,"upstream_status":null,"cause":"stream interrupted"}}"#),
        echo(&delta(0, "hello")),
        echo(r#"{"version":2,"kind":"reasoning.delta","item":"r0","offset":0,"text":"think"}"#),
        echo(&delta(5, " world")),
        echo(&receipt(KEY, r#"{"call_id":"c1","name":"read_file","arguments":"{\"path\":\"a\"}"}"#)),
    ]
    .join("\n");
    let fixture = Fixture::new("receipt", &body)?;
    let mut seen = Vec::new();
    let mut transport = fixture.transport(|event: StepEvent| {
        seen.push(describe(event));
        Ok(())
    });
    let receipt = transport.send(&request()?, KEY).await?;
    drop(transport);
    anyhow::ensure!(receipt.function_calls.len() == 1);
    anyhow::ensure!(receipt.function_calls[0].call_id == "c1");
    anyhow::ensure!(
        seen == [
            "step",
            "retrying:Some(2)/Some(4):stream interrupted",
            "m0/Final@0:hello",
            "r0@0:think",
            "m0/Final@5: world"
        ],
        "{seen:?}"
    );
    Ok(())
}

#[tokio::test]
async fn step_transport_embeds_pretty_tool_schema_on_one_physical_line() -> Result<()> {
    let body = format!(
        "case \"$request\" in *'\"tools\":[{{\"parameters\":{{\"type\":\"object\"}}}}]'*) ;; *) exit 51 ;; esac\n{}",
        echo(&receipt(KEY, "")),
    );
    let fixture = Fixture::new("tool-schema-line", &body)?;
    let input = RawValue::from_string(
        "{\"version\":3,\"kind\":\"step\",\"tools\":[{\"parameters\":{\n  \"type\":\"object\"\n}}]}".to_owned(),
    )?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let result = transport.send(&input, KEY).await?;
    assert_eq!(result.turn, "resp_0");
    Ok(())
}

#[tokio::test]
async fn step_transport_refuses_foreign_idempotency_key() -> Result<()> {
    let fixture = Fixture::new("key", &echo(&receipt("other-key", "")))?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::IdempotencyKeyMismatch { .. })), "{error:#}");
    Ok(())
}

#[tokio::test]
async fn step_transport_fault_carries_partial_receipt() -> Result<()> {
    let fault = r#"{"version":2,"kind":"fault","fault":{"code":"adapter_protocol","stage":"provider","retryable":false,"upstream_status":null,"cause":"empty_step_output: nothing"},"partial_receipt":{"version":2,"kind":"step.receipt","provider":"inkling-2-mini","turn":"resp_0","step":0,"messages":[{"message_id":"m0","index":0,"phase":"final","text":"half","stream_final":false}],"function_calls":[],"usage":null,"history_verified":false}}"#;
    let fixture = Fixture::new("fault", &echo(fault))?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    let Some(StepTransportError::Fault { fault, partial: Some(partial), .. }) = typed(&error) else {
        anyhow::bail!("expected typed fault with partial: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::AdapterProtocol);
    anyhow::ensure!(partial.messages.first().map(|message| message.text.as_str()) == Some("half"));
    Ok(())
}

#[tokio::test]
async fn step_transport_cancel_kills_process_group() -> Result<()> {
    let fixture = Fixture::new("cancel", "")?;
    let marker = fixture.marker();
    let script = format!(
        "{}\n(sleep 2; touch '{}') &\nsleep 30",
        echo(&delta(0, "started")),
        marker.display()
    );
    std::fs::write(
        fixture.state.join("adapter.sh"),
        format!("#!/bin/sh\nread -r request\n{script}\n"),
    )?;
    let (started_tx, started_rx) = tokio::sync::oneshot::channel();
    let mut started = Some(started_tx);
    let mut transport = fixture.transport(move |_: StepEvent| {
        if let Some(started) = started.take() {
            let _ = started.send(());
        }
        Ok(())
    });
    let cancel = transport.cancel_handle();
    let canceller = tokio::spawn(async move {
        let _ = started_rx.await;
        cancel.cancel();
    });
    let begun = std::time::Instant::now();
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    canceller.await?;
    anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::ShoalCancellationUnknown { response_id: None })), "{error:#}");
    anyhow::ensure!(begun.elapsed() < Duration::from_secs(10));
    time::sleep(Duration::from_secs(3)).await;
    anyhow::ensure!(!Path::new(&marker).exists(), "adapter descendant survived cancellation");
    Ok(())
}

#[tokio::test]
async fn cancellation_waits_for_shoal_confirmation_after_acceptance() -> Result<()> {
    let accepted = r#"{"version":2,"kind":"shoal.accepted","response_id":"resp_queued"}"#;
    let queued = r#"{"version":2,"kind":"turn.progress","label":"Queued at Shoal"}"#;
    let confirmed = r#"{"version":2,"kind":"fault","fault":{"code":"cancel_requested","stage":"provider","retryable":false,"upstream_status":null,"cause":"shoal_cancel_confirmed","shoal_response_id":"resp_queued"}}"#;
    let body = format!(
        "confirm() {{\n{}\nexit 0\n}}\ntrap confirm USR1\n{}\n{}\nwhile :; do sleep 0.05; done",
        echo(confirmed),
        echo(accepted),
        echo(queued),
    );
    let fixture = Fixture::new("cancel-at-shoal", &body)?;
    let (started_tx, started_rx) = tokio::sync::oneshot::channel();
    let mut started = Some(started_tx);
    let mut transport = fixture.transport(move |event: StepEvent| {
        if matches!(event, StepEvent::Progress { .. }) {
            if let Some(started) = started.take() {
                let _ = started.send(());
            }
        }
        Ok(())
    });
    let cancel = transport.cancel_handle();
    let canceller = tokio::spawn(async move {
        let _ = started_rx.await;
        cancel.cancel();
    });
    let response = transport.send(&request()?, KEY).await;
    canceller.await?;
    let Err(error) = response else {
        anyhow::bail!("expected cancellation after provider acceptance");
    };
    let Some(StepTransportError::Fault { fault, .. }) = typed(&error) else {
        anyhow::bail!("expected a confirmed provider cancellation: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::CancelRequested);
    anyhow::ensure!(fault.cause == "shoal_cancel_confirmed");
    anyhow::ensure!(fault.shoal_response_id.as_deref() == Some("resp_queued"));
    Ok(())
}

#[tokio::test]
async fn step_transport_refuses_oversize_line() -> Result<()> {
    let body = format!(
        "head -c {} /dev/zero | tr '\\0' 'x'\necho",
        LIMITS.adapter_line_bytes + 1
    );
    let fixture = Fixture::new("oversize", &body)?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    let Some(StepTransportError::Budget { budget, .. }) = typed(&error) else {
        anyhow::bail!("expected typed budget refusal: {error:#}");
    };
    anyhow::ensure!(*budget == "adapter_line_bytes");
    anyhow::ensure!(typed(&error).map(StepTransportError::fault_code) == Some(FaultCode::OutputBudgetExceeded));
    Ok(())
}

#[tokio::test]
async fn step_transport_idle_timeout_is_typed() -> Result<()> {
    let fixture = Fixture::new("idle", "sleep 30")?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_idle(Duration::from_millis(300));
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::IdleTimeout { .. })), "{error:#}");
    Ok(())
}

#[tokio::test]
async fn credential_transport_serializes_adapters_that_refuse_overlap() -> Result<()> {
    let body = format!(
        r#"base=$(dirname "$0")
mkdir "$base/lease" || exit 74
printf '%s\n' "$request" >> "$base/admissions"
case "$request" in
  *holder*) while ! test -f "$base/release"; do sleep 0.01; done ;;
esac
rmdir "$base/lease"
{}"#,
        echo(&receipt(KEY, "")),
    );
    let fixture = Fixture::new("one-per-credential", &body)?;
    let (holder, side, core) = (
        RawValue::from_string(r#"{"marker":"holder"}"#.to_owned())?,
        RawValue::from_string(r#"{"marker":"side"}"#.to_owned())?,
        RawValue::from_string(r#"{"marker":"core"}"#.to_owned())?,
    );
    // This adapter refuses any overlap: model a saturated lane (one permit) to pin the ordering.
    let mut held_transport = fixture.transport(|_: StepEvent| Ok(())).with_inkling_max_in_flight(1);
    let mut side_transport = fixture.transport(|_: StepEvent| Ok(())).with_inkling_max_in_flight(1);
    let mut core_transport = fixture.transport(|_: StepEvent| Ok(())).with_inkling_max_in_flight(1);
    held_transport.set_role(StepRole::Side);
    side_transport.set_role(StepRole::Side);
    core_transport.set_role(StepRole::Core);
    let setup = async {
        tokio::time::timeout(Duration::from_secs(2), async {
            while !fixture.state.join("admissions").is_file() {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        }).await?;
        let side = side_transport.send(&side, KEY);
        let core = core_transport.send(&core, KEY);
        tokio::pin!(side, core);
        // Both transport admissions are registered before releasing the first adapter.
        tokio::select! {
            biased;
            result = &mut side => anyhow::bail!("side acquired before release: {result:?}"),
            result = &mut core => anyhow::bail!("core acquired before release: {result:?}"),
            _ = std::future::ready(()) => {}
        }
        std::fs::write(fixture.state.join("release"), [])?;
        let (side, core) = tokio::join!(side, core);
        side?;
        core?;
        anyhow::Ok(())
    };
    let held_step = held_transport.send(&holder, KEY);
    let (receipt, result) = tokio::time::timeout(
        Duration::from_secs(8),
        async { tokio::join!(held_step, setup) },
    ).await?;
    receipt?;
    result?;
    let admissions = std::fs::read_to_string(fixture.state.join("admissions"))?;
    assert_eq!(
        admissions.lines().collect::<Vec<_>>(),
        [r#"{"marker":"holder"}"#, r#"{"marker":"core"}"#, r#"{"marker":"side"}"#],
    );
    Ok(())
}

/// The adapter's frame for a Gateway `dependency_unavailable` at `call_admission` (live
/// ee561e02: slow Gateway Postgres ran out its admission budget). Nothing was dispatched.
const ANSWER_LOST: &str = r#"{"version":2,"kind":"fault","fault":{"code":"answer_lost","stage":"provider","retryable":false,"upstream_status":null,"cause":"worker_execution_uncertain","shoal_response_id":"resp_1"}}"#;
const GATEWAY_ADMISSION_REFUSED: &str = r#"{"version":2,"kind":"fault","fault":{"code":"provider_unavailable","stage":"admission","retryable":true,"upstream_status":503,"cause":"dependency_unavailable at call_admission"}}"#;

/// An adapter that answers the Gateway admission refusal for its first `refusals` runs
/// (counted in `attempts`), then the receipt.
fn admission_refusing(refusals: u32) -> String {
    format!(
        r#"base=$(dirname "$0")
echo x >> "$base/attempts"
if [ "$(wc -l < "$base/attempts")" -le {refusals} ]; then
{}
exit 0
fi
{}"#,
        echo(GATEWAY_ADMISSION_REFUSED),
        echo(&receipt(KEY, "")),
    )
}

fn attempts(fixture: &Fixture) -> Result<usize> {
    Ok(std::fs::read_to_string(fixture.state.join("attempts"))?.lines().count())
}

/// A core step the Gateway refuses once at call admission is re-sent and completes.
#[tokio::test]
async fn gateway_admission_refusal_is_retried_for_core() -> Result<()> {
    let fixture = Fixture::new("gateway-admission-retry", &admission_refusing(1))?;
    let mut seen = Vec::new();
    let mut transport = fixture
        .transport(|event: StepEvent| {
            seen.push(describe(event));
            Ok(())
        })
        .with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Core);
    let receipt = transport.send(&request()?, KEY).await?;
    drop(transport);
    anyhow::ensure!(receipt.request_idempotency_key == KEY);
    anyhow::ensure!(attempts(&fixture)? == 2, "attempts {}", attempts(&fixture)?);
    // The re-send is the same step: one boundary, so its messages keep the step's numbering.
    anyhow::ensure!(seen == ["step"], "{seen:?}");
    Ok(())
}

/// The refusal cannot authorize a fresh adapter after any model output.
#[tokio::test]
async fn gateway_admission_fault_after_output_is_never_resent() -> Result<()> {
    let body = format!(
        "base=$(dirname \"$0\")\necho x >> \"$base/attempts\"\n{}\n{}",
        echo(&delta(0, "already dispatched")),
        echo(GATEWAY_ADMISSION_REFUSED),
    );
    let fixture = Fixture::new("gateway-admission-after-output", &body)?;
    let mut transport = fixture
        .transport(|_: StepEvent| Ok(()))
        .with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Delegate);
    let Err(error) = transport.send(&request()?, KEY).await else {
        anyhow::bail!("expected a fault");
    };
    anyhow::ensure!(matches!(
        typed(&error),
        Some(StepTransportError::Fault { output_observed: true, .. })
    ));
    anyhow::ensure!(attempts(&fixture)? == 1);
    Ok(())
}

/// A retained response ID fences replay even if an adapter calls the fault an admission refusal.
#[tokio::test]
async fn accepted_response_id_fences_gateway_admission_replay() -> Result<()> {
    let reported = GATEWAY_ADMISSION_REFUSED.replace(
        r#""upstream_status":503"#,
        r#""upstream_status":503,"shoal_response_id":"resp_accepted""#,
    );
    let body = format!(
        "base=$(dirname \"$0\")\necho x >> \"$base/attempts\"\n{}",
        echo(&reported),
    );
    let fixture = Fixture::new("gateway-admission-with-response", &body)?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let Err(error) = transport.send(&request()?, KEY).await else {
        anyhow::bail!("expected a fault");
    };
    let transport_error = typed(&error).ok_or_else(|| anyhow::anyhow!("expected a transport fault"))?;
    let fault = transport_error.engine_fault("inkling", crate::fault::Stage::Adapter, Default::default());
    anyhow::ensure!(fault.detail.shoal_response_id.as_deref() == Some("resp_accepted"));
    anyhow::ensure!(fault.detail.upstream_status == Some(503));
    anyhow::ensure!(attempts(&fixture)? == 1);
    Ok(())
}

/// Past `PROVIDER_GATEWAY_ADMISSION_ATTEMPTS` the typed, retryable admission fault comes back.
#[tokio::test]
async fn gateway_admission_retry_is_bounded_and_keeps_the_typed_fault() -> Result<()> {
    let fixture = Fixture::new("gateway-admission-bound", &admission_refusing(u32::MAX))?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Delegate);
    let error = transport.send(&request()?, KEY).await.err().ok_or_else(|| anyhow::anyhow!("accepted"))?;
    let Some(StepTransportError::Fault { fault, .. }) = typed(&error) else {
        anyhow::bail!("expected the typed admission fault: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::ProviderUnavailable && fault.retryable, "{fault:?}");
    let limit = usize::from(engine_core::limits::PROVIDER_GATEWAY_ADMISSION_ATTEMPTS);
    anyhow::ensure!(attempts(&fixture)? == limit, "attempts {} != {limit}", attempts(&fixture)?);
    Ok(())
}

/// Only the admission-stage refusal is re-sent: a provider-stage `provider_unavailable`
/// (even marked retryable) ends after one attempt; a side step retries transient admission
/// refusals up to `PROVIDER_GATEWAY_ADMISSION_SIDE_ATTEMPTS`.
#[tokio::test]
async fn other_faults_are_not_resent_and_side_admission_retries_are_bounded() -> Result<()> {
    let provider_stage = GATEWAY_ADMISSION_REFUSED.replace(r#""stage":"admission""#, r#""stage":"provider""#);
    let body = format!("base=$(dirname \"$0\")\necho x >> \"$base/attempts\"\n{}", echo(&provider_stage));
    let fixture = Fixture::new("gateway-provider-stage", &body)?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Core);
    anyhow::ensure!(transport.send(&request()?, KEY).await.is_err());
    anyhow::ensure!(attempts(&fixture)? == 1);

    // The service may have answered and charged for it: only the owner asks again.
    for role in [StepRole::Core, StepRole::Side] {
        let body = format!("base=$(dirname \"$0\")\necho x >> \"$base/attempts\"\n{}", echo(ANSWER_LOST));
        let lost = Fixture::new(&format!("answer-lost-{role:?}"), &body)?;
        let mut transport = lost.transport(|_: StepEvent| Ok(())).with_admission_backoff(Duration::from_millis(10));
        transport.set_role(role);
        let error = transport.send(&request()?, KEY).await.err().context("a lost answer was accepted")?;
        let fault = typed(&error).context("untyped")?.engine_fault("inkling", crate::fault::Stage::Adapter, Default::default());
        anyhow::ensure!(fault.label == "The model service lost the answer", "{fault:?}");
        anyhow::ensure!(!fault.detail.retryable && attempts(&lost)? == 1, "{fault:?}");
    }

    let side_recovers = Fixture::new("gateway-admission-side-recovers", &admission_refusing(1))?;
    let mut transport = side_recovers
        .transport(|_: StepEvent| Ok(()))
        .with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Side);
    let receipt = transport.send(&request()?, KEY).await?;
    anyhow::ensure!(receipt.request_idempotency_key == KEY);
    anyhow::ensure!(attempts(&side_recovers)? == 2);

    let side = Fixture::new("gateway-admission-side", &admission_refusing(u32::MAX))?;
    let mut transport = side.transport(|_: StepEvent| Ok(())).with_admission_backoff(Duration::from_millis(10));
    transport.set_role(StepRole::Side);
    anyhow::ensure!(transport.send(&request()?, KEY).await.is_err());
    let side_limit = usize::from(engine_core::limits::PROVIDER_GATEWAY_ADMISSION_SIDE_ATTEMPTS);
    anyhow::ensure!(attempts(&side)? == side_limit, "attempts {} != {side_limit}", attempts(&side)?);
    Ok(())
}

/// The credential permit is released before sleeping on a Gateway admission backoff so
/// another queued step on the same credential can proceed immediately during the sleep.
#[tokio::test]
async fn credential_permit_is_released_during_gateway_admission_backoff() -> Result<()> {
    let body = format!(
        r#"base=$(dirname "$0")
case "$request" in
  *retryer*)
    echo x >> "$base/retryer-attempts"
    if [ "$(wc -l < "$base/retryer-attempts")" -eq 1 ]; then
      {}
      exit 0
    fi
    ;;
esac
printf '%s\n' "$request" >> "$base/completed"
{}"#,
        echo(GATEWAY_ADMISSION_REFUSED),
        echo(&receipt(KEY, "")),
    );
    let fixture = Fixture::new("permit-released-backoff", &body)?;
    let retryer_req = RawValue::from_string(r#"{"marker":"retryer"}"#.to_owned())?;
    let other_req = RawValue::from_string(r#"{"marker":"other"}"#.to_owned())?;
    let mut retryer = fixture
        .transport(|_: StepEvent| Ok(()))
        .with_admission_backoff(Duration::from_millis(600));
    retryer.set_role(StepRole::Core);
    let mut other = fixture.transport(|_: StepEvent| Ok(()));
    other.set_role(StepRole::Core);

    let retryer_fut = retryer.send(&retryer_req, KEY);
    let other_fut = async {
        tokio::time::timeout(Duration::from_secs(2), async {
            while !fixture.state.join("retryer-attempts").is_file() {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await?;
        let started = std::time::Instant::now();
        other.send(&other_req, KEY).await?;
        anyhow::Ok(started.elapsed())
    };
    let (retryer_res, other_elapsed) =
        tokio::time::timeout(Duration::from_secs(5), async { tokio::join!(retryer_fut, other_fut) })
            .await?;
    retryer_res?;
    let elapsed = other_elapsed?;
    anyhow::ensure!(
        elapsed < Duration::from_millis(450),
        "other step waited for retryer backoff: {elapsed:?}"
    );
    let completed = std::fs::read_to_string(fixture.state.join("completed"))?;
    let lines: Vec<_> = completed.lines().collect();
    anyhow::ensure!(
        lines.len() == 2
            && lines[0].contains(r#""marker":"other""#)
            && lines[1].contains(r#""marker":"retryer""#),
        "expected other to finish during retryer backoff: {lines:?}"
    );
    Ok(())
}

/// A receipt naming the credential lane the adapter presented (SYN-6436).
fn lane_receipt(lane: &str) -> String {
    let plain = receipt(KEY, "");
    format!("{},\"credential_lane\":{{\"lane\":\"{lane}\"}}}}", &plain[..plain.len() - 1])
}

/// A fake Shoal that admits one call per credential (exit 74 on overlap). Side steps
/// present `side_credential`; core steps present `core`. A `holder` step waits for `release`.
fn per_credential_shoal(side_credential: &str, lane: &str) -> String {
    format!(
        r#"base=$(dirname "$0")
case "$request" in *side*) cred={side_credential} ;; *) cred=core ;; esac
mkdir "$base/lease-$cred" || exit 74
printf '%s\n' "$request" >> "$base/admissions"
case "$request" in
  *holder*) while ! test -f "$base/release"; do sleep 0.01; done ;;
esac
rmdir "$base/lease-$cred"
{}"#,
        echo(&lane_receipt(lane)),
    )
}

/// Runs a warm-up core step (its receipt reports the side lane, as live core's first step
/// does), then holds a core step and sends a side step: `Ok(true)` when the side step
/// finished while core still held its call.
async fn side_finishes_while_core_holds(fixture: &Fixture, provider: crate::roles::DispatchProvider) -> Result<bool> {
    lane_finishes_while_core_holds(fixture, provider, StepRole::Side, r#"{"marker":"side"}"#).await
}

/// As [`side_finishes_while_core_holds`], for a step of `role` sending `request`.
async fn lane_finishes_while_core_holds(
    fixture: &Fixture,
    provider: crate::roles::DispatchProvider,
    role: StepRole,
    request: &str,
) -> Result<bool> {
    let side_request = RawValue::from_string(request.to_owned())?;
    // The per-credential fakes admit one call per grant: model a saturated Inkling lane.
    let mut side_transport = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider).with_inkling_max_in_flight(1);
    side_transport.set_role(role);
    let holder = RawValue::from_string(r#"{"marker":"core-holder"}"#.to_owned())?;
    let mut core_transport = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider).with_inkling_max_in_flight(1);
    core_transport.set_role(StepRole::Core);
    core_transport.send(&RawValue::from_string(r#"{"marker":"core-warm"}"#.to_owned())?, KEY).await?;
    let core = core_transport.send(&holder, KEY);
    let probe = async {
        tokio::time::timeout(Duration::from_secs(2), async {
            while !std::fs::read_to_string(fixture.state.join("admissions")).unwrap_or_default().contains("holder") {
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        })
        .await?;
        let overlapped = tokio::time::timeout(Duration::from_millis(1500), side_transport.send(&side_request, KEY))
            .await
            .map(|result| result.map(|_| ()));
        std::fs::write(fixture.state.join("release"), [])?;
        anyhow::Ok(overlapped)
    };
    let (core, probe) = tokio::time::timeout(Duration::from_secs(10), async { tokio::join!(core, probe) }).await?;
    core?;
    match probe? {
        Ok(side) => {
            side?;
            Ok(true)
        }
        Err(_elapsed) => Ok(false),
    }
}

/// SYN-6436: a side lane that presents its own grant overlaps a held core call freely.
#[tokio::test]
async fn distinct_grants_let_a_side_step_overlap_a_held_core_step() -> Result<()> {
    let fixture = Fixture::new("own-side-grant", &per_credential_shoal("side", "own"))?;
    anyhow::ensure!(side_finishes_while_core_holds(&fixture, crate::roles::DispatchProvider::Inkling).await?, "side step waited behind core");
    Ok(())
}

/// A receipt naming the delegate lane the adapter presented (SYN-6436 credlanes).
fn delegate_lane_receipt(lane: &str) -> String {
    let plain = receipt(KEY, "");
    format!("{},\"delegate_lane\":{{\"lane\":\"{lane}\"}}}}", &plain[..plain.len() - 1])
}

/// A fake Shoal admitting one call per credential (exit 74 on overlap): delegate steps
/// present `delegate_credential`, every other step presents `core`.
fn per_credential_delegate_shoal(delegate_credential: &str, lane: &str) -> String {
    format!(
        r#"base=$(dirname "$0")
case "$request" in *delegate*) cred={delegate_credential} ;; *) cred=core ;; esac
mkdir "$base/lease-$cred" || exit 74
printf '%s\n' "$request" >> "$base/admissions"
case "$request" in
  *holder*) while ! test -f "$base/release"; do sleep 0.01; done ;;
esac
rmdir "$base/lease-$cred"
{}"#,
        echo(&delegate_lane_receipt(lane)),
    )
}

/// SYN-6436 credlanes: once core's receipt reports the delegate lane's own grant, a
/// delegated child's step overlaps a held core call instead of queueing behind it.
#[tokio::test]
async fn a_delegate_lane_with_its_own_grant_overlaps_a_held_core_step() -> Result<()> {
    let fixture = Fixture::new("own-delegate-grant", &per_credential_delegate_shoal("delegate", "own"))?;
    let provider = crate::roles::DispatchProvider::Inkling;
    anyhow::ensure!(
        lane_finishes_while_core_holds(&fixture, provider, StepRole::Delegate, r#"{"marker":"delegate"}"#).await?,
        "delegate step waited behind core"
    );
    Ok(())
}

/// A delegate step whose mint fell back to core's grant (`shared`) stays behind core's
/// held call: the fake Shoal never sees an overlap on one grant.
#[tokio::test]
async fn a_shared_delegate_lane_keeps_children_behind_a_held_core_step() -> Result<()> {
    let fixture = Fixture::new("shared-delegate-grant", &per_credential_delegate_shoal("core", "shared"))?;
    let provider = crate::roles::DispatchProvider::Inkling;
    anyhow::ensure!(
        !lane_finishes_while_core_holds(&fixture, provider, StepRole::Delegate, r#"{"marker":"delegate"}"#).await?,
        "delegate overlapped core on one grant"
    );
    Ok(())
}

/// A side step on core's shared grant still waits for core's call (no Shoal overlap refusal).
#[tokio::test]
async fn a_shared_grant_keeps_side_behind_a_held_core_step() -> Result<()> {
    let fixture = Fixture::new("shared-side-grant", &per_credential_shoal("core", "shared"))?;
    anyhow::ensure!(!side_finishes_while_core_holds(&fixture, crate::roles::DispatchProvider::Inkling).await?, "side overlapped core on one grant");
    Ok(())
}

/// SYN-6436 credlanes (installed product): one Shoal session token, no lanes reported. Shoal
/// admits concurrent turns on one token (distinct conversations), so the runtime admits up to
/// `PROVIDER_CREDENTIAL_INKLING_MAX_IN_FLIGHT` concurrent Inkling calls on one credential: a child
/// or side step overlaps Core's held call, and the call past the limit waits for a permit.
#[tokio::test]
async fn one_inkling_session_admits_concurrent_calls_up_to_the_limit() -> Result<()> {
    let body = format!(
        r#"base=$(dirname "$0")
printf '%s\n' "$request" >> "$base/admissions"
case "$request" in
  *holder*) while ! test -f "$base/release"; do sleep 0.01; done ;;
esac
{}"#,
        echo(&receipt(KEY, "")),
    );
    let fixture = Fixture::new("inkling-concurrent", &body)?;
    let provider = crate::roles::DispatchProvider::Inkling;
    let limit = engine_core::limits::PROVIDER_CREDENTIAL_INKLING_MAX_IN_FLIGHT;
    anyhow::ensure!(limit > 1, "Inkling must admit more than one call per session");
    let mut holders = tokio::task::JoinSet::new();
    for index in 0..limit - 1 {
        let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
        transport.set_role(if index == 0 { StepRole::Core } else { StepRole::Delegate });
        let holder = RawValue::from_string(format!(r#"{{"marker":"holder-{index}"}}"#))?;
        holders.spawn(async move { transport.send(&holder, KEY).await });
    }
    let admitted = |count: usize| {
        let path = fixture.state.join("admissions");
        async move {
            tokio::time::timeout(Duration::from_secs(3), async {
                while std::fs::read_to_string(&path).unwrap_or_default().lines().count() < count {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
            })
            .await
        }
    };
    admitted(limit - 1).await.map_err(|_| anyhow::anyhow!("held Inkling calls were serialized"))?;
    // One more call fits under the limit and finishes while every holder is still in flight.
    let mut side = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
    side.set_role(StepRole::Side);
    tokio::time::timeout(Duration::from_secs(2), side.send(&RawValue::from_string(r#"{"marker":"side"}"#.to_owned())?, KEY))
        .await
        .map_err(|_| anyhow::anyhow!("a call under the limit waited behind held calls"))??;
    // Saturate the limit: the next call waits for a permit until a holder is released.
    let mut last_holder = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
    last_holder.set_role(StepRole::Delegate);
    holders.spawn(async move {
        last_holder.send(&RawValue::from_string(r#"{"marker":"holder-last"}"#.to_owned())?, KEY).await
    });
    admitted(limit + 1).await.map_err(|_| anyhow::anyhow!("the last holder was not admitted"))?;
    let mut over = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
    over.set_role(StepRole::Core);
    let over_request = RawValue::from_string(r#"{"marker":"over"}"#.to_owned())?;
    let waited = tokio::time::timeout(Duration::from_millis(300), over.send(&over_request, KEY)).await.is_err();
    std::fs::write(fixture.state.join("release"), [])?;
    while let Some(joined) = holders.join_next().await {
        joined??;
    }
    anyhow::ensure!(waited, "a call past the limit was admitted");
    Ok(())
}

/// ChatGPT/Codex subscription allows concurrent in-flight calls up to
/// `PROVIDER_CREDENTIAL_CODEX_MAX_IN_FLIGHT`, and still never splits the side lane
/// (so once all codex slots are saturated, a side step waits even if a receipt named
/// `credential_lane: own`).
#[tokio::test]
async fn a_codex_subscription_allows_concurrency_and_never_splits_the_side_lane() -> Result<()> {
    let body = format!(
        r#"base=$(dirname "$0")
printf '%s\n' "$request" >> "$base/admissions"
case "$request" in
  *holder*) while ! test -f "$base/release"; do sleep 0.01; done ;;
esac
{}"#,
        echo(&lane_receipt("own")),
    );
    let fixture = Fixture::new("codex-concurrent-no-split", &body)?;
    let provider = crate::roles::DispatchProvider::ChatGptSubscription;

    // Warm up with a receipt reporting `credential_lane: own` — Codex ignores lane splitting.
    let mut warm = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
    warm.set_role(StepRole::Core);
    warm.send(&RawValue::from_string(r#"{"marker":"warm"}"#.to_owned())?, KEY).await?;

    // With 1 core step held, a concurrent side step finishes freely (codex allows >1 in-flight).
    anyhow::ensure!(
        side_finishes_while_core_holds(&fixture, provider).await?,
        "codex subscription serialized a concurrent call"
    );

    // Reset markers and saturate all `PROVIDER_CREDENTIAL_CODEX_MAX_IN_FLIGHT` slots with core holders.
    let _ = std::fs::remove_file(fixture.state.join("release"));
    let _ = std::fs::remove_file(fixture.state.join("admissions"));
    let limit = engine_core::limits::PROVIDER_CREDENTIAL_CODEX_MAX_IN_FLIGHT;
    let side_req = RawValue::from_string(r#"{"marker":"side"}"#.to_owned())?;
    let mut holders = tokio::task::JoinSet::new();
    for _ in 0..limit {
        let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
        transport.set_role(StepRole::Core);
        let holder_req = RawValue::from_string(r#"{"marker":"core-holder"}"#.to_owned())?;
        holders.spawn(async move { transport.send(&holder_req, KEY).await });
    }
    let mut side_transport = fixture.transport(|_: StepEvent| Ok(())).with_provider(provider);
    side_transport.set_role(StepRole::Side);

    tokio::time::timeout(Duration::from_secs(3), async {
        while std::fs::read_to_string(fixture.state.join("admissions"))
            .unwrap_or_default()
            .lines()
            .count()
            < limit
        {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await?;
    let overlapped = tokio::time::timeout(Duration::from_millis(400), side_transport.send(&side_req, KEY))
        .await
        .is_ok();
    std::fs::write(fixture.state.join("release"), [])?;
    while let Some(joined) = tokio::time::timeout(Duration::from_secs(10), holders.join_next()).await? {
        joined??;
    }
    anyhow::ensure!(!overlapped, "codex side step bypassed max_in_flight via a split lane");
    Ok(())
}

// budget402: a refused budget carve while sibling calls hold the grant.

const BUDGET_REFUSED: &str = r#"{"version":2,"kind":"fault","fault":{"code":"quota","stage":"provider","retryable":false,"upstream_status":402,"cause":"shoal_budget_limit_exceeded"}}"#;

/// An adapter that counts its runs: the first prints `first`, every later run requires
/// the `settled` marker (written before the sibling's permit drops) and answers.
fn budget_fixture(label: &str, first: &str) -> Result<Fixture> {
    let fixture = Fixture::new(label, "")?;
    let state = fixture.state.display().to_string();
    let script = format!(
        "#!/bin/sh\nread -r request\nprintf '%s\\n' \"$request\" >> '{state}/requests'\nn=$(cat '{state}/count' 2>/dev/null || echo 0)\nn=$((n+1))\necho $n > '{state}/count'\nif [ $n -eq 1 ]; then\n{first}\nexit 0\nfi\n[ -f '{state}/settled' ] || exit 9\n{}\n",
        echo(&receipt(KEY, ""))
    );
    std::fs::write(fixture.state.join("adapter.sh"), script)?;
    Ok(fixture)
}

impl Fixture {
    fn requests(&self) -> Result<Vec<String>> {
        Ok(std::fs::read_to_string(self.state.join("requests"))?.lines().map(str::to_owned).collect())
    }

    fn runs(&self) -> usize {
        std::fs::read_to_string(self.state.join("count"))
            .ok()
            .and_then(|count| count.trim().parse().ok())
            .unwrap_or(0)
    }

    /// A sibling call in flight on this fixture's Inkling credential (core lane).
    async fn sibling(&self) -> Result<crate::credential_gate::CredentialPermit> {
        let credential = format!(
            "{}:{}",
            self.state.join("adapter.sh").display(),
            crate::roles::DispatchProvider::Inkling.id()
        );
        Ok(crate::credential_gate::STEP_CREDENTIALS
            .admit_with_limit(
                &credential,
                Priority::Foreground,
                engine_core::limits::PROVIDER_CREDENTIAL_INKLING_MAX_IN_FLIGHT,
            )
            .await?)
    }

    /// Settle `sibling` once the first run has been refused: mark, then release.
    fn settle_after_first_run(&self, sibling: crate::credential_gate::CredentialPermit) -> tokio::task::JoinHandle<Result<()>> {
        let (state, count) = (self.state.clone(), self.state.join("count"));
        tokio::spawn(async move {
            while !count.exists() {
                time::sleep(Duration::from_millis(20)).await;
            }
            time::sleep(Duration::from_millis(300)).await;
            std::fs::write(state.join("settled"), "")?;
            drop(sibling);
            Ok(())
        })
    }
}

#[tokio::test]
async fn a_refused_carve_with_a_sibling_in_flight_resends_after_it_settles() -> Result<()> {
    let fixture = budget_fixture("budget-settle", &echo(BUDGET_REFUSED))?;
    let settler = fixture.settle_after_first_run(fixture.sibling().await?);
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let receipt = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY)).await??;
    settler.await??;
    anyhow::ensure!(fixture.runs() == 2, "runs {}", fixture.runs());
    let wait = receipt.budget_wait.ok_or_else(|| anyhow::anyhow!("no budget.wait_for_settle fact"))?;
    anyhow::ensure!(wait.kind == crate::budget_settle::BudgetWaitKind::WaitForSettle);
    let requests = fixture.requests()?;
    anyhow::ensure!(
        !requests[0].contains("budget_resend") && requests[1].contains("\"budget_resend\":1"),
        "the re-send must carry its count so the adapter sends a fresh key: {requests:?}"
    );
    anyhow::ensure!((wait.refusals, wait.resends) == (1, 1), "{wait:?}");
    anyhow::ensure!(
        serde_json::to_value(&wait)?["kind"] == "budget.wait_for_settle",
        "{wait:?}"
    );
    Ok(())
}

#[tokio::test]
async fn a_refused_carve_with_no_sibling_in_flight_is_final() -> Result<()> {
    let fixture = budget_fixture("budget-alone", &echo(BUDGET_REFUSED))?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_budget_settle_wait(Duration::from_secs(3));
    let begun = std::time::Instant::now();
    let error = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY))
        .await?
        .err()
        .ok_or_else(|| anyhow::anyhow!("accepted"))?;
    let Some(StepTransportError::Fault { fault, partial: None, output_observed: false }) = typed(&error) else {
        anyhow::bail!("expected the plain final refusal: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::Quota && fault.upstream_status == Some(402));
    anyhow::ensure!(begun.elapsed() < Duration::from_secs(2), "waited {:?}", begun.elapsed());
    anyhow::ensure!(fixture.runs() == 1, "runs {}", fixture.runs());
    Ok(())
}

#[tokio::test]
async fn a_bounded_settle_wait_expires_into_a_typed_refusal() -> Result<()> {
    let fixture = budget_fixture("budget-expired", &echo(BUDGET_REFUSED))?;
    let sibling = fixture.sibling().await?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(())).with_budget_settle_wait(Duration::from_millis(300));
    let error = time::timeout(Duration::from_secs(10), transport.send(&request()?, KEY))
        .await?
        .err()
        .ok_or_else(|| anyhow::anyhow!("accepted"))?;
    drop(sibling);
    let Some(StepTransportError::BudgetSettleRefused { fault, wait, end }) = typed(&error) else {
        anyhow::bail!("expected the typed settle refusal: {error:#}");
    };
    anyhow::ensure!(*end == crate::budget_settle::SettleEnd::WaitExpired, "{end}");
    anyhow::ensure!((wait.refusals, wait.resends) == (1, 0), "{wait:?}");
    anyhow::ensure!(wait.waited_ms >= 300, "{wait:?}");
    anyhow::ensure!(fault.code == FaultCode::Quota);
    let typed_error = typed(&error).ok_or_else(|| anyhow::anyhow!("untyped"))?;
    anyhow::ensure!(typed_error.fault_code() == FaultCode::Quota && !typed_error.retryable());
    anyhow::ensure!(error.to_string().contains("budget.wait_for_settle settle_wait_expired"), "{error:#}");
    anyhow::ensure!(fixture.runs() == 1, "runs {}", fixture.runs());
    Ok(())
}

#[tokio::test]
async fn a_refused_carve_after_streamed_output_is_never_resent() -> Result<()> {
    let first = format!("{}\n{}", echo(&delta(0, "partial")), echo(BUDGET_REFUSED));
    let fixture = budget_fixture("budget-streamed", &first)?;
    let settler = fixture.settle_after_first_run(fixture.sibling().await?);
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY))
        .await?
        .err()
        .ok_or_else(|| anyhow::anyhow!("resent after streamed output"))?;
    settler.await??;
    anyhow::ensure!(
        matches!(typed(&error), Some(StepTransportError::Fault { fault, .. }) if fault.code == FaultCode::Quota),
        "{error:#}"
    );
    anyhow::ensure!(fixture.runs() == 1, "runs {}", fixture.runs());
    Ok(())
}

/// Two calls refused together, with no other call holding budget: neither release is a
/// settle, so one ends final at once and the other waits out its bound. No re-send storm.
#[tokio::test]
async fn calls_refused_together_never_resend_on_each_others_release() -> Result<()> {
    // The first run is refused while the second is still in flight; the second later.
    let body = format!("if [ \"$n\" -eq 1 ]; then sleep 0.2; else sleep 0.8; fi\n{}", echo(BUDGET_REFUSED));
    let fixture = Fixture::new("budget-together", "")?;
    let state = fixture.state.display().to_string();
    std::fs::write(
        fixture.state.join("adapter.sh"),
        format!("#!/bin/sh\nread -r request\necho run >> '{state}/runs'\nn=$(wc -l < '{state}/runs')\n{body}\n"),
    )?;
    let wait = Duration::from_millis(800);
    let mut first = fixture.transport(|_: StepEvent| Ok(())).with_budget_settle_wait(wait);
    let mut second = fixture.transport(|_: StepEvent| Ok(())).with_budget_settle_wait(wait);
    let (request_a, request_b) = (request()?, request()?);
    let (a, b) = time::timeout(
        Duration::from_secs(20),
        async { tokio::join!(first.send(&request_a, KEY), second.send(&request_b, KEY)) },
    )
    .await?;
    let errors = [a.err(), b.err()];
    let ends: Vec<String> = errors
        .iter()
        .map(|error| match error.as_ref().and_then(typed) {
            Some(StepTransportError::Fault { fault, .. }) if fault.code == FaultCode::Quota => "final".to_owned(),
            Some(StepTransportError::BudgetSettleRefused { wait, end, .. }) => {
                format!("{end}/{}", wait.resends)
            }
            other => format!("{other:?}"),
        })
        .collect();
    let runs = std::fs::read_to_string(fixture.state.join("runs"))?.lines().count();
    anyhow::ensure!(runs == 2, "runs {runs}, ends {ends:?}");
    anyhow::ensure!(
        ends.contains(&"final".to_owned()) && ends.contains(&"settle_wait_expired/0".to_owned()),
        "{ends:?}"
    );
    Ok(())
}

/// The re-send's frame (hence its derived key) is a function of the step and the re-send
/// count only: a replayed step, on a fresh transport, sends the same frames.
#[tokio::test]
async fn a_replayed_step_sends_the_same_budget_resend_frames() -> Result<()> {
    let mut sent = Vec::new();
    for label in ["budget-replay-a", "budget-replay-b"] {
        let fixture = budget_fixture(label, &echo(BUDGET_REFUSED))?;
        let settler = fixture.settle_after_first_run(fixture.sibling().await?);
        let mut transport = fixture.transport(|_: StepEvent| Ok(()));
        time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY)).await??;
        settler.await??;
        sent.push(fixture.requests()?);
    }
    anyhow::ensure!(sent[0].len() == 2 && sent[0] == sent[1], "{sent:?}");
    anyhow::ensure!(sent[0][0] != sent[0][1], "{sent:?}");
    Ok(())
}

// starve (F5): an upstream single-flight hold while a sibling call is in flight.

const SINGLE_FLIGHT_HOLD: &str = r#"{"version":2,"kind":"fault","fault":{"code":"rate_limit_exceeded","stage":"provider","retryable":true,"upstream_status":503,"cause":"rate_hold"}}"#;

/// The upstream admits one call per credential and refuses Core's call `rate_hold` while a
/// side call holds it (macq F5). The step re-queues at the gate and re-sends only after
/// the sibling releases, instead of failing `rate_limit_exceeded`.
#[tokio::test]
async fn a_single_flight_hold_with_a_sibling_in_flight_resends_after_it_releases() -> Result<()> {
    let fixture = budget_fixture("hold-sibling", &echo(SINGLE_FLIGHT_HOLD))?;
    let settler = fixture.settle_after_first_run(fixture.sibling().await?);
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let receipt = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY)).await??;
    settler.await??;
    anyhow::ensure!(fixture.runs() == 2, "runs {}", fixture.runs());
    anyhow::ensure!(receipt.budget_wait.is_none(), "a hold is not a budget wait: {:?}", receipt.budget_wait);
    let requests = fixture.requests()?;
    anyhow::ensure!(
        requests[0].contains("\"fail_fast_single_flight\":true"),
        "first attempt with sibling in flight must carry fail_fast_single_flight:true: {requests:?}"
    );
    anyhow::ensure!(
        !requests[1].contains("fail_fast_single_flight"),
        "resend sent alone after sibling settled omits fail_fast_single_flight: {requests:?}"
    );
    let first_raw: std::collections::BTreeMap<String, Box<RawValue>> = serde_json::from_str(&requests[0])?;
    let second_raw: std::collections::BTreeMap<String, Box<RawValue>> = serde_json::from_str(&requests[1])?;
    let first_fields: Vec<(&str, &str)> = first_raw
        .iter()
        .filter(|(k, _)| k.as_str() != "fail_fast_single_flight")
        .map(|(k, v)| (k.as_str(), v.get()))
        .collect();
    let second_fields: Vec<(&str, &str)> = second_raw
        .iter()
        .map(|(k, v)| (k.as_str(), v.get()))
        .collect();
    anyhow::ensure!(first_fields == second_fields, "semantic step fields must remain identical: {requests:?}");
    Ok(())
}

/// Once the upstream has shown it admits one call, a later step on the credential waits at
/// the gate behind the in-flight call instead of reaching the upstream to be refused.
#[tokio::test]
async fn a_learned_single_flight_credential_queues_later_steps_at_the_gate() -> Result<()> {
    let fixture = budget_fixture("hold-learned", &echo(SINGLE_FLIGHT_HOLD))?;
    let settler = fixture.settle_after_first_run(fixture.sibling().await?);
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY)).await??;
    settler.await??;
    let held = fixture.sibling().await?;
    let mut later = Box::pin(fixture.sibling());
    anyhow::ensure!(
        time::timeout(Duration::from_millis(200), later.as_mut()).await.is_err(),
        "a second call was admitted on a credential the upstream single-flights"
    );
    drop(held);
    drop(time::timeout(Duration::from_secs(2), later).await??);
    Ok(())
}

/// A hold with no sibling in flight is not ours to wait out: it stays final, at once.
#[tokio::test]
async fn a_single_flight_hold_with_no_sibling_in_flight_is_final() -> Result<()> {
    let fixture = budget_fixture("hold-alone", &echo(SINGLE_FLIGHT_HOLD))?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY))
        .await?
        .err()
        .ok_or_else(|| anyhow::anyhow!("accepted"))?;
    let Some(StepTransportError::Fault { fault, partial: None, output_observed: false }) = typed(&error) else {
        anyhow::bail!("expected the plain final hold: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::RateLimitExceeded && fault.cause == "rate_hold", "{fault:?}");
    anyhow::ensure!(fixture.runs() == 1, "runs {}", fixture.runs());
    Ok(())
}

/// Shoal's `session_turn_in_flight` holds one turn per conversation, not per credential: it
/// never lowers the credential's capacity, even with a sibling in flight.
#[tokio::test]
async fn a_per_conversation_hold_never_lowers_the_credential() -> Result<()> {
    let per_conversation = SINGLE_FLIGHT_HOLD.replace("rate_hold", "session_turn_in_flight");
    let fixture = budget_fixture("hold-conversation", &echo(&per_conversation))?;
    let sibling = fixture.sibling().await?;
    let mut transport = fixture.transport(|_: StepEvent| Ok(()));
    let error = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY)).await?.err();
    anyhow::ensure!(error.is_some(), "a per-conversation hold was re-sent");
    anyhow::ensure!(fixture.runs() == 1, "runs {}", fixture.runs());
    let second = time::timeout(Duration::from_millis(200), fixture.sibling())
        .await
        .map_err(|_| anyhow::anyhow!("the credential was lowered by a per-conversation hold"))??;
    drop((sibling, second));
    Ok(())
}

/// SYN-6598 negative control: when single-flight requeue budget is exhausted, the transport
/// returns a typed `SingleFlightExhausted` error instead of retrying unboundedly.
#[tokio::test]
async fn single_flight_requeue_past_bound_returns_typed_exhausted_error() -> Result<()> {
    let fixture = budget_fixture("hold-exhausted", &echo(SINGLE_FLIGHT_HOLD))?;
    let sibling = fixture.sibling().await?;
    let mut transport = fixture
        .transport(|_: StepEvent| Ok(()))
        .with_single_flight_requeue_max(0);
    let error = time::timeout(Duration::from_secs(20), transport.send(&request()?, KEY))
        .await?
        .err()
        .ok_or_else(|| anyhow::anyhow!("expected single_flight_requeue_exhausted"))?;
    drop(sibling);
    let Some(StepTransportError::SingleFlightExhausted { fault, requeues }) = typed(&error) else {
        anyhow::bail!("expected SingleFlightExhausted, got: {error:#}");
    };
    anyhow::ensure!(fault.code == FaultCode::RateLimitExceeded && fault.cause == "rate_hold", "{fault:?}");
    anyhow::ensure!(*requeues == 1, "requeues={requeues}");
    anyhow::ensure!(error.to_string().contains("single_flight_requeue_exhausted"), "{error:#}");
    anyhow::ensure!(fixture.runs() == 1, "runs={}", fixture.runs());
    Ok(())
}

#[tokio::test]
async fn core_withdrawal_while_waiting_for_a_credential_slot_stops_dispatch() -> Result<()> {
    use crate::journal_actor::CommitHints;

    const RUN: &str = "loop-run";
    let fixture = Fixture::new(
        "core-withdrawal",
        "touch \"$(dirname \"$0\")/survived\"; exit 91",
    )?;
    let db = crate::journal::open(&fixture.state)?;
    db.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
    let (journal, writer_task) = Journal::start(db, &fixture.state, CommitHints::default())?;

    let (queued, progress) = tokio::sync::oneshot::channel();
    let mut queued = Some(queued);
    let mut transport = fixture.transport(move |event: StepEvent| {
        if let StepEvent::Progress { label } = event
            && label == "Waiting for an available provider slot…"
        {
            queued.take().context("duplicate queue progress")?.send(())
                .map_err(|()| anyhow::anyhow!("queue progress not observed"))?;
        }
        Ok(())
    })
    .with_dispatch_journal(journal.clone(), RUN.to_owned())
    .with_inkling_max_in_flight(1);
    transport.set_core_model(Some(crate::step_receipt::STEP_MODEL));

    let gate = &*crate::credential_gate::STEP_CREDENTIALS;
    let credential = format!("{}:{}", transport.program.to_string_lossy(), transport.provider.id());
    let lane = gate.lane_key(&credential, StepRole::Core);
    let permit = gate.admit(&lane, Priority::Foreground).await?;
    let request = request()?;
    let withdraw = async {
        time::timeout(Duration::from_secs(2), progress).await??;
        journal.transact(|db| crate::model_catalog::withdraw_core_for_test(
            db, RUN, "inkling-2-mini", crate::step_receipt::STEP_MODEL,
        )).await
    };
    let (result, withdrawal) = tokio::join!(transport.send(&request, KEY), async move {
        let withdrawal = withdraw.await;
        permit.release_unsettled();
        withdrawal
    });
    drop(transport);
    drop(journal);
    writer_task.await?;
    withdrawal?;
    let error = result.err().context("withdrawn Core model dispatched")?;
    assert_eq!(
        error.downcast_ref::<crate::fault::Refusal>().map(|refusal| refusal.failed_check),
        Some("model_dispatch_authorized"),
    );
    assert!(!fixture.marker().exists());
    assert_eq!(std::fs::read_dir(fixture.state.join("adapters"))?.count(), 0);
    Ok(())
}

#[tokio::test]
async fn queued_agents_share_one_adapter_slot_and_cancel_without_dispatch() -> Result<()> {
    // These turns share the same provider program and credential. The core
    // adapter echoes progress and waits for an explicit release signal.
    const CORE_KEY: &str = "run/core-turn/step-0";
    const SIDE_KEY: &str = "run/side-turn/step-0";
    const DELEGATE_KEY: &str = "run/delegate-turn/step-0";
    let body = format!(
        "case \"$request\" in\n\
         *'{CORE_KEY}'*)\n{}\n\
         while [ ! -f \"$(dirname \"$0\")/release-core\" ]; do sleep 0.01; done\n{}\n;;\n\
         *'{SIDE_KEY}'*) touch \"$(dirname \"$0\")/side-dispatched\"; exit 91 ;;\n\
         *'{DELEGATE_KEY}'*) {}\n;;\n\
         *) exit 92 ;;\n\
         esac",
        echo(&delta(0, "core started")),
        echo(&receipt(CORE_KEY, "")),
        echo(&receipt(DELEGATE_KEY, "")),
    );
    let fixture = Fixture::new("agent-contention", &body)?;
    let adapter_logs = fixture.state.join("adapters");
    let core_request = to_agent_request(CORE_KEY)?;
    let side_request = to_agent_request(SIDE_KEY)?;
    let delegate_request = to_agent_request(DELEGATE_KEY)?;
    let (core_started, core_progress) = tokio::sync::oneshot::channel();
    let mut core_started = Some(core_started);
    let mut core = fixture.transport(move |event: StepEvent| {
        if let StepEvent::MessageDelta { .. } = event {
            core_started.take().context("duplicate core progress")?.send(())
                .map_err(|()| anyhow::anyhow!("core progress not observed"))?;
        }
        Ok(())
    }).with_inkling_max_in_flight(1);
    let (side_queued, side_progress) = tokio::sync::oneshot::channel();
    let mut side_queued = Some(side_queued);
    let mut side = fixture.transport(move |event: StepEvent| {
        if let StepEvent::Progress { .. } = event {
            side_queued.take().context("side turn dispatched after cancellation")?.send(())
                .map_err(|()| anyhow::anyhow!("side queue progress not observed"))?;
        }
        Ok(())
    }).with_inkling_max_in_flight(1);
    let (delegate_queued, delegate_progress) = tokio::sync::oneshot::channel();
    let mut delegate_queued = Some(delegate_queued);
    let mut delegate = fixture.transport(move |event: StepEvent| {
        if let StepEvent::Progress { .. } = event {
            if let Some(queued) = delegate_queued.take() {
                queued.send(()).map_err(|()| anyhow::anyhow!("delegate queue progress not observed"))?;
            }
        }
        Ok(())
    }).with_inkling_max_in_flight(1);
    core.set_role(StepRole::Core);
    side.set_role(StepRole::Side);
    delegate.set_role(StepRole::Delegate);
    let side_cancel = side.cancel_handle();
    let launch_agents = async {
        core_progress.await?;
        let control = async {
            side_progress.await?;
            delegate_progress.await?;
            assert_eq!(std::fs::read_dir(&adapter_logs)?.count(), 1, "queued agents started adapters");
            side_cancel.cancel();
            std::fs::write(fixture.state.join("release-core"), b"")?;
            anyhow::Ok(())
        };
        let (side, delegate, controlled) = tokio::join!(
            side.send(&side_request, SIDE_KEY),
            delegate.send(&delegate_request, DELEGATE_KEY),
            control,
        );
        controlled?;
        let error = side.err().context("cancelled side turn returned a receipt")?;
        assert!(matches!(typed(&error), Some(StepTransportError::Cancelled)), "{error:#}");
        anyhow::Ok(delegate?)
    };
    let (core, delegate) = time::timeout(Duration::from_secs(8), async {
        tokio::join!(core.send(&core_request, CORE_KEY), launch_agents)
    }).await?;
    assert_eq!(core?.request_idempotency_key, CORE_KEY);
    assert_eq!(delegate?.request_idempotency_key, DELEGATE_KEY);
    assert_eq!(std::fs::read_dir(adapter_logs)?.count(), 2);
    assert!(!fixture.state.join("side-dispatched").exists());
    Ok(())
}

fn to_agent_request(key: &str) -> Result<Box<RawValue>> {
    Ok(serde_json::value::to_raw_value(&serde_json::json!({
        "version": 3, "kind": "step", "idempotency_key": key,
    }))?)
}
