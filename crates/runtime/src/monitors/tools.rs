//! `monitor_create`, `monitor_update`, `monitor_delete`, `monitor_list` as lane tools
//! (`agent_tools::LANE_TOOLS`, `// lane:monitors`). The registry checks the caller's class
//! grant; these handlers apply the per-monitor authority: an agent manages its own monitors,
//! and only an entry granted `manage_monitors` manages others'.
use super::model::{Monitor, MonitorSpec};
use super::probe::{self, Gate, ProbeOp};
use super::store::{self, MonitorRefusal};
use crate::agent_tools::LaneTool;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};
use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize, de::DeserializeOwned};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CreateArgs {
    pub(crate) id: String,
    pub(crate) spec: MonitorSpec,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DeleteArgs {
    pub(crate) id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ListArgs {}

/// The tool's output: either the change landed or a typed refusal the model can act on.
#[derive(Debug, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum MonitorToolOutput {
    Applied { id: String },
    Refused { refusal: MonitorRefusal },
    Listed {
        monitors: Vec<store::StoredMonitor>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        occurrences: Vec<store::MonitorOccurrence>,
    },
}

/// Who may change a monitor someone else owns.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Manage {
    OwnOnly,
    Any,
}

fn applied(id: String, result: Result<(), MonitorRefusal>) -> MonitorToolOutput {
    match result {
        Ok(()) => MonitorToolOutput::Applied { id },
        Err(refusal) => MonitorToolOutput::Refused { refusal },
    }
}

pub(crate) fn monitor_create(tx: &Transaction, run: &str, actor: &str, args: CreateArgs) -> Result<MonitorToolOutput> {
    let monitor = Monitor { id: args.id, owner_role: actor.to_owned(), spec: args.spec };
    if reserved(&monitor.id) {
        return Ok(applied(monitor.id, Err(MonitorRefusal::ControlBound)));
    }
    Ok(applied(monitor.id.clone(), store::create(tx, run, &monitor)?))
}

/// An automation's own monitor changes only with the automation, under the owner's approval.
fn reserved(id: &str) -> bool {
    id.starts_with(crate::automations::tick::MONITOR_PREFIX)
}

pub(crate) fn monitor_update_with_cause(
    tx: &Transaction,
    run: &str,
    actor: &str,
    manage: Manage,
    args: CreateArgs,
    edit_cause: Option<i64>,
) -> Result<MonitorToolOutput> {
    Ok(applied(
        args.id.clone(),
        store::update_with_cause(tx, run, actor, manage == Manage::Any, &args.id, &args.spec, edit_cause)?,
    ))
}

pub(crate) fn monitor_delete(tx: &Transaction, run: &str, actor: &str, manage: Manage, args: DeleteArgs) -> Result<MonitorToolOutput> {
    if reserved(&args.id) {
        return Ok(applied(args.id, Err(MonitorRefusal::ControlBound)));
    }
    Ok(applied(args.id.clone(), store::delete(tx, run, actor, manage == Manage::Any, &args.id)?))
}

/// Every role may list (Core and Manager see all monitors, spec §2.1), including retained
/// delivery occurrences so amended post-admission evidence stays visible after expiry.
pub(crate) fn monitor_list(tx: &Transaction, run: &str, _args: ListArgs) -> Result<MonitorToolOutput> {
    Ok(MonitorToolOutput::Listed {
        monitors: store::list(tx, run)?,
        occurrences: store::list_occurrences(tx, run)?,
    })
}

/// The caller's `manage_monitors` grant, read from its entry in the applied agent set.
/// No applied set, or no entry for the caller (e.g. core), grants nothing beyond its own.
fn manage(tx: &Transaction, step: &StepContext<'_>) -> Result<Manage> {
    manage_for(tx, step.run, step.actor)
}

/// `actor`'s `manage_monitors` grant in `run`'s applied agent set.
pub(crate) fn manage_for(tx: &Transaction, run: &str, actor: &str) -> Result<Manage> {
    let granted = crate::profile_agents::store::active(tx, run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == actor))
        .is_some_and(|entry| entry.grants.manage_monitors);
    Ok(if granted { Manage::Any } else { Manage::OwnOnly })
}

fn parse<T: DeserializeOwned>(call: &ToolCall<'_>) -> Option<T> {
    serde_json::from_str(call.arguments).ok()
}

fn settle(output: Result<MonitorToolOutput>) -> Result<ToolDispatch> {
    output.and_then(|output| complete(&output))
}

fn create_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Some(args) = parse::<CreateArgs>(call) else { return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)) };
    match probe::create_gate(tx, step.run, step.actor, &args.id, &args.spec)? {
        Err(refusal) => settle(Ok(MonitorToolOutput::Refused { refusal })),
        Ok(Gate::Approval { command, owner }) => probe::propose(tx, step, call, ProbeOp::Create, &args.id, &args.spec, command, owner),
        Ok(Gate::Direct) => settle(monitor_create(tx, step.run, step.actor, args)),
    }
}

fn update_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Some(args) = parse::<CreateArgs>(call) else { return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)) };
    let manage = manage(tx, step)?;
    match probe::update_gate(tx, step.run, step.actor, manage, &args.id, &args.spec)? {
        Err(refusal) => settle(Ok(MonitorToolOutput::Refused { refusal })),
        Ok(Gate::Approval { command, owner }) => probe::propose(tx, step, call, ProbeOp::Update, &args.id, &args.spec, command, owner),
        Ok(Gate::Direct) => settle(monitor_update_with_cause(tx, step.run, step.actor, manage, args, Some(step.cause))),
    }
}

fn delete_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Some(args) = parse(call) else { return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)) };
    let manage = manage(tx, step)?;
    settle(monitor_delete(tx, step.run, step.actor, manage, args))
}

