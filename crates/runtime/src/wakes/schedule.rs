//! `schedule_wake` and `cancel_wake` tool handlers (SIDE_AGENTS_SPEC.md §2, §3). The tools lane owns
//! advertisement and dispatch; this module owns the typed arguments and the write.
use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

use super::Condition;
use crate::domain_refusal::DomainRefusalCode;
use crate::agent_tools::LaneTool;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// `schedule_wake` arguments. The calling role is the step's actor, never an argument.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ScheduleWakeArgs {
    pub(crate) key: String,
    pub(crate) condition: Condition,
}

#[derive(Serialize)]
struct Scheduled<'a> {
    key: &'a str,
    role: &'a str,
    condition: &'a Condition,
}

/// Register (or replace) the caller's wake at `key` in the step's transaction.
/// An empty key, a key in the advice namespace, and a role the active profile cannot
/// assign are typed refusals.
pub(crate) fn schedule_wake(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    args: ScheduleWakeArgs,
) -> Result<ToolDispatch> {
    if let Some(code) = refusal(tx, step.run, step.actor, &args.key)? {
        return Ok(refused(ToolRefusalCode::Domain(code)));
    }
    super::register(tx, step.run, step.actor, &args.key, &args.condition)?;
    complete(&Scheduled {
        key: &args.key,
        role: step.actor,
        condition: &args.condition,
    })
}

/// Why `role` may not register a wake at `key`; `None` admits it.
pub(crate) fn refusal(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
) -> Result<Option<DomainRefusalCode>> {
    if key.trim().is_empty() {
        return Ok(Some(DomainRefusalCode::WakeKeyEmpty));
    }
    // Advice wakes own the `advice:` namespace: an agent key there would be fired as an
    // advice turn (`wakes::fire` routes by the prefix), so the tool may not register one.
    if crate::advice::is_comparison_key(key) {
        return Ok(Some(DomainRefusalCode::WakeKeyReserved));
    }
    let (_, profile) = crate::profiles::load_active(tx, run)?;
    match profile.assignment(tx, run, role) {
        Ok(_) => Ok(None),
        Err(error)
            if error
                .downcast_ref::<crate::fault::Refusal>()
                .is_some_and(|refusal| {
                    refusal.code
                        == crate::fault::RefusalCode::Domain(
                            DomainRefusalCode::OpenDelegatedNodeRequired,
                        )
                }) =>
        {
            Ok(Some(DomainRefusalCode::WakeRoleUnknown))
        }
        Err(error) => Err(error),
    }
}

/// `cancel_wake` arguments: the caller's wake key; the role is the step's actor.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CancelWakeArgs {
    pub(crate) key: String,
}

#[derive(Serialize)]
struct Cancelled<'a> {
    key: &'a str,
    /// `false` names the absence: no wake was registered at `key`.
    removed: bool,
}

/// Remove the caller's wake at `key` from the run. Cancelling an absent key is a
/// completed no-op that says so; an empty key is a typed refusal.
pub(crate) fn cancel_wake(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    args: CancelWakeArgs,
) -> Result<ToolDispatch> {
    if args.key.trim().is_empty() {
        return Ok(refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyEmpty)));
    }
    let removed = tx.execute(
        "DELETE FROM wakes WHERE run=? AND role=? AND key=?",
        rusqlite::params![step.run, step.actor, args.key],
    )? > 0;
    complete(&Cancelled { key: &args.key, removed })
}

fn lane_args<T: serde::de::DeserializeOwned>(call: &ToolCall<'_>) -> Option<T> {
    serde_json::from_str(call.arguments).ok()
}

fn schedule_handler(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    match lane_args(call) {
        Some(args) => schedule_wake(tx, step, args),
        None => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

fn cancel_handler(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    match lane_args(call) {
        Some(args) => cancel_wake(tx, step, args),
        None => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

/// `schedule_wake` in the tool catalog (`agent_tools::LANE_TOOLS`, `// lane:wakes`).
pub(crate) const SCHEDULE: LaneTool = LaneTool {
    name: "schedule_wake",
    description: "Register or replace your wake at `key`: a deadline (driver-observed ms) or a journal signal. You are woken with an input when it fires.",
    parameters: SCHEDULE_WAKE_SCHEMA,
    handler: schedule_handler,
};

/// `cancel_wake` in the tool catalog (`agent_tools::LANE_TOOLS`, `// lane:wakes`).
pub(crate) const CANCEL: LaneTool = LaneTool {
    name: "cancel_wake",
    description: "Remove your wake at `key`. Reports whether one was registered.",
    parameters: CANCEL_WAKE_SCHEMA,
    handler: cancel_handler,
};

const CANCEL_WAKE_SCHEMA: &str = r#"{"type":"object","properties":{"key":{"type":"string"}},"required":["key"],"additionalProperties":false}"#;

const SCHEDULE_WAKE_SCHEMA: &str = r#"{"type":"object","properties":{
"key":{"type":"string"},
"condition":{"anyOf":[
 {"type":"object","properties":{"kind":{"const":"deadline"},"at_ms":{"type":"integer"}},"required":["kind","at_ms"],"additionalProperties":false},
 {"type":"object","properties":{"kind":{"const":"signal"},"source":{"anyOf":[
  {"type":"object","properties":{"source":{"enum":["job_finished","job_failed","grade_recorded","paired_evidence","source_registered","panel_stale"]}},"required":["source"],"additionalProperties":false},
  {"type":"object","properties":{"source":{"enum":["turn_settled","user_asked"]},"role":{"type":"string"}},"required":["source","role"],"additionalProperties":false},
  {"type":"object","properties":{"source":{"const":"approval_pending"},"minutes":{"type":"integer","minimum":0}},"required":["source","minutes"],"additionalProperties":false}
 ]}},"required":["kind","source"],"additionalProperties":false}
]}},
"required":["key","condition"],"additionalProperties":false}"#;
