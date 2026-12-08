//! Closed wake conditions and signal sources (SIDE_AGENTS_SPEC.md §2).
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

const MS_PER_MINUTE: i64 = 60_000;

/// The closed set of journal kinds `grade.recorded` observes: a paired experiment
/// grade and a hillclimb grade. The first is the source's primary kind.
pub(crate) const GRADE_KINDS: &[&str] = &[crate::surface::native::PAIRED_GRADE, HILLCLIMB_GRADE];

/// The journal kind of a hillclimb grade (written by `hillclimb`).
pub(crate) const HILLCLIMB_GRADE: &str = "hillclimb.grade.recorded";

/// When a wake fires.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Condition {
    /// Fire once driver-observed time reaches `at_ms`.
    Deadline { at_ms: i64 },
    /// Fire when a journal event committed after registration matches `source`.
    Signal { source: SignalSource },
}

/// The spec's closed set of signal sources.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "source", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum SignalSource {
    /// `turn.settled:<role>`
    TurnSettled { role: String },
    /// `job.finished`
    JobFinished,
    /// `job.failed`
    JobFailed,
    /// `grade.recorded`: every committed grade, paired or hillclimb ([`GRADE_KINDS`]).
    GradeRecorded,
    /// `source.registered`
    SourceRegistered,
    /// `panel.stale`
    PanelStale,
    /// `user.asked:<role>`
    UserAsked { role: String },
    /// `approval.pending` for more than `minutes`.
    ApprovalPending { minutes: u32 },
    /// `glyph:<stream>[/kind]` // lane:glyph
    Glyph { stream: String, kind: Option<crate::glyph_bridge::Kind> }, // lane:glyph
}

impl SignalSource {
    /// The journal event kind this source observes.
    pub(crate) const fn event_kind(&self) -> &'static str {
        match self {
            Self::TurnSettled { .. } => "turn.finished",
            Self::JobFinished => "job.finished",
            Self::JobFailed => "job.failed",
            Self::GradeRecorded => "experiment.paired_grade.recorded",
            Self::SourceRegistered => "source.registered",
            Self::PanelStale => "panel.stale",
            Self::UserAsked { .. } => "input.received",
            Self::ApprovalPending { .. } => "approval.requested",
            Self::Glyph { .. } => crate::glyph_bridge::EVENT_KIND, // lane:glyph
        }
    }

    /// Every journal kind this source observes; `event_kind()` is the first.
    pub(crate) fn event_kinds(&self) -> &'static [&'static str] {
        match self {
            Self::GradeRecorded => GRADE_KINDS,
            Self::TurnSettled { .. } => &["turn.finished"],
            Self::JobFinished => &["job.finished"],
            Self::JobFailed => &["job.failed"],
            Self::SourceRegistered => &["source.registered"],
            Self::PanelStale => &["panel.stale"],
            Self::UserAsked { .. } => &["input.received"],
            Self::ApprovalPending { .. } => &["approval.requested", crate::turn_steps::TOOL_APPROVAL_PENDING], // lane:evals4
            Self::Glyph { .. } => &[crate::glyph_bridge::EVENT_KIND], // lane:glyph
        }
    }

    /// A delay between the matching event and firing; `None` fires on match.
    pub(crate) fn delay_ms(&self) -> Option<i64> {
        match self {
            Self::ApprovalPending { minutes } => Some(i64::from(*minutes) * MS_PER_MINUTE),
            _ => None,
        }
    }

    /// Whether an event of `event_kind()` matches. `turn_role` is the role of the
    /// event's turn, when it has one.
    pub(crate) fn matches(&self, payload: &str, turn_role: Option<&str>) -> Result<bool> {
        Ok(match self {
            Self::TurnSettled { role } => turn_role == Some(role.as_str()),
            Self::UserAsked { role } => {
                let asked: AskedRole =
                    serde_json::from_str(payload).context("wake_signal_payload_invalid")?;
                asked.role.as_deref().or(asked.target.as_deref()).or(turn_role) == Some(role.as_str())
            }
            Self::Glyph { stream, kind } => crate::glyph_bridge::signal_matches(payload, stream, *kind)?, // lane:glyph
            Self::SourceRegistered => crate::surface::native::registration_wakes(payload)?, // lane:pbdigest
            Self::JobFinished
            | Self::JobFailed
            | Self::GradeRecorded
            | Self::PanelStale
            | Self::ApprovalPending { .. } => true,
        })
    }
}

impl Condition {
    pub(crate) fn encode(&self) -> Result<String> {
        serde_json::to_string(self).context("wake_condition_encode")
    }

    pub(crate) fn decode(raw: &str) -> Result<Self> {
        serde_json::from_str(raw).with_context(|| format!("wake_condition_invalid: {raw}"))
    }
}

/// The role a `user.asked` signal addresses, when it names one.
#[derive(serde::Deserialize)]
struct AskedRole {
    #[serde(default)]
    role: Option<String>,
    /// Owner input (`input.received`) names its addressee in `target`.
    #[serde(default)]
    target: Option<String>, // lane:manager2
}
