//! The core tools a step carries only after Core opened their group.
//!
//! Every tool definition is part of every request. Most turns use none of the tools listed here,
//! and together they were two thirds of a first step's input. [`TOOL`] opens a group by name, and
//! `read_guide` opens the groups of the tools its guide tells Core to call. A group stays open for
//! the rest of the thread.
//!
//! What is open at a step is read from the calls that were answered before it, so a replayed step
//! rebuilds the same request. Dispatch and grants do not depend on it.

use anyhow::Result;
use rusqlite::{Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};
use std::collections::BTreeSet;

use crate::tool_registry::{FunctionTool, ToolDispatch, ToolRefusalCode, complete, refused};
use crate::turn_steps::StepKey;

pub(crate) const TOOL: &str = "open_tools";

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolGroup {
    Automations,
    Monitors,
    Scripts,
    Experiments,
    Glyph,
    Playbook,
}

impl ToolGroup {
    pub(crate) const ALL: [Self; 6] =
        [Self::Automations, Self::Monitors, Self::Scripts, Self::Experiments, Self::Glyph, Self::Playbook];

    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Automations => "automations",
            Self::Monitors => "monitors",
            Self::Scripts => "scripts",
            Self::Experiments => "experiments",
            Self::Glyph => "glyph",
            Self::Playbook => "playbook",
        }
    }

    pub(crate) const fn tools(self) -> &'static [&'static str] {
        match self {
            Self::Automations => &["temper_automation"],
            Self::Monitors => &["monitor_create", "monitor_update", "monitor_delete", "monitor_list"],
            Self::Scripts => &["script_launch", "script_result", "credential_list"],
            Self::Experiments => &[
                "grade_record", "run_bounded_comparison", "workspace_evaluate", "workspace_compare",
                "hillclimb_launch", "advance_review",
            ],
            Self::Glyph => &["glyph_mount", "glyph_summarize"],
            Self::Playbook => &["playbook_promote", "playbook_strike"],
        }
    }

    const fn purpose(self) -> &'static str {
        match self {
            Self::Automations => "run something on a schedule or as a chain of steps, and list, change or stop it",
            Self::Monitors => "wake later on a condition of a source or job",
            Self::Scripts => "run a script that needs the network, a named credential or money, and read its result",
            Self::Experiments => "record a measurement, evaluate or compare a policy, launch Hillclimb, advance a review",
            Self::Glyph => "summarize a source, or mount a panel for a staged Hillclimb launch",
            Self::Playbook => "promote or strike a playbook lesson",
        }
    }

    fn of(tool: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|group| group.tools().contains(&tool))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct OpenArgs {
    groups: Vec<ToolGroup>,
}

/// The groups `arguments` of a call to `name` opens; none for any other call or invalid arguments.
fn opened_by(name: &str, arguments: &str) -> Vec<ToolGroup> {
    match name {
        TOOL => serde_json::from_str::<OpenArgs>(arguments).map(|args| args.groups).unwrap_or_default(),
        crate::guides::TOOL => crate::guides::named_tools(arguments).into_iter().filter_map(ToolGroup::of).collect(),
        _ => Vec::new(),
    }
}

/// The groups open at `key`: opened by an earlier step of this turn, or before this turn began.
fn open(tx: &Transaction, key: &StepKey<'_>) -> Result<BTreeSet<ToolGroup>> {
    let mut statement = tx.prepare_cached(
        "SELECT c.name,c.arguments FROM turn_step_calls c
         JOIN turns t ON t.run=c.run AND t.id=c.turn AND t.role='core'
         JOIN turn_steps s ON s.run=c.run AND s.turn=c.turn AND s.step=c.step
         WHERE c.run=?1 AND c.name IN (?4,?5)
           AND ((c.turn=?2 AND c.step<?3) OR
                (c.turn<>?2 AND s.answered_seq<(SELECT seq FROM jobs WHERE run=?1 AND id=?2)))",
    )?;
    let rows = statement.query_map(params![key.run, key.turn, key.step, TOOL, crate::guides::TOOL], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?;
    let mut groups = BTreeSet::new();
    for row in rows {
        let (name, arguments) = row?;
        groups.extend(opened_by(&name, &arguments));
    }
    Ok(groups)
}

/// Take the tools of closed groups out of a Core step, and offer [`TOOL`] for the ones it may open.
pub(crate) fn offer(tx: &Transaction, key: &StepKey<'_>, tools: &mut Vec<FunctionTool>) -> Result<()> {
    let open = open(tx, key)?;
    let granted = |group: &ToolGroup| tools.iter().any(|tool| group.tools().contains(&tool.name));
    let closed: Vec<ToolGroup> =
        ToolGroup::ALL.into_iter().filter(|group| !open.contains(group) && granted(group)).collect();
    tools.retain(|tool| ToolGroup::of(tool.name).is_none_or(|group| open.contains(&group)));
    if !closed.is_empty() {
        tools.push(definition()?);
    }
    Ok(())
}

/// The same in every step, so opening one group does not change how the others are described.
pub(crate) fn definition() -> Result<FunctionTool> {
    use std::sync::OnceLock;
    static DESCRIPTION: OnceLock<String> = OnceLock::new();
    static SCHEMA: OnceLock<Box<RawValue>> = OnceLock::new();
    if SCHEMA.get().is_none() {
        let names: Vec<&str> = ToolGroup::ALL.into_iter().map(ToolGroup::as_str).collect();
        let _ = SCHEMA.set(to_raw_value(&serde_json::json!({
            "type": "object",
            "properties": {"groups": {"type": "array", "items": {"type": "string", "enum": names}}},
            "required": ["groups"],
            "additionalProperties": false,
        }))?);
    }
    let description = DESCRIPTION.get_or_init(|| {
        let mut text = String::from(
            "Add groups of tools to your next step. They stay for this thread. A tool named below can be called only after its group is open, so open the group first, alone.",
        );
        for group in ToolGroup::ALL {
            text.push_str(&format!("\n- {}: {} ({})", group.as_str(), group.purpose(), group.tools().join(", ")));
        }
        text
    });
    Ok(FunctionTool {
        kind: "function",
        name: TOOL,
        description,
        parameters: SCHEMA.get().ok_or_else(|| anyhow::anyhow!("open_tools_schema"))?,
        strict: true,
    })
}

/// The call itself changes nothing: the recorded call is what later steps read.
pub(crate) fn dispatch(arguments: &str) -> Result<ToolDispatch> {
    match serde_json::from_str::<OpenArgs>(arguments) {
        Ok(args) if !args.groups.is_empty() => complete(&serde_json::json!({
            "opened": args.groups,
            "tools": args.groups.iter().flat_map(|group| group.tools()).collect::<Vec<_>>(),
        })),
        _ => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

#[cfg(test)]
#[path = "tool_groups_tests.rs"]
mod tests;
