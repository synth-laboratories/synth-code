//! A reserved turn owns its adapter and its journal receipt independently of the caller.

use std::{path::PathBuf, time::Duration};

use crate::{
    Dispatch, JOURNAL_RETRY, Journal, call,
    fault::{EngineFault, FaultCode, FaultIds, Stage},
    turn_live::LiveRetries,
    worker::{self, AdapterOutcome},
};
use anyhow::{Context, Result};
use crate::journal_reply::CommandReply;
use serde::{Deserialize, Serialize};
use tokio::{sync::watch, time};

pub(crate) fn core_dispatch_fault(
    service: &str,
    error: &anyhow::Error,
    ids: FaultIds,
) -> Option<EngineFault> {
    let refusal = error.downcast_ref::<crate::fault::Refusal>()?;
    if !crate::input_queue::is_model_dispatch_refusal(refusal) {
        return None;
    }
    Some(EngineFault::new(
        service, Stage::Admission, FaultCode::AccessDenied, refusal.failed_check, ids,
    ))
}

#[derive(Clone, Copy)]
pub enum TurnMsg {
    ControlsCommitted,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum JobPhase {
    Running,
    /// A step turn parked on owner approval; restart recovery leaves it parked.
    AwaitingApproval,
    Stopping,
    Complete,
    Cancelled,
    Refused,
    Unknown,
}

impl JobPhase {
    pub(crate) fn from_storage(phase: &str) -> Result<Self> {
        match phase {
            "running" => Ok(Self::Running),
            "awaiting_approval" => Ok(Self::AwaitingApproval),
            "stopping" => Ok(Self::Stopping),
            "complete" => Ok(Self::Complete),
            "cancelled" => Ok(Self::Cancelled),
            "refused" => Ok(Self::Refused),
            "unknown" => Ok(Self::Unknown),
            _ => anyhow::bail!("invalid_job_phase: {phase}"),
        }
    }

