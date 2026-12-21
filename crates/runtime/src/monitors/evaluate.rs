//! The pure, deterministic monitor evaluator. No I/O, no clock: `observed_at` is given.
use super::model::{
    Condition, Expires, Monitor, Observation, ProducerDisposition, Source, SourceEvidenceRef,
    SourceStatus,
};
use engine_core::limits::{
    AGENT_CADENCE_SECONDS_MIN, PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS,
    PROVIDER_GATEWAY_ADMISSION_BACKOFF_SECONDS,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Maximum consecutive retryable probe failures before a monitor is quarantined.
pub(crate) const PROBE_RETRY_MAX_ATTEMPTS: u32 = PROVIDER_CREDENTIAL_FOREGROUND_ATTEMPTS as u32;
/// Base exponential backoff interval after the first retryable probe failure (ms).
pub(crate) const PROBE_RETRY_BASE_MS: u64 = PROVIDER_GATEWAY_ADMISSION_BACKOFF_SECONDS * 1_000;
/// Upper bound on exponential backoff between retryable probe attempts (ms).
pub(crate) const PROBE_RETRY_MAX_MS: u64 = AGENT_CADENCE_SECONDS_MIN * 1_000;

/// Durable retry/backoff/quarantine custody for a probe monitor (SYN-6465).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeRetryState {
    pub(crate) consecutive_failures: u32,
    pub(crate) max_attempts: u32,
    pub(crate) last_failure_ms: u64,
    pub(crate) retry_after_ms: Option<u64>,
    pub(crate) last_error_code: String,
    pub(crate) quarantined: bool,
    /// What the owner sees about the last failure (SYN-6709); absent on rows saved before it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) last_failure: Option<ProbeFailure>,
}

/// Detail captured from one failed probe run, before attempt/quarantine are known.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct ProbeFailureDetail {
    pub(crate) exit_code: Option<i32>,
    pub(crate) signal: Option<i32>,
    pub(crate) elapsed_ms: Option<u64>,
    pub(crate) stderr_tail: Vec<String>,
    /// Where to go instead when the probe tried to do a job probes cannot (SYN-6711).
    pub(crate) hint: Option<&'static str>,
}

/// The last probe failure as stored in monitor state and shown by `monitor_list` (SYN-6709).
/// `stderr_tail` is bounded and redacted by [`super::probe_stderr::stderr_tail`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeFailure {
    pub(crate) code: String,
    pub(crate) exit_code: Option<i32>,
    pub(crate) signal: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) elapsed_ms: Option<u64>,
    pub(crate) stderr_tail: Vec<String>,
    pub(crate) attempt: u32,
    pub(crate) quarantined: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) hint: Option<String>,
}

/// Latest retained occurrence projection mirrored on live monitors for tool and MCP inspection.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct OccurrenceSummary {
    pub(crate) occurrence_id: String,
    pub(crate) monitor_fact_seq: i64,
    pub(crate) evidence_revision: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) producer_disposition: Option<ProducerDisposition>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) disposition_label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) source_evidence: Option<SourceEvidenceRef>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) reason: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) admitted_evidence_revision: Option<u64>,
    pub(crate) snapshot: Observation,
}

/// What the evaluator remembers between observations. Persisted with the monitor.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub(crate) struct MonitorState {
    pub(crate) last: Option<Seen>,
    /// Best value seen of the condition's field (`new_best`, `regressed`).
    pub(crate) best: Option<f64>,
    /// When the condition started holding (level) or was first seen (edge), awaiting
    /// debounce or cooldown. `None` means nothing pending.
    pub(crate) pending_since_ms: Option<u64>,
    pub(crate) last_fired_ms: Option<u64>,
    /// Digest of the observation that last fired this monitor; stops level conditions
    /// from storm-firing on an unchanged settled digest.
    #[serde(default)]
    pub(crate) last_fired_digest: Option<String>,
    /// Condition-scoped decision key from the last fire so telemetry-only additions (CI,
    /// pair count, failure reason) revise the existing occurrence instead of re-firing.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) last_fired_comparison_key: Option<String>,
    /// Whether the currently observed stale episode has already notified its owner.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) stale_episode_notified: Option<bool>,
    /// Monotonic count of source or condition baseline resets applied via `monitor_update`.
    #[serde(default, skip_serializing_if = "is_zero_u64")]
    pub(crate) spec_revision: u64,
    /// Operator edit cause sequence awaiting attribution if the reset baseline fires directly.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) edit_cause_seq: Option<i64>,
    pub(crate) fire_count: u64,
    /// Bounded latest evidence projection for the active occurrence while this row remains live.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) latest_occurrence: Option<OccurrenceSummary>,
    /// Bounded retry/backoff state after probe observation errors; cleared on success or re-approval.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) probe_retry: Option<ProbeRetryState>,
    /// Latest file observation refusal, exposed by monitor_list until a successful read.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) file_refusal: Option<String>,
}

