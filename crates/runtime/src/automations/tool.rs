//! `temper_automation`: how Core asks for an automation, and reads the ones there are.
use std::sync::OnceLock;

use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

use super::approval::{self, Op, Proposal};
use super::control;
use super::model::Definition;
use super::projection;
use super::store::{self, Automation};
use super::tick;
use super::zone::Zone;
use crate::effect_refusal::EffectRefusal;
use crate::tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with};

pub(crate) const TOOL_NAME: &str = "temper_automation";

const DESCRIPTION: &str = "Create, change or read automations: work this runtime does on its own, with every window closed. deploy, revise, pause, resume and remove put a card in front of the owner and do nothing until the owner approves it; you cannot approve one. validate checks a definition without a card. list and inspect read state, last run, next run, steps and history. Kinds: check (watch a source, act when a condition holds), schedule (five-field cron in an IANA time zone, or time_zone local for this computer's; missed says what to do about due times that passed while the computer slept: run_once or skip), event (act on each job, turn, source or monitor event), state_machine (move between named states on events, at most limit transitions), dag (run commands in order of need, with attempts). Actions: wake an agent with a note, run_command exactly as command_run would, or none. The approved card covers every command the automation will run, so write each in full. An automation that failed with command_outcome_unknown ran a command that may have finished before a crash; nothing of it runs again. Tell the owner to check what that command writes, then deploy it anew or remove it.";

const SCHEMA_HEAD: &str = r##"{"type":"object","properties":{
"action":{"type":"string","enum":["validate","deploy","revise","pause","resume","remove","list","inspect"]},
"automation_id":{"type":["string","null"],"description":"Letters, digits, - and _. Null for list."},
"label":{"type":["string","null"],"description":"The name the owner sees. Needed by validate, deploy and revise."},
"definition":{"anyOf":[{"type":"null"},
 {"type":"object","properties":{"type":{"const":"check"},"source":{"$ref":"#/$defs/source"},"condition":{"$ref":"#/$defs/condition"},"every":{"$ref":"#/$defs/every"},"cooldown_ms":{"type":"integer"},"then":{"$ref":"#/$defs/then"}},"required":["type","source","condition","every","cooldown_ms","then"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"schedule"},"cron":{"type":"string"},"time_zone":{"type":"string"},"missed":{"enum":["run_once","skip"]},"then":{"$ref":"#/$defs/then"}},"required":["type","cron","time_zone","missed","then"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"event"},"on":{"$ref":"#/$defs/event"},"then":{"$ref":"#/$defs/then"}},"required":["type","on","then"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"state_machine"},"initial":{"type":"string"},"states":{"type":"array","items":{"type":"object","properties":{"name":{"type":"string"},"terminal":{"type":"boolean"}},"required":["name","terminal"],"additionalProperties":false}},"transitions":{"type":"array","items":{"type":"object","properties":{"from":{"type":"string"},"on":{"$ref":"#/$defs/event"},"to":{"type":"string"},"then":{"$ref":"#/$defs/then"}},"required":["from","on","to","then"],"additionalProperties":false}},"limit":{"type":"integer"}},"required":["type","initial","states","transitions","limit"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"dag"},"steps":{"type":"array","items":{"type":"object","properties":{"id":{"type":"string"},"needs":{"type":"array","items":{"type":"string"}},"job":{"$ref":"#/$defs/job"},"attempts_max":{"type":"integer"}},"required":["id","needs","job","attempts_max"],"additionalProperties":false}},"then":{"$ref":"#/$defs/then"}},"required":["type","steps","then"],"additionalProperties":false}
]}},
"required":["action","automation_id","label","definition"],"additionalProperties":false,
"$defs":{
"job":{"type":"object","properties":{"argv":{"type":["array","null"],"items":{"type":"string"}},"command":{"type":["string","null"]},"cwd":{"type":"string"},"timeout_seconds":{"type":"integer"},"writes":{"type":"array","items":{"type":"string"},"description":"Literal paths, as in command_run."},"network":{"enum":["off","listed","on"]}},"required":["argv","command","cwd","timeout_seconds","writes","network"],"additionalProperties":false},
"then":{"anyOf":[
 {"type":"object","properties":{"type":{"const":"none"}},"required":["type"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"wake"},"role":{"type":"string"},"note":{"type":"string"}},"required":["type","role","note"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"run_command"},"job":{"$ref":"#/$defs/job"}},"required":["type","job"],"additionalProperties":false}]},
