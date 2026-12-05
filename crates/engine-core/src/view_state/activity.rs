//! Run-scoped grouping selectors. The native writer verifies their journal anchors.

use super::{GroupId, Refusal, RunId, ToolId, TurnId};
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;

const ROUTINE_TOOLS_MIN: usize = 2;
const ROUTINE_TOOLS_MAX: usize = 32;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ActivityGroup {
    Delegated {
        group_id: GroupId,
        run: RunId,
        turn: TurnId,
        tool_id: ToolId,
        include_descendants: bool,
        expanded: bool,
    },
    Routine {
        group_id: GroupId,
        run: RunId,
        turn: TurnId,
        tool_ids: Vec<ToolId>,
        expanded: bool,
    },
}

impl ActivityGroup {
    pub fn group_id(&self) -> &GroupId {
        match self {
            Self::Delegated { group_id, .. } | Self::Routine { group_id, .. } => group_id,
        }
    }

    pub fn run(&self) -> &RunId {
        match self {
            Self::Delegated { run, .. } | Self::Routine { run, .. } => run,
        }
    }

    pub fn turn(&self) -> &TurnId {
        match self {
            Self::Delegated { turn, .. } | Self::Routine { turn, .. } => turn,
        }
    }

    pub fn expanded(&self) -> bool {
        match *self {
            Self::Delegated { expanded, .. } | Self::Routine { expanded, .. } => expanded,
        }
    }

    pub(super) fn set_expanded(&mut self, expanded: bool) {
        match self {
            Self::Delegated {
                expanded: state, ..
            }
            | Self::Routine {
                expanded: state, ..
            } => {
                *state = expanded;
            }
        }
    }

    pub fn contains_tool(&self, tool: &ToolId) -> bool {
        match self {
            Self::Delegated { tool_id, .. } => tool_id == tool,
            Self::Routine { tool_ids, .. } => tool_ids.contains(tool),
        }
    }

    pub fn same_anchor(&self, other: &Self) -> bool {
        if self.run() != other.run() || self.turn() != other.turn() {
            return false;
        }
        match (self, other) {
            (Self::Delegated { tool_id, .. }, Self::Delegated { tool_id: other, .. }) => {
                tool_id == other
            }
            (
                Self::Routine { tool_ids, .. },
                Self::Routine {
                    tool_ids: other, ..
                },
            ) => tool_ids == other,
            _ => false,
        }
    }

    pub(super) fn add(self, groups: &mut Vec<Self>) -> Result<(), Refusal> {
        if let Self::Routine { tool_ids, .. } = &self {
            let count = tool_ids.len();
            if !(ROUTINE_TOOLS_MIN..=ROUTINE_TOOLS_MAX).contains(&count) {
                return Err(Refusal::RoutineToolCount {
                    min: ROUTINE_TOOLS_MIN,
                    max: ROUTINE_TOOLS_MAX,
                    actual: count,
                });
            }
            if tool_ids.iter().collect::<BTreeSet<_>>().len() != count {
                return Err(Refusal::GroupConflict);
            }
        }
        if groups.iter().any(|group| {
            if group.run() != self.run() {
                return false;
            }
            if group.group_id() == self.group_id() {
                return true;
            }
            if group.turn() != self.turn() {
                return false;
            }
            match &self {
                Self::Delegated { tool_id, .. } => group.contains_tool(tool_id),
                Self::Routine { tool_ids, .. } => {
                    tool_ids.iter().any(|tool| group.contains_tool(tool))
                }
            }
        }) {
            return Err(Refusal::GroupConflict);
        }
        groups.push(self);
        Ok(())
    }
}