const fn is_zero_u64(value: &u64) -> bool {
    *value == 0
}

fn canonical_f64_hex(value: Option<f64>) -> String {
    value.map_or_else(String::new, |v| {
        let bits = if v == 0.0 { 0.0_f64.to_bits() } else { v.to_bits() };
        format!("{bits:016x}")
    })
}

fn disposition_tag(observation: &Observation) -> String {
    observation
        .producer_disposition
        .as_ref()
        .map_or_else(|| "none".to_owned(), ProducerDisposition::label)
}

/// Canonical decision key capturing only the observation fields relevant to `condition`.
/// Telemetry amendments that leave this key intact update the existing occurrence's evidence
/// revision instead of counting as a fresh fire.
pub(crate) fn comparison_key(condition: &Condition, observation: &Observation) -> String {
    match condition {
        Condition::Changed {} => format!("changed:{}", observation.digest),
        Condition::Stale { .. } => format!("stale:{}", observation.digest),
        Condition::Threshold { field, .. } => format!(
            "threshold:{field}:{}:{}",
            observation.digest,
            canonical_f64_hex(observation.fields.get(field).copied()),
        ),
        Condition::NewBest { field, .. } => {
            format!("new_best:{field}:{}", canonical_f64_hex(observation.fields.get(field).copied()))
        }
        Condition::Regressed { field, .. } => format!(
            "regressed:{field}:{}:{}",
            observation.digest,
            canonical_f64_hex(observation.fields.get(field).copied()),
        ),
        Condition::Rate { field, .. } => format!(
            "rate:{field}:{}:{}",
            observation.digest,
            canonical_f64_hex(observation.fields.get(field).copied()),
        ),
        Condition::Count { kind, .. } => format!(
            "count:{kind}:{}:{}",
            observation.digest,
            observation.counts.get(kind).map_or_else(String::new, u64::to_string),
        ),
        Condition::ShapeChanged {} => format!("shape:{}", observation.shape),
        Condition::Finished {} => format!("finished:{}:{}", disposition_tag(observation), observation.digest),
        Condition::Failed {} => format!("failed:{}:{}", disposition_tag(observation), observation.digest),
        Condition::Outcome { .. } => {
            format!("outcome:{}:{}", disposition_tag(observation), observation.digest)
        }
    }
}

/// Canonical SHA-256 digest over semantically meaningful valid evidence inside `observation`,
/// excluding sequence numbers and wall-clock timestamps so identical re-emissions are no-ops.
pub(crate) fn evidence_digest(observation: &Observation) -> String {
    let status = match observation.status {
        SourceStatus::Unknown => "unknown",
        SourceStatus::Running => "running",
        SourceStatus::Finished => "finished",
        SourceStatus::Failed => "failed",
    };
    let mut hasher = Sha256::new();
    hasher.update(b"synth.monitor.evidence.v1\n");
    hasher.update(format!("status:{status}\n").as_bytes());
    let disp = disposition_tag(observation);
    hasher.update(format!("disp:{}:{disp}\n", disp.len()).as_bytes());
    hasher.update(format!("shape:{}:{}\n", observation.shape.len(), observation.shape).as_bytes());
    if let Some(reason) = &observation.reason {
        hasher.update(format!("reason:{}:{reason}\n", reason.len()).as_bytes());
    }
    for (key, value) in &observation.fields {
        hasher.update(format!("f:{}:{key}={}\n", key.len(), canonical_f64_hex(Some(*value))).as_bytes());
    }
    for (key, value) in &observation.counts {
        hasher.update(format!("c:{}:{key}={value}\n", key.len()).as_bytes());
    }
    format!("{:x}", hasher.finalize())
}

