use crate::{
    adapter_frames::AdapterFrame,
    adapter_stream::{AdapterStream, Effect, budget_fault},
    budgets::{Budgets, LIMITS},
    fault::{EngineFault, FaultCode},
    provider_receipt::ProviderReceipt,
    provider_session::ProviderSession,
    roles::ProviderDispatch,
    turn_actor::{ControlBatch, JobPhase, Turn, TurnMsg},
};
use anyhow::{Context, Result, ensure};
use engine_core::limits::PROVIDER_REQUEST_WRITE_TIMEOUT_SECONDS;
use serde::Serialize;
use serde_json::json;
use std::{path::Path, time::Duration};
use tokio::{
    io::{AsyncBufRead, AsyncBufReadExt, AsyncWriteExt},
    process::ChildStdin,
    sync::watch,
    time::{self, Instant},
};

#[derive(Clone, Debug)]
pub enum AdapterOutcome {
    Complete(ProviderReceipt),
    Failed {
        fault: EngineFault,
        partial: Option<ProviderReceipt>,
    },
}

impl AdapterOutcome {
    pub fn failure(fault: EngineFault) -> Self {
        Self::Failed {
            fault,
            partial: None,
        }
    }
}

#[derive(Serialize)]
struct AdapterRequest<'a> {
    #[serde(flatten)]
    dispatch: &'a ProviderDispatch,
    adapter_timeout_seconds: u64,
    budgets: &'a Budgets,
    adapter_custody_fd: i32,
    #[serde(skip_serializing_if = "Option::is_none")]
    adapter_session: Option<u64>,
    /// What this request may not take off this Mac (`turn_context::security_md`).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    this_mac_only: Vec<String>,
}

pub(crate) async fn run_adapter(
    turn: &Turn<'_>,
    directory: &Path,
    dispatch: &ProviderDispatch,
    controls: &mut watch::Receiver<TurnMsg>,
) -> Result<AdapterOutcome> {
    let binding = dispatch.session_binding();
    let timeout =
        Duration::from_secs(LIMITS.timeout_seconds(&binding.role, dispatch.provider().id()));
    use crate::step_loop::StepJournal as _;
    let run = turn.run.to_owned();
    let this_mac_only = turn
        .journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let lines = crate::turn_context::security_md::this_mac_only(&tx, &run)?;
            tx.commit()?;
            Ok(lines)
        })
        .await?;
    // Every provider turn owns a fresh adapter process; nothing is pooled.
    let mut session = ProviderSession::spawn(turn, directory)?;
    let request = AdapterRequest {
        dispatch,
        adapter_timeout_seconds: timeout.as_secs(),
        budgets: &LIMITS,
        adapter_custody_fd: session.custody_fd,
        adapter_session: None,
        this_mac_only,
    };

    let mut stream = AdapterStream::default();
    let mut framing = SessionFraming::default();
    let execution = match turn.started(session.pid).await {
        Ok(started) if started.phase == JobPhase::Running => {
            stream.after = started.reservation;
            match turn.live.begin(turn.run, turn.id, started.reservation) {
                Ok(()) => {
                    read_adapter(
                        turn,
                        &mut session,
                        &request,
                        Instant::now() + timeout,
                        controls,
                        &mut stream,
                        &mut framing,
                    )
                    .await
                }
                Err(error) => Err(error),
            }
        }
        Ok(_) => Ok(turn.cancelled()),
        Err(error) => Err(error),
    };
    let mut outcome =
        stream.preserve_partial(turn, execution.unwrap_or_else(|error| turn.failed(error)));
    let closed = session.close().await;
    match (&mut outcome, closed) {
        (AdapterOutcome::Failed { fault, .. }, Ok(())) => {
            fault.stderr_log = Some(session.stderr_log.clone());
        }
        (AdapterOutcome::Failed { fault, .. }, Err(error)) => {
            fault
                .detail
                .cause
                .push_str(&format!("; adapter_release: {error:#}"));
            eprintln!(
                "adapter_release_pending run={} turn={} {error:#}",
                turn.run, turn.id
            );
        }
        (AdapterOutcome::Complete(_), Err(error)) => {
            eprintln!(
                "adapter_release_pending run={} turn={} {error:#}",
                turn.run, turn.id
            );
        }
        (AdapterOutcome::Complete(_), Ok(())) => (),
    }
    Ok(outcome)
}

