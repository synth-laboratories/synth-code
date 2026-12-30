//! The typed monitor. Every enum is closed; conditions are a small typed language
//! with no arbitrary code (spec §2.1).
use engine_core::limits::{
    MONITOR_NAME_CHARS_MAX, MONITOR_OBSERVATION_FIELDS_MAX, TOOL_REFUSAL_CAUSE_CHARS_MAX,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// What a journal source counts: the facts of its kind.
pub(crate) const JOURNAL_COUNT: &str = "events";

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

    /// Sources whose readings carry the producer's own ending, which `outcome` compares.
    fn reports_outcome(&self) -> bool {
        match self {
            Self::Job { .. } | Self::Hillclimb { .. } => true,
            Self::Panel { .. } | Self::Glyph { .. } | Self::Journal { .. } | Self::File { .. } | Self::Probe { .. } => false,
        }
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

/// Exact terminal producer lifecycle disposition matched by [`Condition::Outcome`].
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum OutcomeKind {
    Completed,
    Cancelled,
    Failed,
    InDoubt,
}

impl OutcomeKind {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Completed => "completed",
            Self::Cancelled => "cancelled",
            Self::Failed => "failed",
            Self::InDoubt => "in_doubt",
        }
    }
}

/// Closed producer lifecycle disposition preserved end-to-end from observation to wake payload.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ProducerDisposition {
    Completed,
    Cancelled,
    Failed,
    InDoubt,
    Unknown(String),
}

impl ProducerDisposition {
    pub(crate) const fn as_known_str(&self) -> Option<&'static str> {
        match self {
            Self::Completed => Some("completed"),
            Self::Cancelled => Some("cancelled"),
            Self::Failed => Some("failed"),
            Self::InDoubt => Some("in_doubt"),
            Self::Unknown(_) => None,
        }
    }

    pub(crate) fn label(&self) -> String {
        match self.as_known_str() {
            Some(known) => known.to_owned(),
            None => match self {
                Self::Unknown(raw) => format!("unknown:{raw}"),
                _ => unreachable!("known variants handled above"),
            },
        }
    }

    pub(crate) const fn matches_exact(&self, target: OutcomeKind) -> bool {
        matches!(
            (self, target),
            (Self::Completed, OutcomeKind::Completed)
                | (Self::Cancelled, OutcomeKind::Cancelled)
                | (Self::Failed, OutcomeKind::Failed)
                | (Self::InDoubt, OutcomeKind::InDoubt)
        )
    }
}

/// Availability status for a monitored measurement slot, keeping producer-reported zero distinct
/// from absent or malformed telemetry.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MeasurementState {
    Measured,
    Unavailable,
    Invalid,
}

/// Bounded provenance identifying the registered producer and its exact supporting fact sequence(s).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct SourceEvidenceRef {
    pub(crate) source_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) fact_seq: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) lifecycle_seq: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) metrics_seq: Option<i64>,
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
    /// Broad completion match (`SourceStatus::Finished`, covering `completed` and `cancelled`).
    Finished {},
    /// Broad failure match (`SourceStatus::Failed`, covering `failed` and `in_doubt`).
    Failed {},
    /// Exact producer lifecycle disposition (`completed`, `cancelled`, `failed`, `in_doubt`).
    Outcome { disposition: OutcomeKind },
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
    /// The purpose is one line of plain text of at most `max` characters, or null.
    PurposeInvalid { max: usize },
    RateRangeInverted,
    SnapshotHasNoHeartbeat,
    /// This source never says how its producer ended, so an `outcome` could never match. A stream
    /// and a probe report `finished` and `failed`.
    OutcomeNotReported,
    /// A journal source counts one thing, so a `count` of any other kind could never match.
    JournalCountUnknown { counted: &'static str },
    /// Workspace file glob is absolute, traverses `..`, or contains invalid characters.
    FileGlobInvalid { cause: String },
}

impl MonitorSpec {
    /// True when both validated specs carry the exact same effective fields (with `-0.0 == 0.0`).
    pub(crate) fn semantically_eq(&self, other: &Self) -> bool {
        self == other
    }

    /// True when both specs watch the same source under the same condition predicate; edits where
    /// this holds only adjust schedule, presentation, expiry, or retention.
    pub(crate) fn evaluation_basis_eq(&self, other: &Self) -> bool {
        self.source == other.source && self.condition == other.condition
    }

