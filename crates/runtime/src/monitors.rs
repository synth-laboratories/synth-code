//! Monitors (SIDE_AGENTS_SPEC §2.1, SYN-6424): durable, agent-written watchers that the
//! ticker evaluates with no model call.
//!
//! This module is a pure mechanism. It knows no agent name, cadence or condition
//! policy; agents write monitors through the `monitor_*` tools and the profile data
//! decides which exist. The ticker (wakes lane, `run_supervisor`) calls exactly one
//! function each pass: [`tick::tick`], handing it an [`tick::Observe`] implementation that reads
//! the current value of each monitor source. `tick` evaluates every due monitor,
//! persists its state, removes expired monitors and returns the [`tick::FiredMonitor`]s the
//! ticker turns into owner wakes.
//!
//! - [`model`]: the typed monitor and its closed enums (source, condition, cadence,
//!   expiry, retention) plus validation.
//! - [`evaluate`]: the pure evaluator, `evaluate(&Monitor, &MonitorState,
//!   &Observation, observed_at) -> MonitorVerdict`, with debounce and cooldown.
//! - [`store`]: the `monitors_v1` journal table (create, update, delete, list,
//!   approve, run-end clear) with the per-agent cap and the probe approval gate.
//! - [`tools`]: typed `monitor_create|update|delete|list` handlers.
//! - [`probe`]: probe sources become `MonitorProbe` approval proposals; approval stores them.
//! - [`probe_runner`]: safe, digest-pinned, sandboxed executor for approved probes (SYN-6465).
//! - [`purpose`]: what an agent says for the person that a monitor is for, beside the monitor.
//! - [`facts`]: the `monitor.fired` journal fact the ticker records per fire.
mod control;
pub(crate) mod evaluate;
pub(crate) mod facts;
pub(crate) mod file_observer;
pub(crate) mod model;
pub(crate) mod probe;
pub(crate) mod probe_runner;
pub(crate) mod probe_stderr;
pub(crate) mod purpose;
pub(crate) mod store;
pub(crate) mod tick;
pub(crate) mod tools;

#[cfg(test)]
mod tests;
#[cfg(test)]
mod registry_tests;
#[cfg(test)]
mod file_observer_tests;

pub(crate) use store::SCHEMA;