#[derive(Default)]
struct SessionFraming {
    reservation: Option<u64>,
    ready: bool,
}

impl SessionFraming {
    fn consume(&mut self, frame: &AdapterFrame, first: bool) -> Result<bool> {
        if let AdapterFrame::SessionReady { reservation } = frame {
            ensure!(
                first && self.reservation == Some(*reservation),
                "adapter_session_reservation"
            );
            self.ready = true;
            return Ok(true);
        }
        Ok(false)
    }
}

const CONTROL_WRITE_TIMEOUT: Duration = Duration::from_secs(2);
const REQUEST_WRITE_TIMEOUT: Duration = Duration::from_secs(PROVIDER_REQUEST_WRITE_TIMEOUT_SECONDS);

/// Give the adapter its request. `None`: the turn was stopped first.
///
/// The part of the request that the pipe cannot hold waits until the adapter's Python has started
/// and reads. Stop ends that wait. Other controls that come meanwhile are returned, to be written
/// after the request.
async fn write_request(
    turn: &Turn<'_>,
    input: &mut ChildStdin,
    request: &AdapterRequest<'_>,
    wait: Duration,
    controls: &mut watch::Receiver<TurnMsg>,
) -> Result<Option<Vec<ControlBatch>>> {
    let mut claimed = Vec::new();
    let mut written = std::pin::pin!(write_frame(turn, input, request, wait));
    loop {
        tokio::select! {
            biased;
            notice = controls.changed() => {
                notice.context("turn_control_mailbox_closed")?;
                let batch = turn.claim_controls().await?;
                if batch.phase != JobPhase::Running {
                    return Ok(None);
                }
                claimed.push(batch);
            }
            done = &mut written => return done.map(|()| Some(claimed)),
        }
    }
}