    pub(crate) fn expects_heartbeat_from_snapshot(&self) -> bool {
        matches!(self.condition, Condition::Stale { .. })
            && matches!(&self.source, Source::Panel { id } if id == crate::surface::native::WORKSPACE_SCORE_SOURCE)
    }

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
        if self.expects_heartbeat_from_snapshot() {
            return Err(SpecInvalid::SnapshotHasNoHeartbeat);
        }
        if matches!(self.condition, Condition::Outcome { .. }) && !self.source.reports_outcome() {
            return Err(SpecInvalid::OutcomeNotReported);
        }
        if let (Source::Journal { .. }, Condition::Count { kind, .. }) = (&self.source, &self.condition)
            && kind != JOURNAL_COUNT
        {
            return Err(SpecInvalid::JournalCountUnknown { counted: JOURNAL_COUNT });
        }
        if let Source::File { glob } = &self.source
            && let Err(cause) = super::file_observer::validate_file_glob(glob)
        {
            return Err(SpecInvalid::FileGlobInvalid { cause: cause.to_owned() });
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
    /// Closed producer lifecycle disposition preserved alongside legacy coarse `status`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) producer_disposition: Option<ProducerDisposition>,
    /// Visible label derived from `producer_disposition` when supplied by the source observer.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) disposition_label: Option<String>,
    /// Registered producer identity and exact supporting journal fact sequence(s).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) source_evidence: Option<SourceEvidenceRef>,
    /// Typed measurement availability separating measured values (including zero) from absence.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub(crate) measurement_state: BTreeMap<String, MeasurementState>,
    /// Bounded, sanitized reason attached for failures, uncertainty, or annotated cancellations.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) reason: Option<String>,
}

/// Typed fail-closed refusal when an approved probe cannot be verified, sandboxed, executed,
/// or parsed (SYN-6465). Never coerced to a synthetic `0.0` metric or a false-positive wake.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum ProbeObservationError {
    /// Monitor is pending approval or lacks an authoritative approval pin.
    ProbeNotApproved,
    /// Probe command text or referenced workspace script digest changed after approval.
    ProbeDigestMismatch { target: &'static str, expected: String, actual: String },
    /// Journal has no bound workspace root (`binding` row missing or empty).
    ProbeWorkspaceUnbound,
    /// Bound workspace root does not exist, is not a directory, or failed canonicalization.
    ProbeWorkspaceInvalid { cause: String },
    /// Probe command failed strict argv parsing or executable validation.
    ProbeCommandInvalid { cause: String },
    /// Script or working-directory path escapes the bound workspace (`..` or symlink).
    ProbePathEscape { path: String },
    /// Referenced script is missing, not a regular file, oversize, or unreadable.
    ProbeScriptInvalid { path: String, cause: String },
    /// Required OS read-only sandbox binary is absent, unusable, or platform is unsupported.
    ProbeSandboxUnavailable { platform: &'static str, cause: String },
    /// Sandboxed subprocess failed to spawn.
    ProbeSpawnFailed { cause: String },
    /// Sandboxed subprocess exceeded its wall-clock timeout; its process group was killed.
    ProbeTimeout { timeout_ms: u64, group_killed: bool, elapsed_ms: u64 },
    /// Probe stdout exceeded the bounded byte cap (refused fail-closed, never silently truncated).
    ProbeOutputTooLarge { max_bytes: usize },
    /// Probe exited non-zero or was terminated by a signal.
    /// `stderr_tail` is the bounded, redacted last lines (SYN-6709).
    ProbeNonZeroExit { exit_code: Option<i32>, signal: Option<i32>, stderr_preview: String, stderr_tail: Vec<String> },
    /// Probe stdout was not a valid structured JSON observation.
    ProbeMalformedOutput { cause: String },
    /// Earlier probes consumed this ticker pass's synchronous wall budget; deferred to next pass.
    ProbePassBudgetExceeded { budget_ms: u64 },
}

impl ProbeObservationError {
    pub(crate) const fn code(&self) -> &'static str {
        match self {
            Self::ProbeNotApproved => "probe_not_approved",
            Self::ProbeDigestMismatch { .. } => "probe_digest_mismatch",
            Self::ProbeWorkspaceUnbound => "probe_workspace_unbound",
            Self::ProbeWorkspaceInvalid { .. } => "probe_workspace_invalid",
            Self::ProbeCommandInvalid { .. } => "probe_command_invalid",
            Self::ProbePathEscape { .. } => "probe_path_escape",
            Self::ProbeScriptInvalid { .. } => "probe_script_invalid",
            Self::ProbeSandboxUnavailable { .. } => "probe_sandbox_unavailable",
            Self::ProbeSpawnFailed { .. } => "probe_spawn_failed",
            Self::ProbeTimeout { .. } => "probe_timeout",
            Self::ProbeOutputTooLarge { .. } => "probe_output_too_large",
            Self::ProbeNonZeroExit { .. } => "probe_non_zero_exit",
            Self::ProbeMalformedOutput { .. } => "probe_malformed_output",
            Self::ProbePassBudgetExceeded { .. } => "probe_pass_budget_exceeded",
        }
    }

    /// Execution/output errors retry under bounded exponential backoff before quarantining.
    /// Security, authority, digest, and sandbox-absence errors quarantine immediately until re-approved.
    pub(crate) const fn is_retryable(&self) -> bool {
        matches!(
            self,
            Self::ProbeSpawnFailed { .. }
                | Self::ProbeTimeout { .. }
                | Self::ProbeOutputTooLarge { .. }
                | Self::ProbeNonZeroExit { .. }
                | Self::ProbeMalformedOutput { .. }
        )
    }

    /// Exit code, signal, elapsed time and stderr tail kept in monitor state (SYN-6709).
    pub(crate) fn failure_detail(&self) -> super::evaluate::ProbeFailureDetail {
        let mut detail = super::evaluate::ProbeFailureDetail::default();
        match self {
            Self::ProbeNonZeroExit { exit_code, signal, stderr_tail, .. } => {
                detail.exit_code = *exit_code;
                detail.signal = *signal;
                detail.stderr_tail = stderr_tail.clone();
                if stderr_tail.iter().any(|line| crate::system_refusal::is_reported(line)) {
                    detail.hint = Some(PROBE_COMMAND_RUN_HINT);
                }
            }
            Self::ProbeTimeout { elapsed_ms, .. } => {
                detail.elapsed_ms = Some(*elapsed_ms);
                detail.hint = Some(PROBE_COMMAND_RUN_HINT);
            }
            _ => {}
        }
        detail
    }

    /// Pass-budget deferral leaves failure counters unchanged so the probe runs next pass.
    pub(crate) const fn is_pass_deferred(&self) -> bool {
        matches!(self, Self::ProbePassBudgetExceeded { .. })
    }

    /// Actionable, backward-compatible refusal cause surfaced on `monitor_create`/`monitor_update`
    /// (`MonitorRefusal::ProbeInvalid { cause }`). Preserves the top-level error code (e.g.
    /// `probe_command_invalid`) alongside the specific validation cause and a concise fix hint.
    pub(crate) fn validation_refusal_cause(&self) -> String {
        let code = self.code();
        let formatted = match self {
            Self::ProbeCommandInvalid { cause } => {
                let hint = probe_command_hint(cause);
                format!("{code}: {cause} ({hint})")
            }
            Self::ProbePathEscape { path } => format!(
                "{code}: {} (use a workspace-relative path with no '..' or escaping symlinks)",
                sanitize_refusal_detail(path),
            ),
            Self::ProbeScriptInvalid { path, cause } => format!(
                "{code}: {}: {}",
                sanitize_refusal_detail(path),
                sanitize_refusal_detail(cause),
            ),
            Self::ProbeWorkspaceInvalid { cause } => {
                format!("{code}: {}", sanitize_refusal_detail(cause))
            }
            Self::ProbeWorkspaceUnbound => {
                format!("{code}: no workspace bound to this run")
            }
            _ => code.to_owned(),
        };
        bound_refusal_cause(formatted)
    }
}

fn probe_command_hint(cause: &str) -> &'static str {
    match cause {
        "shell_metacharacter_refused" => {
            "probes run direct argv with no shell; avoid | ; & < > ` or use single-line python3 -c '...' / a workspace script"
        }
        "shell_expansion_refused" => {
            "probes run direct argv with no shell; avoid $(...) / ${...} or use single-line python3 -c '...' / a workspace script"
        }
        "control_char_in_command" => {
            "command must be a single line with no newlines or control chars; use single-line python3 -c '...' or a workspace script"
        }
        "env_wrapper_not_allowed" => {
            "invoke the executable directly (e.g. python3 ...) without env"
        }
        "stdin_script_not_allowed" => {
            "pass a workspace script path or inline -c argument instead of stdin"
        }
        "unclosed_quote" | "dangling_backslash" => {
            "fix quoting/escaping; probes parse direct argv with no shell"
        }
        _ => "use direct argv (e.g. python3 -c '...' or python3 script.py) without shell syntax",
    }
}

fn sanitize_refusal_detail(raw: &str) -> String {
    raw.chars()
        .take(64)
        .map(|ch| if ch.is_control() { ' ' } else { ch })
        .collect::<String>()
        .trim()
        .to_owned()
}

fn bound_refusal_cause(cause: String) -> String {
    if cause.chars().count() <= TOOL_REFUSAL_CAUSE_CHARS_MAX {
        return cause;
    }
    cause.chars().take(TOOL_REFUSAL_CAUSE_CHARS_MAX).collect()
}

/// Hint on a probe that timed out or tried to write: probes only observe (SYN-6711).
pub(crate) const PROBE_COMMAND_RUN_HINT: &str = "probes only observe (read-only, offline, short time limit); run builds, benchmarks and anything that writes with command_run";

/// Why an observation cannot be evaluated (the per-evaluation bound).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum ObservationRefused {
    TooManyEntries { max: usize },
    /// Workspace file source refused fail-closed (unbound workspace, traversal/symlink escape, or bound exceeded).
    FileFailed { cause: String },
    FieldNotFinite { field: String },
    /// Approved probe refused fail-closed before, during, or after execution.
    ProbeFailed { error: ProbeObservationError },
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
