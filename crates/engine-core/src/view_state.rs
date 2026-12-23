//! Workspace view transitions. Callers supply grants and pending approval state.

use serde::{Deserialize, Serialize};

mod activity;
mod plan;
use crate::lifecycle::{ViewRevision, ViewRevisionChange};
pub use activity::ActivityGroup;
pub use plan::{ViewDecision, ViewMutation};
use std::collections::BTreeMap;
use std::collections::BTreeSet;

macro_rules! identifier {
    ($max:literal, $separators:literal; $($name:ident),+ $(,)?) => {$(
        #[derive(Clone, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
        #[serde(try_from = "String", into = "String")]
        pub struct $name(String);

        impl $name {
            pub fn as_str(&self) -> &str {
                &self.0
            }
        }

        impl TryFrom<String> for $name {
            type Error = &'static str;

            fn try_from(value: String) -> Result<Self, Self::Error> {
                if value.is_empty() || value.len() > $max
                    || !value.bytes().all(|byte| {
                        byte.is_ascii_alphanumeric() || $separators.contains(&byte)
                    })
                {
                    return Err("invalid surface identifier");
                }
                Ok(Self(value))
            }
        }

        impl From<$name> for String {
            fn from(id: $name) -> Self {
                id.0
            }
        }
    )+};
}

identifier!(96, b"_.-"; SourceId, ViewId, MountId, CursorName, ItemId, RendererId, RunId, TurnId, GroupId);
identifier!(256, b"_.-:"; ToolId);