async fn read_adapter(
    turn: &Turn<'_>,
    session: &mut ProviderSession,
    request: &AdapterRequest<'_>,
    mut deadline: Instant,
    controls: &mut watch::Receiver<TurnMsg>,
    stream: &mut AdapterStream,
    framing: &mut SessionFraming,
) -> Result<AdapterOutcome> {
    let (child, input, output) = (&mut session.child, &mut session.input, &mut session.output);
    let wait = remaining(deadline).min(REQUEST_WRITE_TIMEOUT);
    let Some(claimed) = write_request(turn, input, request, wait, controls).await? else {
        return Ok(turn.cancelled());
    };
    for batch in claimed {
        stream.after = batch.cursor;
        write_controls(turn, input, batch, deadline, framing.reservation).await?;
    }
    let mut first_frame = true;
    let mut reader = AdapterReader::default();
    let mut stopping: Option<Instant> = None;
    let mut output_closed = false;
    let mut outcome = None;
    // Always reconcile once, including commands committed before registration.
    let mut claim = true;
    loop {
        let limit = stopping.map_or(deadline, |stop: Instant| stop.min(deadline));
        if claim && outcome.is_none() && stopping.is_none() {
            let started = Instant::now();
            let status = turn.claim_controls().await?;
            deadline += started.elapsed();
            stream.after = status.cursor;
            if status.phase != JobPhase::Running {
                // No dispatchable provider accepts an in-band interrupt.
                return Ok(turn.cancelled());
            } else {
                claim = write_controls(turn, input, status, deadline, framing.reservation).await?;
            }
            continue;
        }

        tokio::select! {
            biased;
            _ = time::sleep_until(limit) => {
                if stopping.is_some() {
                    return Ok(outcome.unwrap_or_else(|| turn.cancelled()));
                }
                return Ok(AdapterOutcome::failure(turn.fault(FaultCode::Deadline, "adapter exceeded turn deadline")));
            }
            notice = controls.changed(), if outcome.is_none() && stopping.is_none() => {
                notice.context("turn_control_mailbox_closed")?;
                claim = true;
            }
            read = reader.next(turn, output), if !output_closed => {
                let Some(frame) = read? else {
                    output_closed = true;
                    continue;
                };
                let ready = framing.consume(&frame, first_frame).map_err(|error| {
                    turn.fault(FaultCode::AdapterProtocol, format!("{error:#}"))
                })?;
                first_frame = false;
                if ready {
                    continue;
                }
                if outcome.is_some() {
                    return Err(turn.fault(FaultCode::AdapterProtocol, "adapter frame after terminal receipt").into());
                }
                let started = Instant::now();
                let effect = stream.apply(turn, frame).await.map_err(|error| {
                    if error.is::<EngineFault>() {
                        error
                    } else {
                        turn.fault(FaultCode::AdapterProtocol, format!("{error:#}")).into()
                    }
                })?;
                let paused = started.elapsed();
                deadline += paused;
                if let Some(grace) = &mut stopping {
                    *grace += paused;
                }
                match effect {
                    Effect::Continue => (),
                    Effect::ClaimControls => claim = stopping.is_none(),
                    Effect::Terminal(receipt) if framing.ready => {
                        // The session adapter emits its terminal receipt only
                        // after joining its turn control reader.
                        return Ok(*receipt);
                    }
                    Effect::Terminal(receipt) => outcome = Some(*receipt),
                }
            }
            status = child.wait(), if output_closed => {
                let status = status?;
                if stopping.is_some() {
                    return Ok(outcome.unwrap_or_else(|| turn.cancelled()));
                }
                if !status.success() {
                    return Ok(AdapterOutcome::failure(turn.fault(FaultCode::AdapterExited, status.to_string())));
                }
                return Ok(outcome.unwrap_or_else(|| AdapterOutcome::failure(
                    turn.fault(FaultCode::Incomplete, "adapter emitted no terminal receipt"),
                )));
            }
        }
    }
}

async fn write_controls(
    turn: &Turn<'_>,
    input: &mut ChildStdin,
    controls: ControlBatch,
    deadline: Instant,
    reservation: Option<u64>,
) -> Result<bool> {
    if let Some(steering) = &controls.steering {
        write_control(turn, input, steering, deadline, reservation).await?;
    }
    for approval in controls.approvals {
        write_control(
            turn,
            input,
            &json!({"approval": approval}),
            deadline,
            reservation,
        )
        .await?;
    }
    // This legacy writer claims a single steering operation per transaction.
    // Another claim follows only until the committed batch is drained.
    Ok(controls.steering.is_some())
}

#[derive(Serialize)]
struct SessionControl<'a, T> {
    adapter_control_reservation: u64,
    #[serde(flatten)]
    control: &'a T,
}

async fn write_control(
    turn: &Turn<'_>,
    input: &mut ChildStdin,
    control: &impl Serialize,
    deadline: Instant,
    reservation: Option<u64>,
) -> Result<()> {
    let wait = remaining(deadline).min(CONTROL_WRITE_TIMEOUT);
    match reservation {
        Some(reservation) => {
            write_frame(
                turn,
                input,
                &SessionControl {
                    adapter_control_reservation: reservation,
                    control,
                },
                wait,
            )
            .await
        }
        None => write_frame(turn, input, control, wait).await,
    }
}

fn remaining(deadline: Instant) -> Duration {
    deadline.saturating_duration_since(Instant::now())
}

async fn write_frame(
    turn: &Turn<'_>,
    input: &mut ChildStdin,
    frame: &impl Serialize,
    wait: Duration,
) -> Result<()> {
    let mut bytes = serde_json::to_vec(frame)?;
    bytes.push(b'\n');
    time::timeout(wait, input.write_all(&bytes))
        .await
        .map_err(|_| {
            let mut fault = turn.fault(
            FaultCode::AdapterTransport,
            format!(
                "the adapter did not read a frame of {} bytes from its standard input within {}ms",
                bytes.len(),
                wait.as_millis()
            ),
        );
            fault.in_doubt = true;
            fault
        })??;
    Ok(())
}