/// Primary supporting producer fact sequence for `condition` when provenance splits lifecycle
/// and metrics across separate legacy facts.
pub(crate) fn supporting_cause_seq(condition: &Condition, observation: &Observation) -> Option<i64> {
    let evidence = observation.source_evidence.as_ref()?;
    let primary = match condition {
        Condition::Finished {} | Condition::Failed {} | Condition::Outcome { .. } => {
            evidence.lifecycle_seq.or(evidence.metrics_seq).or(evidence.fact_seq)
        }
        _ => evidence.metrics_seq.or(evidence.lifecycle_seq).or(evidence.fact_seq),
    };
    primary.filter(|seq| *seq > 0)
}

/// The parts of the previous observation the conditions compare against.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct Seen {
    pub(crate) at_ms: u64,
    pub(crate) digest: String,
    /// When the source last changed, carried forward while the digest holds (`stale`).
    #[serde(default)]
    pub(crate) changed_at_ms: Option<u64>,
    pub(crate) shape: String,
    /// Value of the condition's field, when the condition reads one.
    pub(crate) value: Option<f64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "verdict", rename_all = "snake_case")]
pub(crate) enum MonitorVerdict {
    Hold,
    Fire { snapshot: Observation },
    Expire,
}

/// The observation with its change time carried forward: a source that reports the same
/// digest as last time has not changed since the earlier `changed_at_ms`. Sources that stamp
/// changes with the pass that saw them (journal-backed) need this for `stale` to ever hold.
pub(crate) fn carried(state: &MonitorState, mut observation: Observation) -> Observation {
    if let Some(Seen { digest, changed_at_ms: Some(changed_at), .. }) = &state.last
        && *digest == observation.digest
    {
        observation.changed_at_ms = observation.changed_at_ms.min(*changed_at);
    }
    observation
}

/// Decide what one observation means for one monitor.
pub(crate) fn evaluate(monitor: &Monitor, state: &MonitorState, observation: &Observation, observed_at: u64) -> MonitorVerdict {
    if monitor.spec.expects_heartbeat_from_snapshot() || expired(monitor, state, observed_at) {
        return MonitorVerdict::Expire;
    }
    let Some(since) = pending_since(monitor, state, observation, observed_at) else {
        return MonitorVerdict::Hold;
    };
    let spec = &monitor.spec;
    if observed_at.saturating_sub(since) < spec.debounce_ms {
        return MonitorVerdict::Hold;
    }
    if let Some(fired) = state.last_fired_ms
        && observed_at.saturating_sub(fired) < spec.cooldown_ms
    {
        return MonitorVerdict::Hold;
    }
    let panel_stall = matches!(
        (&spec.source, &spec.condition),
        (Source::Panel { .. }, Condition::Stale { .. })
    );
    if panel_stall && matches!(observation.status, SourceStatus::Finished | SourceStatus::Failed) {
        return MonitorVerdict::Hold;
    }
    // Stale uses a separately persisted episode latch. A fresh observation can rearm
    // it even if the producer later returns to the same digest.
    if matches!(spec.condition, Condition::Stale { .. }) {
        return MonitorVerdict::Fire { snapshot: observation.clone() };
    }
    // A level (`!is_edge`) stays true on an unchanged source, and every fire is itself a journal
    // commit, so an on-commit level that does not expire on fire refires on every pass. Each level
    // fires once per digest. This closes the class: threshold stormed 131 times on a settled Craftax
    // digest, and dspy-live-1209d's Advisor `failed` monitor (`run_end`) fired 128 times at one
    // digest, filled the run's input queue and wedged its ticker.
    let dedup_on_commit = matches!(spec.every, super::model::Every::OnCommit) && !spec.condition.is_edge();
    let dedup_polled = matches!(spec.source, Source::Probe { .. } | Source::File { .. })
        && matches!(
            spec.condition,
            Condition::Threshold { .. }
                | Condition::Count { .. }
                | Condition::Finished {}
                | Condition::Failed {}
                | Condition::Outcome { .. }
        );
    let current_key = comparison_key(&spec.condition, observation);
    let same_decision = match &state.last_fired_comparison_key {
        Some(previous_key) => previous_key == &current_key,
        // Legacy rows serialized before `last_fired_comparison_key` keep digest deduplication on reopen.
        None => state.last_fired_digest.as_deref() == Some(observation.digest.as_str()),
    };
    if (dedup_on_commit || dedup_polled) && same_decision {
        return MonitorVerdict::Hold;
    }
    MonitorVerdict::Fire { snapshot: observation.clone() }
}

