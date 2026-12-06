use super::*;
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
    }
}

fn typed(error: &anyhow::Error) -> Option<&StepTransportError> {
    error.downcast_ref::<StepTransportError>()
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
    let Some(StepTransportError::Fault { fault, partial: Some(partial) }) = typed(&error) else {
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
    anyhow::ensure!(matches!(typed(&error), Some(StepTransportError::Cancelled)), "{error:#}");
    anyhow::ensure!(begun.elapsed() < Duration::from_secs(10));
    time::sleep(Duration::from_secs(3)).await;
    anyhow::ensure!(!Path::new(&marker).exists(), "adapter descendant survived cancellation");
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
