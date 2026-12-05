//! Custody for one validated view decision.
use super::{Refusal, ViewState};
use crate::lifecycle::{ViewRevision, ViewRevisionChange, ViewRevisionError};

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ViewDecision {
    Observe(ViewState),
    Preview(ViewState),
    Mutation(ViewMutation),
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ViewMutation {
    revision: ViewRevision,
    candidate: ViewState,
}

impl ViewMutation {
    pub(super) fn new(revision: ViewRevision, candidate: ViewState) -> Result<Self, Refusal> {
        if !matches!(
            revision,
            ViewRevision::Writing { .. } | ViewRevision::Undoing { .. }
        ) || revision.next_revision()? != candidate.revision
        {
            return Err(Refusal::Lifecycle);
        }
        Ok(Self {
            revision,
            candidate,
        })
    }

    pub const fn candidate(&self) -> &ViewState {
        &self.candidate
    }

    pub fn commit(self) -> Result<ViewState, Refusal> {
        let change = match self.revision {
            ViewRevision::Writing { .. } => ViewRevisionChange::CommitWrite,
            ViewRevision::Undoing { .. } => ViewRevisionChange::CommitUndo,
            _ => return Err(Refusal::Lifecycle),
        };
        let committed = self.revision.advance(change)?;
        if committed.base_revision() != self.candidate.revision {
            return Err(Refusal::Lifecycle);
        }
        Ok(self.candidate)
    }
}

impl From<ViewRevisionError> for Refusal {
    fn from(error: ViewRevisionError) -> Self {
        match error {
            ViewRevisionError::Conflict { current, expected } => {
                Self::Revision { current, expected }
            }
            ViewRevisionError::Exhausted => Self::Exhausted,
            ViewRevisionError::UndoEmpty => Self::UndoEmpty,
            ViewRevisionError::Lifecycle(_) => Self::Lifecycle,
        }
    }
}