"event":{"anyOf":[
 {"type":"object","properties":{"type":{"const":"job_settled"},"outcome":{"enum":["any","completed","failed","cancelled"]}},"required":["type","outcome"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"turn_settled"},"role":{"type":"string"}},"required":["type","role"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"source_fact"},"source":{"type":"string"},"kind":{"type":"string"}},"required":["type","source","kind"],"additionalProperties":false},
 {"type":"object","properties":{"type":{"const":"monitor_fired"},"monitor_id":{"type":"string"}},"required":["type","monitor_id"],"additionalProperties":false}]},
"##;

/// `source`, `condition` and `every` are the monitor tool's own, so the two never differ.
#[derive(Deserialize)]
struct MonitorSchema<'a> {
    #[serde(borrow)]
    properties: MonitorProperties<'a>,
}

#[derive(Deserialize)]
struct MonitorProperties<'a> {
    #[serde(borrow)]
    spec: MonitorSpecSchema<'a>,
}

#[derive(Deserialize)]
struct MonitorSpecSchema<'a> {
    #[serde(borrow)]
    properties: SpecProperties<'a>,
}

#[derive(Deserialize, Serialize)]
struct SpecProperties<'a> {
    #[serde(borrow)]
    source: &'a serde_json::value::RawValue,
    #[serde(borrow)]
    condition: &'a serde_json::value::RawValue,
    #[serde(borrow)]
    every: &'a serde_json::value::RawValue,
}

static SCHEMA: OnceLock<String> = OnceLock::new();

pub(crate) fn definition() -> Result<FunctionTool> {
    let monitor: MonitorSchema<'_> = serde_json::from_str(crate::monitors::tools::CREATE_SCHEMA)?;
    let shared = serde_json::to_string(&monitor.properties.spec.properties)?;
    let shared = shared.strip_prefix('{').unwrap_or(&shared);
    let schema = SCHEMA.get_or_init(|| format!("{SCHEMA_HEAD}{shared}}}"));
    Ok(FunctionTool {
        kind: "function",
        name: TOOL_NAME,
        description: DESCRIPTION,
        parameters: serde_json::from_str(schema)?,
        strict: true,
    })
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Ask {
    Validate,
    Deploy,
    Revise,
    Pause,
    Resume,
    Remove,
    List,
    Inspect,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    action: Ask,
    automation_id: Option<String>,
    label: Option<String>,
    definition: Option<Definition>,
}

#[derive(Serialize)]
struct Valid<'a> {
    valid: bool,
    label: &'a str,
    definition: &'a Definition,
    next_run_ms: Option<i64>,
}

#[derive(Serialize)]
struct Listed {
    automations: Vec<projection::Row>,
}

fn refuse(refusal: EffectRefusal) -> Result<ToolDispatch> {
    Ok(refused_with(ToolRefusalCode::TemperAutomationRefused, refusal))
}

pub(crate) fn dispatch(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    use crate::wakes::ticker::{Observe, SystemObserver};
    dispatch_at(tx, step, call, SystemObserver.observed_ms())
}

