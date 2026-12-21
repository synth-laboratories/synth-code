//! Closed wake conditions and signal sources (SIDE_AGENTS_SPEC.md §2).
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

const MS_PER_MINUTE: i64 = 60_000;

/// The closed set of journal kinds `grade.recorded` observes: a paired experiment
/// grade, a hillclimb grade, and a recorded command measurement.
pub(crate) const GRADE_KINDS: &[&str] = &[
    crate::surface::native::PAIRED_GRADE,
    HILLCLIMB_GRADE,
    crate::surface::native::MEASUREMENT_GRADE,
];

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
    /// A registered launch with a matching monitor template on the subscribing role.
    MonitorableSource,
    PairedEvidence,
    PairedException,
    /// `panel.stale`
    PanelStale,
    /// `user.asked:<role>`
    UserAsked { role: String },
    /// `approval.pending` for more than `minutes`.
    ApprovalPending { minutes: u32 },
    /// `glyph.source.registered`
    GlyphSourceRegistered,
    /// `glyph:<stream>[/kind]` // lane:glyph
    Glyph { stream: String, kind: Option<crate::glyph_bridge::Kind> }, // lane:glyph
    /// `mcp:<server>[/<kind>|/event:<event_name>|/<event_name>]`
    McpEvent {
        server: String,
        kind: Option<crate::mcp_bridge::events::McpEventKind>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        event_name: Option<String>,
    },
}

impl SignalSource {
    /// The journal event kind this source observes.
    pub(crate) const fn event_kind(&self) -> &'static str {
        match self {
            Self::TurnSettled { .. } => "turn.finished",
            Self::JobFinished => "job.finished",
            Self::JobFailed => "job.failed",
            Self::GradeRecorded => "experiment.paired_grade.recorded",
            Self::SourceRegistered | Self::MonitorableSource => "source.registered",
            Self::PairedEvidence | Self::PairedException => "glyph.paired_evidence",
            Self::PanelStale => "panel.stale",
            Self::UserAsked { .. } => "input.received",
            Self::ApprovalPending { .. } => "approval.requested",
            Self::GlyphSourceRegistered => crate::glyph_bridge::REGISTERED_KIND,
            Self::Glyph { .. } => crate::glyph_bridge::EVENT_KIND, // lane:glyph
            Self::McpEvent { .. } => crate::mcp_bridge::events::EVENT_KIND,
        }
    }

    /// Every journal kind this source observes; `event_kind()` is the first.
    pub(crate) fn event_kinds(&self) -> &'static [&'static str] {
        match self {
            Self::GradeRecorded => GRADE_KINDS,
            Self::TurnSettled { .. } => &["turn.finished"],
            // Approved evaluations settle as native facts. Match their original
            // sequence rather than creating a second completion or failure event.
            Self::JobFinished => &["job.finished", crate::surface::native::WORKSPACE_EVALUATION],
            Self::JobFailed => &["job.failed", crate::surface::native::WORKSPACE_EVALUATION_FAILED],
            Self::SourceRegistered | Self::MonitorableSource => &["source.registered"],
            Self::PairedEvidence | Self::PairedException => &["glyph.paired_evidence"],
            Self::PanelStale => &["panel.stale"],
            Self::UserAsked { .. } => &["input.received"],
            Self::ApprovalPending { .. } => &["approval.requested", crate::turn_steps::TOOL_APPROVAL_PENDING], // lane:evals4
            Self::GlyphSourceRegistered => &[crate::glyph_bridge::REGISTERED_KIND],
            Self::Glyph { .. } => &[crate::glyph_bridge::EVENT_KIND], // lane:glyph
            Self::McpEvent { .. } => &[crate::mcp_bridge::events::EVENT_KIND],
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
            Self::McpEvent { server, kind, event_name } => {
                crate::mcp_bridge::events::signal_matches(payload, server, *kind, event_name.as_deref())?
            }
            Self::SourceRegistered | Self::MonitorableSource => crate::surface::native::registration_wakes(payload)?, // lane:pbdigest
            Self::PairedException => {
                #[derive(Deserialize)]
                struct Paired {
                    #[serde(default)] improvement_preserves_all: bool,
                    #[serde(default)] owner_check_unresolved: bool,
                    #[serde(default)] owner_checks_applied: bool,
                }
                let evidence = serde_json::from_str::<Paired>(payload)?;
                evidence.owner_check_unresolved || (!evidence.owner_checks_applied && !evidence.improvement_preserves_all)
            }
            Self::JobFinished
            | Self::JobFailed
            | Self::GradeRecorded
            | Self::PairedEvidence
            | Self::GlyphSourceRegistered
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
