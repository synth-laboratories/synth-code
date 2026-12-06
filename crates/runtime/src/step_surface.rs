//! Forwards an Inkling step's streaming frames to the turn surface.
//!
//! The adapter transport's [`StepSink`] is synchronous, while the surface path
//! (`AdapterStream::apply`) journals and publishes asynchronously. [`ChannelSink`]
//! queues each [`StepEvent`] in adapter order; [`StepSurface::forward`] drains the
//! queue through the same `AdapterStream` every provider turn uses, so delta-offset
//! continuity, the text/output byte budgets and live publish are one code path.

use std::{
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

use anyhow::{Context, Result, anyhow};
use rusqlite::{Connection, params};
use serde::Serialize;
use serde_json::value::{RawValue, to_raw_value};
use tokio::sync::{mpsc, watch};

use crate::{
    adapter_frames::AdapterFrame,
    adapter_stream::{AdapterStream, Effect},
    budgets::LIMITS,
    fault::FaultCode,
    journal_reply::CommandReply,
    roles::ProviderDispatch,
    step_loop::{
        OwnedStepTurn, STEP_INSTRUCTIONS, StepJournal, StepLoopOutcome, StepRole, StepTransport, StepTurn,
        drive_cancellable,
    },
    step_settle::{AwaitingApprovalReceipt, AwaitingApprovalStatus, StepPark, park_step_turn, settle_cancelled, settle_steps},
    step_transport::{AdapterStepTransport, StepCancel, StepEvent, StepSink},
    tool_registry::ToolRegistry,
    turn_actor::{JobPhase, Steering, Turn, TurnMsg},
};

/// The stepped role of a dispatched node; the side role stays single-shot.
pub(crate) fn step_role(role: &str) -> Option<StepRole> {
    match role {
        "side" => None,
        "core" => Some(StepRole::Core),
        _ => Some(StepRole::Delegate),
    }
}

/// The one user message of a stepped turn: the dispatch context, verbatim.
#[derive(Serialize)]
struct UserMessage<'a> {
    #[serde(rename = "type")]
    kind: &'static str,
    role: &'static str,
    content: &'a str,
}

pub(crate) fn user_input(context: &str) -> Result<Box<RawValue>> {
    Ok(to_raw_value(&UserMessage { kind: "message", role: "user", content: context })?)
}

/// The owned step turn of a dispatch started under `reservation`.
pub(crate) fn step_turn(
    run: &str,
    turn: &str,
    actor: &str,
    role: StepRole,
    context: &str,
    reservation: i64,
) -> Result<OwnedStepTurn> {
    let user = user_input(context)?;
    Ok(OwnedStepTurn::new(&StepTurn {
        run,
        turn,
        actor,
        role,
        instructions: STEP_INSTRUCTIONS,
        user_input: &user,
        cause: reservation,
        byte_limit: LIMITS.adapter_receipt_bytes,
    }))
}