pub(crate) fn dispatch_at(
    tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>, observed_ms: i64,
) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let args: Args = match serde_json::from_str(call.arguments) {
        Ok(args) => args,
        // Name the field, so the next call can fix it.
        Err(error) => return refuse(approval::refusal("automation_arguments_invalid", error.to_string())),
    };
    let Args { action, automation_id, label, definition } = args;
    let op = match action {
        Ask::List => return complete(&Listed { automations: projection::rows(tx, step.run, observed_ms)? }),
        Ask::Validate => {
            let (Some(label), Some(mut definition)) = (label, definition) else {
                return refuse(approval::refusal("automation_arguments_invalid", "validate needs label and definition"));
            };
            if let Err(refusal) = name_local_zone(&mut definition) {
                return refuse(refusal);
            }
            return match approval::check(tx, step.run, "preview", &label, &definition)? {
                Err(refusal) => refuse(refusal),
                Ok(()) => complete(&Valid {
                    valid: true,
                    label: &label,
                    next_run_ms: tick::first_due(&definition, observed_ms).map_err(anyhow::Error::msg)?,
                    definition: &definition,
                }),
            };
        }
        Ask::Inspect => None,
        Ask::Deploy => Some(Op::Deploy),
        Ask::Revise => Some(Op::Revise),
        Ask::Pause => Some(Op::Pause),
        Ask::Resume => Some(Op::Resume),
        Ask::Remove => Some(Op::Remove),
    };
    let Some(id) = automation_id.filter(|id| crate::journal::identifier(id)) else {
        return refuse(approval::refusal("automation_id_invalid", "automation_id: letters, digits, - and _"));
    };
    let Some(op) = op else {
        let found = projection::rows(tx, step.run, observed_ms)?.into_iter().find(|row| row.is(&id));
        return match found {
            Some(row) => complete(&row),
            None => refuse(approval::refusal("automation_not_found", id)),
        };
    };
    if let Some(waiting) = approval::proposed(tx, step, call)? {
        return Ok(waiting);
    }
    let stored = store::find(tx, step.run, &id)?;
    let revision = match approval::expected(op, stored.as_ref()) {
        Ok(revision) => revision,
        Err(code) => return refuse(approval::refusal(code, id)),
    };
    match proposal(tx, step, op, id, revision, label, definition, stored.and_then(Result::ok))? {
        Ok(proposal) => approval::propose(tx, step, call, &proposal),
        Err(refusal) => refuse(refusal),
    }
}

#[allow(clippy::too_many_arguments, reason = "the parts of one tool call and the row it names")]
fn proposal(
    tx: &Transaction<'_>, step: &StepContext<'_>, op: Op, id: String, revision: u32,
    label: Option<String>, definition: Option<Definition>, stored: Option<Automation>,
) -> Result<Result<Proposal, EffectRefusal>> {
    let (label, definition) = match (op, label, definition, stored) {
        (Op::Deploy | Op::Revise, Some(label), Some(mut definition), _) => {
            if let Err(refusal) = name_local_zone(&mut definition) {
                return Ok(Err(refusal));
            }
            if let Err(refusal) = approval::check(tx, step.run, &id, &label, &definition)? {
                return Ok(Err(refusal));
            }
            (label, definition)
        }
        (Op::Deploy | Op::Revise, ..) => {
            return Ok(Err(approval::refusal("automation_arguments_invalid", "deploy and revise need label and definition")));
        }
        (op, _, _, Some(item)) => {
            let action = match op {
                Op::Pause => control::Action::Pause,
                Op::Resume => control::Action::Resume,
                Op::Deploy | Op::Revise | Op::Remove => control::Action::Remove,
            };
            if let Err(code) = control::permitted(&item, action) {
                return Ok(Err(approval::refusal(code.name(), id)));
            }
            (item.label, item.definition)
        }
        (_, _, _, None) => return Ok(Err(approval::refusal("automation_not_found", id))),
    };
    Ok(Ok(Proposal { op, actor: step.actor.to_owned(), automation_id: id, revision, label, definition }))
}

/// `local` becomes this computer's zone by name, so the card and the schedule both say which.
fn name_local_zone(definition: &mut Definition) -> Result<(), EffectRefusal> {
    if let Definition::Schedule { time_zone, .. } = definition
        && time_zone == "local"
    {
        *time_zone = Zone::local_name()
            .ok_or_else(|| approval::refusal("automation_time_zone_invalid", "this computer's time zone has no name"))?;
    }
    Ok(())
}
