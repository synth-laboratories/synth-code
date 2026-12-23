//! External authorities invoked by the shell after the relevant facts commit.

use crate::decision::Fact;
use crate::lifecycle::{AdapterId, EntityId, OperationId, Timestamp, TurnOutcome, UpstreamRefusal};
use std::error::Error;

pub const BATCH_LIMIT: usize = 1_024;
pub const PAGE_LIMIT: usize = 1_024;
pub const SEQUENCE_LIMIT: u64 = i64::MAX as u64;

pub type Seq = u64;

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Record {
    pub seq: Seq,
    pub fact: Fact,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct AppendReceipt {
    pub first: Seq,
    pub last: Seq,
}

#[derive(Debug, thiserror::Error)]
pub enum StoreError {
    #[error("append expected head {expected} but found {actual}")]
    Conflict { expected: Seq, actual: Seq },
    #[error("append contains {actual} facts; expected between 1 and {maximum}")]
    BatchLimit { actual: usize, maximum: usize },
    #[error("read requested {actual} facts; expected between 1 and {maximum}")]
    PageLimit { actual: usize, maximum: usize },
    #[error("sequence {actual} exceeds {maximum}")]
    SequenceLimit { actual: Seq, maximum: Seq },
    #[error("journal commit is in doubt for {run:?}, range {receipt:?}")]
    CommitInDoubt {
        run: EntityId,
        receipt: AppendReceipt,
        #[source]
        source: Box<dyn Error + Send + Sync>,
    },
    #[error("store operation {operation} failed")]
    Backend {
        operation: &'static str,
        #[source]
        source: Box<dyn Error + Send + Sync>,
    },
}

/// One contiguous sequence per run. Append validates the expected head and commits the
/// full batch atomically. A caller with an uncertain receipt rereads before retrying.
pub trait Store {
    fn append(
        &mut self,
        run: &EntityId,
        expected_head: Seq,
        facts: &[Fact],
    ) -> Result<AppendReceipt, StoreError>;

    fn read_after(
        &self,
        run: &EntityId,
        after: Seq,
        limit: usize,
    ) -> Result<Vec<Record>, StoreError>;
}

pub trait Clock {
    fn now(&self) -> Timestamp;
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum AdapterCommand {
    Start { turn: EntityId, context: EntityId },
    Stop { turn: EntityId },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum AdapterFrame {
    Finished {
        turn: EntityId,
        outcome: TurnOutcome,
    },
    ToolOpened {
        turn: EntityId,
        tool: EntityId,
    },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum OperationStatus {
    Pending,
    Succeeded,
    Refused { fault: UpstreamRefusal },
    DefinitelyAbsent,
}

pub trait Adapter {
    type Error: Error + Send + Sync + 'static;

    fn send(&mut self, adapter: &AdapterId, command: AdapterCommand) -> Result<(), Self::Error>;

    fn dispatch(&mut self, operation: &OperationId, effect: &EntityId) -> Result<(), Self::Error>;

    fn lookup(&mut self, operation: &OperationId) -> Result<OperationStatus, Self::Error>;
}

pub trait Spawner {
    type Error: Error + Send + Sync + 'static;

    fn spawn(&mut self, turn: &EntityId) -> Result<AdapterId, Self::Error>;

    fn kill(&mut self, adapter: &AdapterId) -> Result<(), Self::Error>;
}

pub fn validate_append(head: Seq, count: usize) -> Result<AppendReceipt, StoreError> {
    if !(1..=BATCH_LIMIT).contains(&count) {
        return Err(StoreError::BatchLimit {
            actual: count,
            maximum: BATCH_LIMIT,
        });
    }
    validate_sequence(head)?;
    let last = head + count as u64;
    validate_sequence(last)?;
    Ok(AppendReceipt {
        first: head + 1,
        last,
    })
}

pub fn validate_read(after: Seq, limit: usize) -> Result<(), StoreError> {
    if !(1..=PAGE_LIMIT).contains(&limit) {
        return Err(StoreError::PageLimit {
            actual: limit,
            maximum: PAGE_LIMIT,
        });
    }
    validate_sequence(after)
}

fn validate_sequence(actual: Seq) -> Result<(), StoreError> {
    if actual > SEQUENCE_LIMIT {
        return Err(StoreError::SequenceLimit {
            actual,
            maximum: SEQUENCE_LIMIT,
        });
    }
    Ok(())
}