const MAX_MOUNTS: usize = 32;
const MAX_PINS: usize = 32;
const MAX_ACTIVITY_GROUPS: usize = 16;
const MAX_CHANGES: usize = 32;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum Slot {
    #[serde(rename = "transcript.inline")]
    Inline,
    #[serde(rename = "composer.top")]
    ComposerTop,
    #[serde(rename = "right.top")]
    RightTop,
    #[serde(rename = "right.bottom")]
    RightBottom,
    #[serde(rename = "footer")]
    Footer,
    #[serde(rename = "rex.split[right]")]
    RexRight,
    #[serde(rename = "rex.split[below]")]
    RexBelow,
}

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Density {
    Compact,
    Standard,
    #[default]
    Full,
}

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "kebab-case")]
pub enum Tiling {
    #[default]
    Balanced,
    Compact,
    SubagentSwarm,
    HarborEval,
    HillclimbDashboard,
    RexDual,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CursorBinding {
    pub channel: CursorName,
}

/// A renderer reads these field names from the mounted source, never from another run.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EpisodeComparison {
    pub title: String,
    pub rows: Vec<String>,
    pub episode: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subject: Option<String>,
    pub fields: Vec<String>,
    #[serde(default)]
    pub references: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub order_by: Option<EpisodeOrder>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub paired: Option<PairedComparison>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EpisodeOrder {
    pub field: String,
    pub direction: OrderDirection,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PairedComparison {
    pub baseline: String,
    pub candidate: String,
    pub max_drop: MaxDrop,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unit: Option<String>,
}

/// Private storage ensures all instances are finite, making equality reflexive.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Serialize)]
#[serde(try_from = "f64")]
pub struct MaxDrop(f64);

impl Eq for MaxDrop {}

impl TryFrom<f64> for MaxDrop {
    type Error = &'static str;

    fn try_from(value: f64) -> Result<Self, Self::Error> {
        if value.is_finite() && value >= 0.0 {
            Ok(Self(value))
        } else {
            Err("max_drop must be finite and nonnegative")
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum OrderDirection { Ascending, Descending }

impl EpisodeComparison {
    pub fn valid(&self) -> bool {
        let label = |s: &str, max| !s.trim().is_empty() && s.len() <= max && !s.chars().any(char::is_control);
        label(&self.title, 96) && label(&self.episode, 64)
            && (1..=4).contains(&self.rows.len()) && (1..=3).contains(&self.fields.len())
            && self.subject.as_ref().is_none_or(|field| label(field, 64))
            && self.order_by.as_ref().is_none_or(|order| self.fields.contains(&order.field))
            && self.paired.as_ref().is_none_or(|pair| {
                pair.baseline != pair.candidate
                    && self.fields.contains(&pair.baseline)
                    && self.fields.contains(&pair.candidate)
                    && pair.unit.as_ref().is_none_or(|unit| label(unit, 32))
            })
            && self.references.len() <= 3
            && self.rows.iter().chain(&self.fields).chain(&self.references).all(|s| label(s, 64))
            && self.fields.iter().enumerate().all(|(index, s)| !self.fields[..index].contains(s))
    }
}

/// Paired evidence the owner asked to check before advancing a candidate.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PairedReviewChecks {
    pub positive_mean_gain: bool,
    pub preserve_achievement: ItemId,
    pub positive_ci_lower_bound: bool,
}

/// User-visible criterion attached to this run's source-view mount.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(try_from = "String")]
pub struct ReviewCriterion(String);

impl TryFrom<String> for ReviewCriterion {
    type Error = &'static str;

    fn try_from(value: String) -> Result<Self, Self::Error> {
        if value.trim().is_empty() || value.len() > 256 || value.chars().any(char::is_control) {
            return Err("review criterion must be a single line of 1–256 bytes");
        }
        Ok(Self(value))
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Mount {
    pub id: MountId,
    pub view_id: ViewId,
    pub source_id: SourceId,
    pub slot: Slot,
    #[serde(default)]
    pub density: Density,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub full_rows: Option<std::num::NonZeroU32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_criterion: Option<ReviewCriterion>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub review_checks: Option<PairedReviewChecks>,
    pub emits: Option<CursorBinding>,
    pub consumes: Option<CursorBinding>,
    /// The side-agent role whose `panel_update` mounted this panel; absent for owner mounts.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mounted_by: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub comparison: Option<EpisodeComparison>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Pin {
    pub run: RunId,
    pub turn: TurnId,
    pub tool_id: ToolId,
    pub source_id: SourceId,
    pub view_id: ViewId,
}

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Focus {
    #[default]
    Composer,
    Mount {
        mount: MountId,
    },
}

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Layout {
    pub tiling: Tiling,
    pub mounts: Vec<Mount>,
    pub cursors: BTreeMap<CursorName, ItemId>,
    pub focus: Focus,
    #[serde(default)]
    pub pins: Vec<Pin>,
    #[serde(default)]
    pub activity_groups: Vec<ActivityGroup>,
    // A renderer identifier is an intent for an attached host. It never executes a command.
    pub renderer: Option<RendererId>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "change", rename_all = "snake_case", deny_unknown_fields)]
pub enum Change {
    Mount {
        mount: Mount,
    },
    Unmount {
        id: MountId,
    },
    SetTiling {
        tiling: Tiling,
    },
    SelectCursor {
        channel: CursorName,
        key: ItemId,
    },
    Focus {
        target: Focus,
    },
    SetComposerVisibility {
        visible: bool,
    },
    SetApprovalVisibility {
        visible: bool,
    },
    GroupActivity {
        group_id: GroupId,
        turn: TurnId,
        tool_id: ToolId,
        #[serde(default = "default_true")]
        include_descendants: bool,
    },
    GroupTools {
        group_id: GroupId,
        turn: TurnId,
        tool_ids: Vec<ToolId>,
    },
    UngroupActivity {
        group_id: GroupId,
    },
    SetActivityExpanded {
        group_id: GroupId,
        expanded: bool,
    },
}

fn default_true() -> bool {
    true
}

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub enum Grant {
    Observe,
    Arrange,
    Author,
    HotSwap,
    Owner,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(
    tag = "action",
    content = "args",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub enum Manage {
    Observe {},
    Preview {
        expected_revision: i64,
        changes: Vec<Change>,
    },
    Apply {
        expected_revision: i64,
        changes: Vec<Change>,
    },
    Undo {
        expected_revision: i64,
    },
    Author {
        expected_revision: i64,
        layout: Layout,
    },
    HotSwap {
        expected_revision: i64,
        renderer: RendererId,
    },
}

impl Manage {
    #[must_use]
    pub fn is_read(&self) -> bool {
        matches!(self, Self::Observe {} | Self::Preview { .. })
    }

    #[must_use]
    pub fn is_undo(&self) -> bool {
        matches!(self, Self::Undo { .. })
    }

    pub fn grant(&self) -> Grant {
        match self {
            Self::Observe {} => Grant::Observe,
            Self::Preview { changes, .. } | Self::Apply { changes, .. } => change_grant(changes),
            Self::Undo { .. } => Grant::Arrange,
            Self::Author { .. } => Grant::Author,
            Self::HotSwap { .. } => Grant::HotSwap,
        }
    }

    fn expected_revision(&self) -> Option<i64> {
        match *self {
            Self::Observe {} => None,
            Self::Preview {
                expected_revision, ..
            }
            | Self::Apply {
                expected_revision, ..
            }
            | Self::Undo { expected_revision }
            | Self::Author {
                expected_revision, ..
            }
            | Self::HotSwap {
                expected_revision, ..
            } => Some(expected_revision),
        }
    }
}

#[derive(Clone, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
pub struct ViewState {
    pub revision: i64,
    pub layout: Layout,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, thiserror::Error)]
pub enum Refusal {
    #[error("view grant {required:?} required, actual {actual:?}")]
    Grant { required: Grant, actual: Grant },
    #[error("view revision {current} conflicts with {expected}")]
    Revision { current: i64, expected: i64 },
    #[error("view revisions exhausted")]
    Exhausted,
    #[error("no view state to undo")]
    UndoEmpty,
    #[error("view state lifecycle transition is invalid")]
    Lifecycle,
    #[error("composer must remain visible")]
    ComposerHidden,
    #[error("approvals must remain visible")]
    ApprovalHidden,
    #[error("approval owns focus")]
    ApprovalFocus,
    #[error("focused mount does not exist")]
    MissingFocus,
    #[error("mount does not exist")]
    MissingMount,
    #[error("invalid episode comparison on mount")]
    InvalidComparison,
    #[error("layout has duplicate mount IDs")]
    DuplicateMount,
    #[error("layout has duplicate tool pins")]
    DuplicatePin,
    #[error("activity group does not exist in this run")]
    UnknownGroup,
    #[error("activity group identity or delegation anchor is already in use")]
    GroupConflict,
    #[error("activity groups may only be edited through group operations")]
    GroupEditRequired,
    #[error("routine tool group needs {min}–{max} tools, actual {actual}")]
    RoutineToolCount {
        min: usize,
        max: usize,
        actual: usize,
    },
    #[error("cursor channel is not declared by an emitting mount")]
    UnknownCursor,
    #[error("layout limit {limit}, actual {actual}")]
    Limit { limit: usize, actual: usize },
}

impl ViewState {
    pub fn decide(
        &self,
        operation: &Manage,
        grant: Grant,
        run: &RunId,
        approval_pending: bool,
        undo: Option<&Layout>,
    ) -> Result<Self, Refusal> {
        match self.prepare(operation, grant, run, approval_pending, undo)? {
            ViewDecision::Observe(layout) | ViewDecision::Preview(layout) => Ok(layout),
            ViewDecision::Mutation(mutation) => mutation.commit(),
        }
    }

    pub fn prepare(
        &self,
        operation: &Manage,
        grant: Grant,
        run: &RunId,
        approval_pending: bool,
        undo: Option<&Layout>,
    ) -> Result<ViewDecision, Refusal> {
        let action = match (operation, operation.expected_revision()) {
            (_, None) => ViewRevisionChange::Observe,
            (Manage::Preview { .. }, Some(expected)) => ViewRevisionChange::Preview { expected },
            (Manage::Undo { .. }, Some(expected)) => ViewRevisionChange::StageUndo {
                expected,
                available: undo.is_some(),
            },
            (_, Some(expected)) => ViewRevisionChange::StageWrite { expected },
        };
        with_staged_revision(self.revision, grant, operation.grant(), action, |staged| {
            self.prepare_staged(operation, grant, run, approval_pending, undo, staged)
        })
    }

    fn prepare_staged(
        &self,
        operation: &Manage,
        grant: Grant,
        run: &RunId,
        approval_pending: bool,
        undo: Option<&Layout>,
        staged: ViewRevision,
    ) -> Result<ViewDecision, Refusal> {
        if matches!(staged, ViewRevision::Committed { .. }) {
            return Ok(ViewDecision::Observe(self.clone()));
        }
        let revision = staged.next_revision()?;
        let mut layout = self.layout.clone();
        match operation {
            Manage::Observe {} => unreachable!("observe has no revision"),
            Manage::Preview { changes, .. } | Manage::Apply { changes, .. } => {
                apply_guarded_changes(changes, approval_pending, |change| {
                    layout.change(change, run)
                })?;
            }
            Manage::Undo { .. } => {
                layout = undo.ok_or(Refusal::UndoEmpty)?.clone();
                if grant != Grant::Owner
                    && layout
                        .activity_groups
                        .iter()
                        .filter(|group| group.run() != run)
                        .ne(self
                            .layout
                            .activity_groups
                            .iter()
                            .filter(|group| group.run() != run))
                {
                    return Err(Refusal::UnknownGroup);
                }
                // An arrange grant cannot undo an authoring or renderer grant.
                if layout.pins != self.layout.pins && grant < Grant::Author {
                    return Err(Refusal::Grant {
                        required: Grant::Author,
                        actual: grant,
                    });
                }
                if layout.renderer != self.layout.renderer && grant < Grant::HotSwap {
                    return Err(Refusal::Grant {
                        required: Grant::HotSwap,
                        actual: grant,
                    });
                }
            }
            Manage::Author {
                layout: authored, ..
            } => {
                layout = authored.clone();
                if layout.activity_groups != self.layout.activity_groups {
                    return Err(Refusal::GroupEditRequired);
                }
                if layout.renderer != self.layout.renderer {
                    return Err(Refusal::Grant {
                        required: Grant::HotSwap,
                        actual: Grant::Author,
                    });
                }
            }
            Manage::HotSwap { renderer, .. } => layout.renderer = Some(renderer.clone()),
        }
        if grant != Grant::Owner
            && self
                .layout
                .activity_groups
                .iter()
                .filter(|group| group.expanded())
                .ne(layout
                    .activity_groups
                    .iter()
                    .filter(|group| group.expanded()))
        {
            return Err(Refusal::Grant {
                required: Grant::Owner,
                actual: grant,
            });
        }
        if approval_pending && layout.focus != self.layout.focus {
            return Err(Refusal::ApprovalFocus);
        }
        layout.validate()?;
        let candidate = Self { revision, layout };
        if matches!(staged, ViewRevision::Preview { .. }) {
            staged.advance(ViewRevisionChange::DiscardPreview)?;
            return Ok(ViewDecision::Preview(candidate));
        }
        Ok(ViewDecision::Mutation(ViewMutation::new(
            staged, candidate,
        )?))
    }
}

fn change_grant(changes: &[Change]) -> Grant {
    if changes
        .iter()
        .any(|change| matches!(change, Change::SetActivityExpanded { .. }))
    {
        Grant::Owner
    } else {
        Grant::Arrange
    }
}

fn with_staged_revision<T>(
    current: i64,
    grant: Grant,
    required: Grant,
    action: ViewRevisionChange,
    prepare: impl FnOnce(ViewRevision) -> Result<T, Refusal>,
) -> Result<T, Refusal> {
    if grant < required {
        return Err(Refusal::Grant {
            required,
            actual: grant,
        });
    }
    let staged = ViewRevision::Committed { revision: current }.advance(action)?;
    prepare(staged)
}

fn apply_guarded_changes(
    changes: &[Change],
    approval_pending: bool,
    mut apply: impl FnMut(&Change) -> Result<(), Refusal>,
) -> Result<(), Refusal> {
    bound(changes.len(), MAX_CHANGES)?;
    for change in changes {
        match change {
            Change::Focus { .. } if approval_pending => return Err(Refusal::ApprovalFocus),
            Change::SetComposerVisibility { visible: false } => {
                return Err(Refusal::ComposerHidden);
            }
            Change::SetApprovalVisibility { visible: false } => {
                return Err(Refusal::ApprovalHidden);
            }
            _ => (),
        }
        apply(change)?;
    }
    Ok(())
}

impl Layout {
    fn change(&mut self, change: &Change, run: &RunId) -> Result<(), Refusal> {
        match change {
            Change::Mount { mount } => {
                if let Some(current) = self
                    .mounts
                    .iter_mut()
                    .find(|current| current.id == mount.id)
                {
                    *current = mount.clone();
                } else {
                    self.mounts.push(mount.clone());
                }
            }
            Change::Unmount { id } => {
                let position = self
                    .mounts
                    .iter()
                    .position(|mount| &mount.id == id)
                    .ok_or(Refusal::MissingMount)?;
                self.mounts.remove(position);
                if matches!(&self.focus, Focus::Mount { mount } if mount == id) {
                    self.focus = Focus::Composer;
                }
            }
            Change::SetTiling { tiling } => self.tiling = *tiling,
            Change::SelectCursor { channel, key } => {
                self.cursors.insert(channel.clone(), key.clone());
            }
            Change::Focus { target } => self.focus = target.clone(),
            Change::GroupActivity {
                group_id,
                turn,
                tool_id,
                include_descendants,
            } => {
                ActivityGroup::Delegated {
                    group_id: group_id.clone(),
                    run: run.clone(),
                    turn: turn.clone(),
                    tool_id: tool_id.clone(),
                    include_descendants: *include_descendants,
                    expanded: false,
                }
                .add(&mut self.activity_groups)?;
            }
            Change::GroupTools {
                group_id,
                turn,
                tool_ids,
            } => {
                ActivityGroup::Routine {
                    group_id: group_id.clone(),
                    run: run.clone(),
                    turn: turn.clone(),
                    tool_ids: tool_ids.clone(),
                    expanded: false,
                }
                .add(&mut self.activity_groups)?;
            }
            Change::UngroupActivity { group_id } => {
                let index = self
                    .activity_groups
                    .iter()
                    .position(|group| group.run() == run && group.group_id() == group_id)
                    .ok_or(Refusal::UnknownGroup)?;
                self.activity_groups.remove(index);
            }
            Change::SetActivityExpanded { group_id, expanded } => {
                let group = self
                    .activity_groups
                    .iter_mut()
                    .find(|group| group.run() == run && group.group_id() == group_id)
                    .ok_or(Refusal::UnknownGroup)?;
                group.set_expanded(*expanded);
            }
            Change::SetComposerVisibility { .. } | Change::SetApprovalVisibility { .. } => {}
        }
        if matches!(change, Change::Mount { .. } | Change::Unmount { .. }) {
            let declared: BTreeSet<_> = self
                .mounts
                .iter()
                .filter_map(|mount| mount.emits.as_ref().map(|binding| &binding.channel))
                .collect();
            self.cursors.retain(|channel, _| declared.contains(channel));
        }
        Ok(())
    }

    fn validate(&self) -> Result<(), Refusal> {
        bound(self.mounts.len(), MAX_MOUNTS)?;
        bound(self.pins.len(), MAX_PINS)?;
        bound(self.activity_groups.len(), MAX_ACTIVITY_GROUPS)?;
        if self.mounts.iter().any(|m| m.comparison.as_ref().is_some_and(|spec| !spec.valid())) {
            return Err(Refusal::InvalidComparison);
        }
        let mounts: BTreeSet<_> = self.mounts.iter().map(|mount| &mount.id).collect();
        if mounts.len() != self.mounts.len() {
            return Err(Refusal::DuplicateMount);
        }
        let pins: BTreeSet<_> = self
            .pins
            .iter()
            .map(|pin| (&pin.run, &pin.turn, &pin.tool_id))
            .collect();
        if pins.len() != self.pins.len() {
            return Err(Refusal::DuplicatePin);
        }
        if let Focus::Mount { mount } = &self.focus
            && !mounts.contains(mount)
        {
            return Err(Refusal::MissingFocus);
        }
        let declared: BTreeSet<_> = self
            .mounts
            .iter()
            .filter_map(|mount| mount.emits.as_ref().map(|binding| &binding.channel))
            .collect();
        if self.cursors.keys().any(|name| !declared.contains(name)) {
            return Err(Refusal::UnknownCursor);
        }
        Ok(())
    }
}

fn bound(actual: usize, limit: usize) -> Result<(), Refusal> {
    if actual > limit {
        return Err(Refusal::Limit { limit, actual });
    }
    Ok(())
}

#[cfg(kani)]
mod proofs;
#[cfg(test)]
mod tests;

#[cfg(test)]
impl RunId {
    fn fixture() -> Self {
        Self("test-run".into())
    }
}