    /// The turn is over: no step of it is still owed.
    pub(crate) const fn is_settled(self) -> bool {
        match self {
            Self::Complete | Self::Cancelled | Self::Refused | Self::Unknown => true,
            Self::Running | Self::AwaitingApproval | Self::Stopping => false,
        }
    }

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::AwaitingApproval => "awaiting_approval",
            Self::Stopping => "stopping",
            Self::Complete => "complete",
            Self::Cancelled => "cancelled",
            Self::Refused => "refused",
            Self::Unknown => "unknown",
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ControlBatch {
    pub phase: JobPhase,
    pub steering: Option<Steering>,
    pub(crate) approvals: Vec<crate::provider_approval::Approval>,
    pub cursor: u64,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Steering {
    pub(crate) operation: String,
    pub(crate) message: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AdapterStarted {
    pub phase: JobPhase,
    pub reservation: u64,
}

pub(crate) struct TurnActor {
    pub(crate) journal: Journal,
    pub(crate) live: LiveRetries,
    pub(crate) run: String,
    pub(crate) id: String,
    pub(crate) directory: PathBuf,
    pub(crate) controls: watch::Receiver<TurnMsg>,
}

impl TurnActor {
    pub(crate) async fn run(
        self,
        dispatch: Box<crate::roles::ProviderDispatch>,
    ) -> Result<CommandReply> {
        let Self {
            journal,
            live,
            run,
            id,
            directory,
            mut controls,
        } = self;
        let turn = Turn {
            journal: &journal,
            live: &live,
            run: &run,
            id: &id,
            service: dispatch.provider().id(),
            provider: dispatch.provider(),
        };
        let stepped = if dispatch.provider().is_stepped() {
            let (step_run, role) = (run.clone(), dispatch.role().to_owned());
            let resolved = crate::step_loop::StepJournal::transact(&journal, move |db| {
                crate::step_surface::run_step_role(db, &step_run, &role)
            })
            .await;
            match resolved {
                Ok(role) => Some(role),
                Err(error) => {
                    let reply = settle(&journal, &run, &id, turn.step_failed(error)).await;
                    live.end(&run, &id)?;
                    return reply;
                }
            }
        } else {
            None
        };
        let result = if let Some(role) = stepped {
            let mut transport =
                |sink| crate::step_surface::adapter_transport(&turn, &directory, sink);
            match Box::pin(crate::step_surface::run_steps(&turn, &dispatch, role, &mut controls, &mut transport)).await {
                Ok(reply) => Ok(reply),
                Err(error) => settle(&journal, &run, &id, turn.step_failed(error)).await,
            }
        } else {
            let outcome = worker::run_adapter(&turn, &directory, &dispatch, &mut controls)
                .await
                .unwrap_or_else(|error| turn.failed(error));
            settle(&journal, &run, &id, outcome).await
        };
        live.end(&run, &id)?;
        result
    }
}

pub struct Turn<'a> {
    pub journal: &'a Journal,
    pub live: &'a LiveRetries,
    pub run: &'a str,
    pub id: &'a str,
    pub service: &'a str,
    pub(crate) provider: crate::roles::DispatchProvider,
}

#[cfg(test)]
impl<'a> Turn<'a> {
    /// A turn wired to a test journal, outside the run supervisor.
    pub(crate) fn for_test(
        journal: &'a Journal,
        live: &'a LiveRetries,
        run: &'a str,
        id: &'a str,
        provider: crate::roles::DispatchProvider,
    ) -> Self {
        Self { journal, live, run, id, service: provider.id(), provider }
    }
}

impl<'a> Turn<'a> {
    /// A stepped turn's handle outside the dispatcher (a resumed turn).
    pub(crate) fn stepped(
        journal: &'a Journal,
        live: &'a LiveRetries,
        run: &'a str,
        id: &'a str,
        provider: crate::roles::DispatchProvider,
    ) -> Self {
        Self { journal, live, run, id, service: provider.id(), provider }
    }

    pub fn fault(&self, code: FaultCode, cause: impl Into<String>) -> EngineFault {
        EngineFault::new(
            self.service,
            Stage::Adapter,
            code,
            cause,
            FaultIds::turn(self.run, self.id),
        )
    }

    pub fn cancelled(&self) -> AdapterOutcome {
        AdapterOutcome::failure(self.fault(
            FaultCode::CancelRequested,
            "operator requested cancellation",
        ))
    }

    pub fn failed(&self, error: anyhow::Error) -> AdapterOutcome {
        if let Some(policy) = crate::messaging::policy_config_fault(&error, FaultIds::turn(self.run, self.id)) {
            return AdapterOutcome::failure(policy);
        }
        AdapterOutcome::failure(
            error.downcast::<EngineFault>().unwrap_or_else(|error| {
                self.fault(FaultCode::AdapterTransport, format!("{error:#}"))
            }),
        )
    }

    /// A stepped turn's failure: a transport error keeps its typed fault code.
    pub(crate) fn step_failed(&self, error: anyhow::Error) -> AdapterOutcome {
        if let Some(fault) = core_dispatch_fault(self.service, &error, FaultIds::turn(self.run, self.id)) {
            return AdapterOutcome::failure(fault);
        }
        match error.downcast_ref::<crate::step_transport::StepTransportError>() {
            Some(transport) => transport.turn_failure(
                self.service,
                Stage::Adapter,
                FaultIds::turn(self.run, self.id),
            ),
            None => self.failed(error),
        }
    }

    pub async fn started(&self, pgid: u32) -> Result<AdapterStarted> {
        let reply = ask(self.journal, self.run, self.id, || {
            Dispatch::AdapterStarted {
                run: self.run.into(),
                id: self.id.into(),
                pgid,
            }
        })
        .await?;
        let CommandReply::AdapterStarted(started) = reply else {
            anyhow::bail!("invalid_adapter_start_receipt");
        };
        Ok(started)
    }

    pub async fn claim_controls(&self) -> Result<ControlBatch> {
        self.pulse(None::<()>).await
    }

    pub async fn persist_update(&self, update: impl Serialize) -> Result<u64> {
        Ok(self.pulse(Some(update)).await?.cursor)
    }

    /// Refuse a steer claimed by a stepped turn; its message becomes next-turn input.
    pub(crate) async fn refuse_step_steer(&self, steering: &Steering) -> Result<()> {
        ask(self.journal, self.run, self.id, || Dispatch::StepSteerRefused {
            run: self.run.into(),
            id: self.id.into(),
            operation: steering.operation.clone(),
            message: steering.message.clone(),
        })
        .await?;
        Ok(())
    }

    async fn pulse(&self, update: Option<impl Serialize>) -> Result<ControlBatch> {
        let update = update
            .as_ref()
            .map(crate::turn_facts::PulseUpdate::decode)
            .transpose()?;
        let reply = ask(self.journal, self.run, self.id, || Dispatch::Pulse {
            run: self.run.into(),
            id: self.id.into(),
            update: update.clone(),
        })
        .await?;
        let CommandReply::ControlBatch(batch) = reply else {
            anyhow::bail!("invalid_control_batch_receipt");
        };
        Ok(batch)
    }
}

pub async fn settle(
    journal: &Journal,
    run: &str,
    id: &str,
    outcome: AdapterOutcome,
) -> Result<CommandReply> {
    ask(journal, run, id, || Dispatch::Finish {
        run: run.into(),
        id: id.into(),
        outcome: outcome.clone(),
    })
    .await
    .with_context(|| format!("turn_settlement run={run} turn={id}"))
}

pub fn retryable_journal_error(error: &anyhow::Error) -> bool {
    error
        .downcast_ref::<EngineFault>()
        .is_some_and(|fault| fault.detail.code == FaultCode::JournalUnavailable && !fault.in_doubt)
}

async fn ask(
    journal: &Journal,
    run: &str,
    id: &str,
    action: impl Fn() -> Dispatch,
) -> Result<CommandReply> {
    // A refused attempt never entered the writer or received a SQLite lock.
    // Retain the one in-flight receipt on timeout, as implemented by call.
    let backoff_max = Duration::from_secs(2);
    let mut backoff = JOURNAL_RETRY;
    loop {
        match call(journal, action(), true).await {
            Err(error) if retryable_journal_error(&error) => {
                eprintln!("turn_journal_paused run={run} turn={id} {error:#}");
                time::sleep(backoff).await;
                backoff = (backoff * 2).min(backoff_max);
            }
            result => {
                return result;
            }
        }
    }
}
