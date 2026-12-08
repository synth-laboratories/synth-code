//! The pure, deterministic monitor evaluator. No I/O, no clock: `observed_at` is given.
use super::model::{Condition, Expires, Monitor, Observation, SourceStatus};
use serde::{Deserialize, Serialize};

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
    /// Digest of the observation that last fired this monitor; stops `on_commit` level
    /// conditions (such as `threshold`) from storm-firing on an unchanged settled digest.
    #[serde(default)]
    pub(crate) last_fired_digest: Option<String>,
    pub(crate) fire_count: u64,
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
    if expired(monitor, state, observed_at) {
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
    if matches!(spec.every, super::model::Every::OnCommit)
        && matches!(spec.condition, Condition::Threshold { .. } | Condition::Count { .. })
        && state.last_fired_digest.as_deref() == Some(observation.digest.as_str())
    {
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
    MonitorState {
        last: Some(Seen {
            at_ms: observed_at,
            digest: observation.digest.clone(),
            changed_at_ms: Some(observation.changed_at_ms),
            shape: observation.shape.clone(),
            value: field_value,
        }),
        best,
        pending_since_ms: if fired { None } else { pending_since(monitor, state, observation, observed_at) },
        last_fired_ms: if fired { Some(observed_at) } else { state.last_fired_ms },
        last_fired_digest: if fired {
            Some(observation.digest.clone())
        } else {
            state.last_fired_digest.clone()
        },
        fire_count: state.fire_count + u64::from(fired),
    }
}

fn expired(monitor: &Monitor, state: &MonitorState, observed_at: u64) -> bool {
    match monitor.spec.expires {
        Expires::RunEnd => false,
        Expires::At { at_ms } => observed_at >= at_ms,
        Expires::AfterFire => state.fire_count > 0,
    }
}

/// When the current pending episode started, or `None` if nothing is pending.
fn pending_since(monitor: &Monitor, state: &MonitorState, observation: &Observation, observed_at: u64) -> Option<u64> {
    let condition = &monitor.spec.condition;
    if holds(condition, state, observation, observed_at) {
        return Some(state.pending_since_ms.unwrap_or(observed_at));
    }
    // An edge stays pending through debounce/cooldown; a level must keep holding.
    if condition.is_edge() { state.pending_since_ms } else { None }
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