fn list_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Some(args) = parse(call) else { return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)) };
    settle(monitor_list(tx, step.run, args))
}

pub(crate) const CREATE: LaneTool = LaneTool {
    name: "monitor_create",
    description: "Create a monitor you own: a typed condition over a source, evaluated by the ticker with no model call. You are woken with an input when it fires. A probe source runs a command and needs the user's approval first. Probes observe; they never build, run benchmarks or write files. A probe runs read-only and offline in a sandbox with PATH=/usr/bin:/bin, may write only /dev/null, and runs for at most 2 seconds. Failures record the exit status and stderr tail. The first failure and any quarantine wake the owner. Use command_run for builds, benchmarks and anything that writes.",
    parameters: CREATE_SCHEMA,
    handler: create_handler,
};

pub(crate) const UPDATE: LaneTool = LaneTool {
    name: "monitor_update",
    description: "Replace the spec of monitor `id`. Identical updates are a no-op that preserve state; schedule or presentation edits preserve delivery state; source or condition edits reset the evaluation baseline. Another agent's monitor needs the manage_monitors grant.",
    parameters: CREATE_SCHEMA,
    handler: update_handler,
};

pub(crate) const DELETE: LaneTool = LaneTool {
    name: "monitor_delete",
    description: "Delete monitor `id`. Another agent's monitor needs the manage_monitors grant.",
    parameters: DELETE_SCHEMA,
    handler: delete_handler,
};

pub(crate) const LIST: LaneTool = LaneTool {
    name: "monitor_list",
    description: "List every monitor in this run with its owner, state and approval.",
    parameters: LIST_SCHEMA,
    handler: list_handler,
};

/// Monitor tools are offered on every surface (including `ToolSurface::Workspace` and public
/// runs with `subagents` off) whenever the caller's role class grants them.
pub(crate) fn is_monitor_tool(name: &str) -> bool {
    [CREATE.name, UPDATE.name, DELETE.name, LIST.name].contains(&name)
}

const DELETE_SCHEMA: &str = r#"{"type":"object","properties":{"id":{"type":"string"}},"required":["id"],"additionalProperties":false}"#;
const LIST_SCHEMA: &str = r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#;

/// `{id, spec}`; every tagged enum is a closed union of `{"type": <variant>, ...}` objects.
pub(crate) const CREATE_SCHEMA: &str = r#"{"type":"object","properties":{
"id":{"type":"string"},
"spec":{"type":"object","properties":{
 "source":{"anyOf":[
  {"type":"object","properties":{"type":{"enum":["panel","job"]},"id":{"type":"string"}},"required":["type","id"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"glyph"},"stream":{"type":"string"}},"required":["type","stream"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"hillclimb"},"run":{"type":"string"}},"required":["type","run"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"journal"},"kind":{"type":"string"}},"required":["type","kind"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"file"},"glob":{"type":"string","description":"Workspace-relative file path or glob (e.g. Queue.jsonl, logs/*.jsonl). Exposes fields and counts: files, bytes, lines, non_empty_lines, unique_lines, records."}},"required":["type","glob"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"probe"},"command":{"type":"string","description":"Print one JSON object to stdout. Put numeric threshold metrics under fields, for example {\"fields\":{\"queue_depth\":5}}. Use queue_depth as the condition field. Top-level metric keys are rejected."}},"required":["type","command"],"additionalProperties":false}
 ]},
 "condition":{"anyOf":[
  {"type":"object","properties":{"type":{"enum":["changed","shape_changed","finished","failed"]}},"required":["type"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"outcome"},"disposition":{"enum":["completed","cancelled","failed","in_doubt"]}},"required":["type","disposition"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"stale"},"after_ms":{"type":"integer","minimum":0}},"required":["type","after_ms"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"threshold"},"field":{"type":"string"},"op":{"enum":["gt","ge","lt","le"]},"value":{"type":"number"}},"required":["type","field","op","value"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"new_best"},"field":{"type":"string"},"better":{"enum":["higher","lower"]}},"required":["type","field","better"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"regressed"},"field":{"type":"string"},"better":{"enum":["higher","lower"]},"by":{"type":"number"}},"required":["type","field","better","by"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"rate"},"field":{"type":"string"},"low":{"type":"number"},"high":{"type":"number"}},"required":["type","field","low","high"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"count"},"kind":{"type":"string"},"at_least":{"type":"integer","minimum":0}},"required":["type","kind","at_least"],"additionalProperties":false}
 ]},
 "every":{"anyOf":[
  {"type":"object","properties":{"type":{"const":"on_commit"}},"required":["type"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"interval"},"ms":{"type":"integer","minimum":1}},"required":["type","ms"],"additionalProperties":false}
 ]},
 "debounce_ms":{"type":"integer","minimum":0},
 "cooldown_ms":{"type":"integer","minimum":0},
 "on_fire":{"type":"object","properties":{"badge":{"anyOf":[
  {"type":"object","properties":{"type":{"const":"none"}},"required":["type"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"panel"},"id":{"type":"string"}},"required":["type","id"],"additionalProperties":false}
 ]}},"required":["badge"],"additionalProperties":false},
 "expires":{"anyOf":[
  {"type":"object","properties":{"type":{"enum":["run_end","after_fire"]}},"required":["type"],"additionalProperties":false},
  {"type":"object","properties":{"type":{"const":"at"},"at_ms":{"type":"integer","minimum":0}},"required":["type","at_ms"],"additionalProperties":false}
 ]},
 "retention":{"enum":["run_scoped","pinned"]}
},"required":["source","condition","every","debounce_ms","cooldown_ms","on_fire","expires","retention"],"additionalProperties":false}},
"required":["id","spec"],"additionalProperties":false}"#;