#[derive(Default)]
struct AdapterReader {
    line: Vec<u8>,
    output_bytes: usize,
}

impl AdapterReader {
    // The pending line lives outside the future: a concurrent control may
    // interrupt the read without discarding consumed bytes or resetting limits.
    async fn next(
        &mut self,
        turn: &Turn<'_>,
        output: &mut (impl AsyncBufRead + Unpin),
    ) -> Result<Option<AdapterFrame>> {
        loop {
            let bytes = output.fill_buf().await?;
            if bytes.is_empty() {
                ensure!(
                    self.line.is_empty(),
                    turn.fault(FaultCode::AdapterProtocol, "truncated_adapter_frame")
                );
                return Ok(None);
            }
            let newline = bytes.iter().position(|byte| *byte == b'\n');
            let length = newline.map_or(bytes.len(), |position| position + 1);
            self.output_bytes += length;
            ensure!(
                self.output_bytes <= LIMITS.adapter_stdout_bytes,
                budget_fault(
                    turn,
                    "adapter_stdout_bytes",
                    LIMITS.adapter_stdout_bytes,
                    self.output_bytes
                )
            );
            let actual = self.line.len() + length;
            ensure!(
                actual <= LIMITS.adapter_line_bytes,
                budget_fault(
                    turn,
                    "adapter_line_bytes",
                    LIMITS.adapter_line_bytes,
                    actual
                )
            );
            self.line.extend_from_slice(&bytes[..length]);
            output.consume(length);
            if newline.is_some() {
                let frame = AdapterFrame::decode(&self.line).map_err(|error| {
                    turn.fault(FaultCode::AdapterProtocol, format!("{error:#}"))
                })?;
                self.line.clear();
                return Ok(Some(frame));
            }
        }
    }
}

#[cfg(test)]
#[path = "worker_write_tests.rs"]
mod write_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserialize;

    #[test]
    fn adapter_request_preserves_dispatch_fields_and_adds_session_custody() -> Result<()> {
        let dispatch = serde_json::from_value::<ProviderDispatch>(serde_json::from_str(
            r#"{
                "activity_updates":true,"active_nodes":{"nodes":[],"truncated":false},
                "active_sources":[],"agent_tools":false,"workspace_write":false,
                "delegated_write":true,
                "provider":"synth-swarms","role":"swarm-dispatch","model":null,
                "effort":null,"service_tier":null,"thread":null,
                "provider_thread_binding":null,"context":"Context",
                "service":{"question":"Investigate","ceiling":"1.20"},
                "identity":"run/swarm-dispatch/turn/1",
                "request_identity":"journal/run/swarm-dispatch/turn/1"
            }"#,
        )?)?;
        let private = "a \"private\" line";
        let request = AdapterRequest {
            dispatch: &dispatch,
            adapter_timeout_seconds: 15,
            budgets: &LIMITS,
            adapter_custody_fd: 4,
            adapter_session: Some(27),
            this_mac_only: vec![private.to_owned()],
        };
        #[derive(Deserialize)]
        struct Envelope {
            provider: crate::roles::DispatchProvider,
            service: SwarmRequest,
            delegated_write: bool,
            adapter_custody_fd: i32,
            adapter_session: Option<u64>,
            this_mac_only: Vec<String>,
        }
        #[derive(Deserialize)]
        struct SwarmRequest {
            question: String,
            ceiling: String,
        }
        let actual: Envelope = serde_json::from_slice(&serde_json::to_vec(&request)?)?;
        assert_eq!(actual.provider, crate::roles::DispatchProvider::Swarms);
        assert_eq!(actual.service.question, "Investigate");
        assert_eq!(actual.service.ceiling, "1.20");
        assert!(actual.delegated_write);
        assert_eq!(actual.adapter_custody_fd, 4);
        assert_eq!(actual.adapter_session, Some(27));
        assert_eq!(actual.this_mac_only, [private]);
        Ok(())
    }
}