/// The state after `observation`, given the verdict `evaluate` returned for it.
pub(crate) fn advance(
    monitor: &Monitor,
    state: &MonitorState,
    observation: &Observation,
    observed_at: u64,
    verdict: &MonitorVerdict,
) -> MonitorState {
    let field_value = field(&monitor.spec.condition).and_then(|name| observation.fields.get(name).copied());
    let best = match (&monitor.spec.condition, state.best, field_value) {
        (Condition::NewBest { better, .. } | Condition::Regressed { better, .. }, Some(best), Some(value)) => {
            Some(if better.improves(value, best) { value } else { best })
        }
        (_, best, value) => best.or(value),
    };
    let fired = matches!(verdict, MonitorVerdict::Fire { .. });
    let pending_since_ms = if fired { None } else { pending_since(monitor, state, observation, observed_at) };
    let next_comparison_key = if fired {
        Some(comparison_key(&monitor.spec.condition, observation))
    } else {
        state.last_fired_comparison_key.clone()
    };
    let stale_episode_notified = match &monitor.spec.condition {
        Condition::Stale { after_ms } => Some(
            holds(&monitor.spec.condition, state, observation, observed_at)
                && (fired || stale_episode_notified(state, *after_ms)),
        ),
        _ => None,
    };
    MonitorState {
        last: Some(Seen {
            at_ms: observed_at,
            digest: observation.digest.clone(),
            changed_at_ms: Some(observation.changed_at_ms),
            shape: observation.shape.clone(),
            value: field_value,
        }),
        best,
        pending_since_ms,
        last_fired_ms: if fired { Some(observed_at) } else { state.last_fired_ms },
        last_fired_digest: if fired {
            Some(observation.digest.clone())
        } else {
            state.last_fired_digest.clone()
        },
        last_fired_comparison_key: next_comparison_key,
        stale_episode_notified,
        spec_revision: state.spec_revision,
        edit_cause_seq: if !fired && pending_since_ms.is_some() { state.edit_cause_seq } else { None },
        fire_count: state.fire_count + u64::from(fired),
        latest_occurrence: state.latest_occurrence.clone(),
        probe_retry: None,
        file_refusal: None,
    }
}

/// Record a failed probe observation under bounded exponential backoff without altering
/// `last`, `best`, or `fire_count` (never fabricates a reading or fires a wake).
pub(crate) fn record_probe_failure(
    state: &MonitorState,
    observed_at: u64,
    error_code: &str,
    retryable: bool,
    detail: ProbeFailureDetail,
) -> MonitorState {
    let failures = state
        .probe_retry
        .as_ref()
        .map_or(0, |retry| retry.consecutive_failures)
        .saturating_add(1);
    let quarantined = !retryable || failures >= PROBE_RETRY_MAX_ATTEMPTS;
    let retry_after_ms = if quarantined {
        None
    } else {
        let factor = 1_u64.checked_shl(failures.saturating_sub(1)).unwrap_or(u64::MAX);
        let delay = PROBE_RETRY_BASE_MS.saturating_mul(factor).min(PROBE_RETRY_MAX_MS);
        Some(observed_at.saturating_add(delay))
    };
    let mut next = state.clone();
    next.probe_retry = Some(ProbeRetryState {
        consecutive_failures: failures,
        max_attempts: PROBE_RETRY_MAX_ATTEMPTS,
        last_failure_ms: observed_at,
        retry_after_ms,
        last_error_code: error_code.to_owned(),
        quarantined,
        last_failure: Some(ProbeFailure {
            code: error_code.to_owned(),
            exit_code: detail.exit_code,
            signal: detail.signal,
            elapsed_ms: detail.elapsed_ms,
            stderr_tail: detail.stderr_tail,
            attempt: failures,
            quarantined,
            hint: detail.hint.map(str::to_owned),
        }),
    });
    next
}

