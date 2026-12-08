//! The typed monitor. Every enum is closed; conditions are a small typed language
//! with no arbitrary code (spec §2.1).
use engine_core::limits::{MONITOR_NAME_CHARS_MAX, MONITOR_OBSERVATION_FIELDS_MAX};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// What a monitor watches. `Probe` runs a read-only command and needs user approval.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Source {
    Panel { id: String },
    Glyph { stream: String },
    Job { id: String },
    Hillclimb { run: String },
    Journal { kind: String },
    File { glob: String },
    Probe { command: String },
}

impl Source {
    pub(crate) fn needs_approval(&self) -> bool {
        matches!(self, Self::Probe { .. })
    }

    /// Sources that can only be read by polling; only these (and `stale`) may use `interval`.
    fn polled(&self) -> bool {
        matches!(self, Self::Probe { .. } | Self::File { .. })
    }

    fn name(&self) -> &str {
        match self {
            Self::Panel { id } | Self::Job { id } => id,
            Self::Glyph { stream } => stream,
            Self::Hillclimb { run } => run,
            Self::Journal { kind } => kind,
            Self::File { glob } => glob,
            Self::Probe { command } => command,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Comparison {
    Gt,
    Ge,
    Lt,
    Le,
}

impl Comparison {
    pub(crate) fn holds(self, left: f64, right: f64) -> bool {
        match self {
            Self::Gt => left > right,
            Self::Ge => left >= right,
            Self::Lt => left < right,
            Self::Le => left <= right,
        }
    }
}

/// Which way is better for `new_best` and `regressed`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Better {
    Higher,
    Lower,
}

impl Better {
    pub(crate) fn improves(self, candidate: f64, best: f64) -> bool {
        match self {
            Self::Higher => candidate > best,
            Self::Lower => candidate < best,
        }
    }

    /// How far `value` sits behind `best` (non-negative when worse).
    pub(crate) fn shortfall(self, value: f64, best: f64) -> f64 {
        match self {
            Self::Higher => best - value,
            Self::Lower => value - best,
        }
    }
}

/// The closed condition language. Each kind reads at most one field or count.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Condition {
    Changed {},
    Stale { after_ms: u64 },
    Threshold { field: String, op: Comparison, value: f64 },
    NewBest { field: String, better: Better },
    Regressed { field: String, better: Better, by: f64 },
    /// Per-second rate of `field` outside the closed range `[low, high]`.
    Rate { field: String, low: f64, high: f64 },
    Count { kind: String, at_least: u64 },
    ShapeChanged {},
    Finished {},
    Failed {},
}

impl Condition {
    /// Edge conditions describe a transition between two observations; once seen they
    /// stay pending through debounce. Level conditions must hold continuously.
    pub(crate) fn is_edge(&self) -> bool {
        matches!(self, Self::Changed {} | Self::NewBest { .. } | Self::Regressed { .. } | Self::ShapeChanged {})
    }

    fn numbers(&self) -> Vec<f64> {
        match self {
            Self::Threshold { value, .. } => vec![*value],
            Self::Regressed { by, .. } => vec![*by],
            Self::Rate { low, high, .. } => vec![*low, *high],
            _ => Vec::new(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Every {
    OnCommit,
    Interval { ms: u64 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Expires {
    RunEnd,
    At { at_ms: u64 },
    AfterFire,
}

/// Whether a monitor outlives its run.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Retention {
    RunScoped,
    Pinned,
}

/// What firing does besides waking the owner.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Badge {
    None,
    Panel { id: String },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct OnFire {
    pub(crate) badge: Badge,
}

/// The agent-authored part of a monitor (what `monitor_create` accepts).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct MonitorSpec {
    pub(crate) source: Source,
    pub(crate) condition: Condition,
    pub(crate) every: Every,
    pub(crate) debounce_ms: u64,
    pub(crate) cooldown_ms: u64,
    pub(crate) on_fire: OnFire,
    pub(crate) expires: Expires,
    pub(crate) retention: Retention,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct Monitor {
    pub(crate) id: String,
    pub(crate) owner_role: String,
    #[serde(flatten)]
    pub(crate) spec: MonitorSpec,
}

/// Why a spec is not a valid monitor.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum SpecInvalid {
    /// `interval` is only for probe/file sources and `stale` conditions.
    IntervalNotAllowed,
    IntervalZero,
    NameEmpty,
    NameTooLong { max: usize },
    NumberNotFinite,
    RateRangeInverted,
}

impl MonitorSpec {
    pub(crate) fn validate(&self) -> Result<(), SpecInvalid> {
        let name = self.source.name();
        if name.is_empty() {
            return Err(SpecInvalid::NameEmpty);
        }
        if name.chars().count() > MONITOR_NAME_CHARS_MAX {
            return Err(SpecInvalid::NameTooLong { max: MONITOR_NAME_CHARS_MAX });
        }
        if self.condition.numbers().iter().any(|n| !n.is_finite()) {
            return Err(SpecInvalid::NumberNotFinite);
        }
        if let Condition::Rate { low, high, .. } = self.condition
            && low > high
        {
            return Err(SpecInvalid::RateRangeInverted);
        }
        if let Every::Interval { ms } = self.every {
            if ms == 0 {
                return Err(SpecInvalid::IntervalZero);
            }
            let stale = matches!(self.condition, Condition::Stale { .. });
            if !self.source.polled() && !stale {
                return Err(SpecInvalid::IntervalNotAllowed);
            }
        }
        Ok(())
    }
}

/// Lifecycle status a source reports (jobs, hillclimb runs, probes).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SourceStatus {
    Unknown,
    Running,
    Finished,
    Failed,
}

/// One bounded reading of a source, produced by the ticker's [`super::Observe`].
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct Observation {
    /// Content digest; `changed` compares consecutive digests.
    pub(crate) digest: String,
    /// When the source last changed, for `stale`.
    pub(crate) changed_at_ms: u64,
    pub(crate) fields: BTreeMap<String, f64>,
    pub(crate) counts: BTreeMap<String, u64>,
    /// Structural signature (e.g. column names), for `shape_changed`.
    pub(crate) shape: String,
    pub(crate) status: SourceStatus,
}

/// Why an observation cannot be evaluated (the per-evaluation bound).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum ObservationRefused {
    TooManyEntries { max: usize },
    /// The ticker has no reader for this source kind yet (glyph, hillclimb, file, probe).
    SourceNotObservable { source: &'static str },
    FieldNotFinite { field: String },
}

impl Observation {
    /// Checks the per-evaluation bound: at most `MONITOR_OBSERVATION_FIELDS_MAX` fields
    /// plus counts, all finite.
    pub(crate) fn check(&self) -> Result<(), ObservationRefused> {
        if self.fields.len() + self.counts.len() > MONITOR_OBSERVATION_FIELDS_MAX {
            return Err(ObservationRefused::TooManyEntries { max: MONITOR_OBSERVATION_FIELDS_MAX });
        }
        if let Some((field, _)) = self.fields.iter().find(|(_, v)| !v.is_finite()) {
            return Err(ObservationRefused::FieldNotFinite { field: field.clone() });
        }
        Ok(())
    }
}
