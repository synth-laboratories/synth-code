//! One workspace view operation. Preview custody cannot authorize a write.
use super::{EntityKind, LifecycleError, confirm_destination, transition};

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ViewRevision {
    Committed { revision: i64 },
    Preview { base: i64 },
    Writing { base: i64 },
    Undoing { base: i64 },
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ViewRevisionChange {
    Observe,
    Preview { expected: i64 },
    DiscardPreview,
    StageWrite { expected: i64 },
    CommitWrite,
    StageUndo { expected: i64, available: bool },
    CommitUndo,
}

#[derive(Clone, Debug, Eq, PartialEq, thiserror::Error)]
pub enum ViewRevisionError {
    #[error(transparent)]
    Lifecycle(#[from] LifecycleError),
    #[error("view revision {current} conflicts with {expected}")]
    Conflict { current: i64, expected: i64 },
    #[error("view revisions exhausted")]
    Exhausted,
    #[error("no view state to undo")]
    UndoEmpty,
}

impl ViewRevision {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Committed { .. } => "committed",
            Self::Preview { .. } => "preview",
            Self::Writing { .. } => "writing",
            Self::Undoing { .. } => "undoing",
        }
    }

    pub const fn base_revision(&self) -> i64 {
        match *self {
            Self::Committed { revision } => revision,
            Self::Preview { base } | Self::Writing { base } | Self::Undoing { base } => base,
        }
    }

    pub fn next_revision(&self) -> Result<i64, ViewRevisionError> {
        self.base_revision()
            .checked_add(1)
            .ok_or(ViewRevisionError::Exhausted)
    }

    pub fn advance(&self, change: ViewRevisionChange) -> Result<Self, ViewRevisionError> {
        use ViewRevisionChange as Change;
        let current = self.base_revision();
        let action = change.name();
        transition(EntityKind::ViewState, self.phase(), action).map_err(LifecycleError::from)?;
        if let Some(expected) = change.expected() {
            if expected != current {
                return Err(ViewRevisionError::Conflict { current, expected });
            }
            self.next_revision()?;
        }

        let next = match change {
            Change::Observe | Change::DiscardPreview => Self::Committed { revision: current },
            Change::Preview { .. } => Self::Preview { base: current },
            Change::StageWrite { .. } => Self::Writing { base: current },
            Change::StageUndo {
                available: false, ..
            } => return Err(ViewRevisionError::UndoEmpty),
            Change::StageUndo {
                available: true, ..
            } => Self::Undoing { base: current },
            Change::CommitWrite | Change::CommitUndo => Self::Committed {
                revision: self.next_revision()?,
            },
        };
        Ok(confirm_destination(
            EntityKind::ViewState,
            self.phase(),
            action,
            next,
            Self::phase,
        )?)
    }
}

impl ViewRevisionChange {
    pub const fn name(self) -> &'static str {
        match self {
            Self::Observe => "observe",
            Self::Preview { .. } => "preview",
            Self::DiscardPreview => "discard_preview",
            Self::StageWrite { .. } => "stage_write",
            Self::CommitWrite => "commit_write",
            Self::StageUndo { .. } => "stage_undo",
            Self::CommitUndo => "commit_undo",
        }
    }

    const fn expected(self) -> Option<i64> {
        match self {
            Self::Preview { expected }
            | Self::StageWrite { expected }
            | Self::StageUndo { expected, .. } => Some(expected),
            _ => None,
        }
    }
}