pub(crate) fn expired(monitor: &Monitor, state: &MonitorState, observed_at: u64) -> bool {
    match monitor.spec.expires {
        Expires::RunEnd => false,
        Expires::At { at_ms } => observed_at >= at_ms,
        Expires::AfterFire => state.fire_count > 0,
    }
}

/// When the current pending episode started, or `None` if nothing is pending.
fn pending_since(monitor: &Monitor, state: &MonitorState, observation: &Observation, observed_at: u64) -> Option<u64> {
    let condition = &monitor.spec.condition;
    if let Condition::Stale { after_ms } = condition
        && stale_episode_notified(state, *after_ms)
    {
        return None;
    }
    if holds(condition, state, observation, observed_at) {
        return Some(state.pending_since_ms.unwrap_or(observed_at));
    }
    // An edge stays pending through debounce/cooldown; a level must keep holding.
    if condition.is_edge() { state.pending_since_ms } else { None }
}

/// Recover the latch for legacy rows from the most recent successful observation
/// and recorded fire. Diagnostic timestamps remain intact when the latch rearms.
fn stale_episode_notified(state: &MonitorState, after_ms: u64) -> bool {
    if let Some(notified) = state.stale_episode_notified {
        return notified;
    }
    let (Some(fired_at), Some(last)) = (state.last_fired_ms, state.last.as_ref()) else {
        return false;
    };
    if let Some(changed_at) = last.changed_at_ms {
        return last.at_ms >= fired_at
            && fired_at.checked_sub(changed_at).is_some_and(|age| age >= after_ms);
    }
    state.last_fired_digest.as_deref() == Some(last.digest.as_str())
}

/// Whether the raw condition holds for this observation. Bounded: one map lookup.
pub(crate) fn holds(condition: &Condition, state: &MonitorState, observation: &Observation, observed_at: u64) -> bool {
    let value = |name: &str| observation.fields.get(name).copied();
    match condition {
        Condition::Changed {} => state.last.as_ref().is_some_and(|last| last.digest != observation.digest),
        Condition::Stale { after_ms } => observed_at.saturating_sub(observation.changed_at_ms) >= *after_ms,
        Condition::Threshold { field, op, value: bound } => value(field).is_some_and(|v| op.holds(v, *bound)),
        Condition::NewBest { field, better } => match (state.best, value(field)) {
            (Some(best), Some(v)) => better.improves(v, best),
            _ => false,
        },
        // An edge on new evidence only: an unchanged observation (e.g. a pass nudged by this
        // monitor's own fire) is the same regression, not another (lane:adv9).
        Condition::Regressed { field, better, by } => match (state.best, value(field), state.last.as_ref()) {
            (Some(best), Some(v), Some(last)) => last.digest != observation.digest && better.shortfall(v, best) >= *by,
            _ => false,
        },
        Condition::Rate { field, low, high } => {
            match (state.last.as_ref(), value(field)) {
                (Some(Seen { at_ms, value: Some(previous), .. }), Some(v)) if observed_at > *at_ms => {
                    let seconds = (observed_at - at_ms) as f64 / 1000.0;
                    let rate = (v - previous) / seconds;
                    rate < *low || rate > *high
                }
                _ => false,
            }
        }
        Condition::Count { kind, at_least } => observation.counts.get(kind).is_some_and(|n| n >= at_least),
        Condition::ShapeChanged {} => state.last.as_ref().is_some_and(|last| last.shape != observation.shape),
        Condition::Finished {} => observation.status == SourceStatus::Finished,
        Condition::Failed {} => observation.status == SourceStatus::Failed,
        Condition::Outcome { disposition } => observation
            .producer_disposition
            .as_ref()
            .is_some_and(|observed| observed.matches_exact(*disposition)),
    }
}

pub(crate) fn field(condition: &Condition) -> Option<&str> {
    match condition {
        Condition::Threshold { field, .. }
        | Condition::NewBest { field, .. }
        | Condition::Regressed { field, .. }
        | Condition::Rate { field, .. } => Some(field),
        _ => None,
    }
}