/// Rebuild a parked turn's [`OwnedStepTurn`] from the journal: the turns row
/// (role), the job (reservation) and the dispatched context blob the
/// reservation fact references. Same inputs as [`step_turn`] at dispatch, so the
/// rebuilt requests are byte-identical (else `step_request_drift`).
pub(crate) fn rebuild_step_turn(db: &Connection, run: &str, turn: &str) -> Result<OwnedStepTurn> {
    let (actor, reservation): (String, i64) = db
        .query_row(
            "SELECT t.role,j.seq FROM turns t JOIN jobs j ON j.run=t.run AND j.id=t.id
             WHERE t.run=? AND t.id=?",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .with_context(|| format!("step_turn_rebuild_missing_turn: {run}/{turn}"))?;
    let role = step_role(&actor)
        .ok_or_else(|| anyhow!("step_turn_rebuild_side_role: {run}/{turn} is a single-shot side turn"))?;
    let body: Vec<u8> = db
        .query_row(
            "SELECT b.body FROM events e JOIN blobs b ON b.sha256=json_extract(e.payload,'$.context_ref.sha256')
             WHERE e.run=? AND e.seq=?",
            params![run, reservation],
            |row| row.get(0),
        )
        .with_context(|| format!("step_turn_rebuild_missing_context: {run}/{turn}"))?;
    let context = String::from_utf8(body).context("step_turn_rebuild_context_utf8")?;
    step_turn(run, turn, &actor, role, &context, reservation)
}

/// Builds one step's transport around the surface sink, with its cancel handle.
pub(crate) type StepTransportFactory<'a, T> = dyn FnMut(ChannelSink) -> Result<(T, StepCancel)> + Send + 'a;

/// The production step transport: one `synth_code.provider` process per step.
pub(crate) fn adapter_transport<S: StepSink>(
    turn: &Turn<'_>,
    custody: &Path,
    sink: S,
) -> Result<(AdapterStepTransport<S>, StepCancel)> {
    let program = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
        .ok_or_else(|| turn.fault(FaultCode::AdapterStart, "provider_interpreter_required"))?;
    let transport = AdapterStepTransport::new(program, custody.to_path_buf(), format!("{}-{}", turn.run, turn.id), sink);
    let cancel = transport.cancel_handle();
    Ok((transport, cancel))
}

/// Drive a stepped (Inkling core/delegate) turn to settlement or park: deltas
/// reach the surface in adapter order while the loop runs, and a control commit
/// that leaves `running` cancels the in-flight step.
pub(crate) async fn run_steps<T: StepTransport>(
    turn: &Turn<'_>,
    dispatch: &ProviderDispatch,
    role: StepRole,
    controls: &mut watch::Receiver<TurnMsg>,
    transport: &mut StepTransportFactory<'_, T>,
) -> Result<CommandReply> {
    let (run, id) = (turn.run.to_owned(), turn.id.to_owned());
    let started = turn
        .journal
        .transact(move |db| crate::turn_settlement::step_turn_started(db, &run, &id))
        .await?;
    if started.phase != JobPhase::Running {
        return crate::turn_actor::settle(turn.journal, turn.run, turn.id, turn.cancelled()).await;
    }
    let after = u64::try_from(started.reservation).context("step_turn_negative_reservation")?;
    turn.live.begin(turn.run, turn.id, after)?;
    let owned = step_turn(
        turn.run,
        turn.id,
        dispatch.role(),
        role,
        dispatch.context(),
        started.reservation,
    )?;
    let registry = ToolRegistry::with_terminals(turn.journal.surfaces().terminals.clone());
    let cancelled = AtomicBool::new(false);
    let mut stream = AdapterStream::default();
    stream.after = after;
    let mut watching = true;
    let mut steers = Vec::new();
    loop {
        let (sink, surface) = channel(stream);
        let (step_transport, cancel) = transport(sink)?;
        let view = owned.view();
        let check = || cancelled.load(Ordering::Acquire);
        let drive = async {
            let mut step_transport = step_transport;
            drive_cancellable(turn.journal, &registry, &view, &mut step_transport, &check).await
        };
        let work = async { tokio::join!(drive, surface.forward(turn)) };
        tokio::pin!(work);
        let (outcome, forwarded) = loop {
            tokio::select! {
                done = &mut work => break done,
                changed = controls.changed(), if watching => {
                    if changed.is_err() {
                        watching = false;
                        continue;
                    }
                    let batch = turn.claim_controls().await?;
                    steers.extend(batch.steering);
                    if batch.phase != JobPhase::Running {
                        cancelled.store(true, Ordering::Release);
                        cancel.cancel();
                    }
                }
            }
        };
        refuse_steering(turn, &mut steers).await?;
        stream = forwarded?;
        match outcome? {
            StepLoopOutcome::Finished(receipt) => {
                return settle_steps(turn.journal, turn.run, turn.id, receipt).await.map(CommandReply::Encoded);
            }
            StepLoopOutcome::AwaitingApproval { effect_ids } => {
                if park_step_turn(turn.journal, turn.run, turn.id, effect_ids.clone()).await? == StepPark::Parked {
                    return Ok(CommandReply::AwaitingApproval(AwaitingApprovalReceipt {
                        status: AwaitingApprovalStatus::AwaitingApproval,
                        run: turn.run.to_owned(),
                        turn: turn.id.to_owned(),
                        effect_ids,
                    }));
                }
            }
            StepLoopOutcome::Cancelled { .. } => {
                return settle_cancelled(turn.journal, turn.run, turn.id).await.map(CommandReply::Encoded);
            }
        }
    }
}

/// A step turn has no live steering channel: refuse every steer claimed during
/// the step (and any still pending) so the owner's message is kept as input for
/// the next turn. Runs after each step, before settle, park or cancel.
async fn refuse_steering(turn: &Turn<'_>, steers: &mut Vec<Steering>) -> Result<()> {
    loop {
        for steer in steers.drain(..) {
            turn.refuse_step_steer(&steer).await?;
        }
        match turn.claim_controls().await?.steering {
            Some(next) => steers.push(next),
            None => return Ok(()),
        }
    }
}

/// The transport-side half: queues events without blocking the step reader.
pub(crate) struct ChannelSink(mpsc::UnboundedSender<StepEvent>);

impl StepSink for ChannelSink {
    fn event(&mut self, event: StepEvent) -> Result<()> {
        self.0
            .send(event)
            .map_err(|_| anyhow!("step_surface_closed: the surface forwarder stopped"))
    }
}

/// The surface-side half: applies queued events to the turn's stream.
pub(crate) struct StepSurface {
    events: mpsc::UnboundedReceiver<StepEvent>,
    stream: AdapterStream,
}

/// A connected sink/surface pair.
pub(crate) fn channel(stream: AdapterStream) -> (ChannelSink, StepSurface) {
    let (sender, events) = mpsc::unbounded_channel();
    (ChannelSink(sender), StepSurface { events, stream })
}

impl StepSurface {
    /// Apply every event until the sink is dropped. The first surface error ends
    /// forwarding; dropping the receiver then fails the next sink send, which the
    /// transport reports as `Surface`.
    pub(crate) async fn forward(mut self, turn: &Turn<'_>) -> Result<AdapterStream> {
        while let Some(event) = self.events.recv().await {
            match self.stream.apply(turn, frame(event)).await? {
                Effect::Continue => {}
                Effect::ClaimControls | Effect::Terminal(_) => {
                    anyhow::bail!("step_surface_unexpected_effect: a step event produced a non-stream effect");
                }
            }
        }
        Ok(self.stream)
    }
}

#[cfg(test)]
impl StepSurface {
    /// Test-only: collect every event in order until the sink drops.
    pub(crate) async fn drain(mut self) -> (AdapterStream, Vec<StepEvent>) {
        let mut events = Vec::new();
        while let Some(event) = self.events.recv().await {
            events.push(event);
        }
        (self.stream, events)
    }
}

fn frame(event: StepEvent) -> AdapterFrame {
    match event {
        StepEvent::MessageDelta { message_id, phase, offset, text } => {
            AdapterFrame::MessageDelta { message_id, phase, offset, text }
        }
        StepEvent::MessageCompleted(message) => AdapterFrame::MessageCompleted(message),
        StepEvent::ReasoningDelta { item, offset, text } => {
            AdapterFrame::ReasoningDelta { item, offset, text }
        }
        StepEvent::ReasoningSummary { item, text } => AdapterFrame::ReasoningSummary { item, text },
        StepEvent::Progress { label } => AdapterFrame::Progress { label },
        StepEvent::Retrying { fault, progress } => AdapterFrame::Retrying { fault, progress },
    }
}
