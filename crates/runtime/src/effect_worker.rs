//! Blocking effect I/O runs on worker threads, never on the journal writer. The writer
//! commits each transition and hands out one order per run at a time; the worker performs
//! only the external steps, asks the writer for any durable transition between them, and
//! returns its final observation as a new writer message.

use crate::effect_delivery::{self, Ack, Checkpoint, Finished};
use crate::journal_reply::CommandReply;
use crate::rex_custody::{Observation, delivery};
use anyhow::Result;
use rusqlite::Connection;

/// The writer's answer to an effect command.
pub(crate) enum Step {
    Settled(Box<CommandReply>),
    Perform(Order),
}

/// External work for one committed attempt. Holds no database handle.
pub(crate) enum Order {
    Rex(Box<delivery::Pending>),
    File(Box<effect_delivery::Pending>),
}

/// A worker's final observation, settled by the writer against the effect's current state.
pub(crate) enum Observed {
    Rex(Box<delivery::Pending>, Result<Observation>),
    File { run: String, finished: Result<Finished> },
}

impl Step {
    pub(crate) fn rex(step: delivery::Step) -> Self {
        match step {
            delivery::Step::Settled(receipt) => Self::Settled(Box::new(receipt.into())),
            delivery::Step::Observe(pending) => Self::Perform(Order::Rex(pending)),
        }
    }

    pub(crate) fn file(step: effect_delivery::Step) -> Self {
        match step {
            effect_delivery::Step::Settled(receipt) => Self::Settled(Box::new(receipt.into())),
            effect_delivery::Step::Perform(pending) => Self::Perform(Order::File(pending)),
        }
    }
}

impl Order {
    pub(crate) fn run(&self) -> &str {
        match self {
            Self::Rex(pending) => pending.run(),
            Self::File(pending) => pending.run(),
        }
    }

    /// Worker side: performs the external steps only. `commit` asks the writer to commit
    /// one fenced transition and waits for its answer.
    pub(crate) fn perform(self, commit: &mut dyn FnMut(Checkpoint) -> Result<Ack>) -> Observed {
        match self {
            Self::Rex(pending) => {
                let observed = pending.observe();
                Observed::Rex(pending, observed)
            }
            Self::File(pending) => Observed::File {
                run: pending.run().to_owned(),
                finished: pending.perform(commit),
            },
        }
    }

    /// Writer side, when no worker thread could start: settles without external I/O.
    pub(crate) fn refuse_unperformed(
        self,
        database: &mut Connection,
        cause: anyhow::Error,
        notify: &impl Fn(),
    ) -> Result<CommandReply> {
        match self {
            Self::Rex(pending) => {
                let settled = pending.refuse_unperformed(database, cause, notify)?;
                Ok(settled.into_receipt().into())
            }
            Self::File(pending) => Ok(pending
                .refuse_unperformed(database, cause, notify)?
                .into()),
        }
    }
}

impl Observed {
    pub(crate) fn run(&self) -> &str {
        match self {
            Self::Rex(pending, _) => pending.run(),
            Self::File { run, .. } => run,
        }
    }

    /// Writer side. A superseded observation commits nothing and answers with the
    /// effect's current receipt.
    pub(crate) fn settle(self, database: &mut Connection, notify: &impl Fn()) -> Result<CommandReply> {
        match self {
            Self::Rex(pending, observed) => {
                let settled = pending.settle(database, observed?, notify)?;
                Ok(settled.into_receipt().into())
            }
            Self::File { finished, .. } => Ok(finished?.settle(database)?.into()),
        }
    }
}

/// Startup recovery and in-process tests drive a step to settlement on the calling
/// thread, committing each checkpoint on the same connection.
pub(crate) fn settle_inline(
    database: &mut Connection,
    step: Step,
    notify: &impl Fn(),
) -> Result<CommandReply> {
    match step {
        Step::Settled(value) => Ok(*value),
        Step::Perform(order) => {
            let observed = order.perform(&mut |checkpoint| checkpoint.commit(database, notify));
            observed.settle(database, notify)
        }
    }
}
