//! The opening of a role turn's context: what the turn must do comes first, and any
//! journal data the turn needs is rendered inline (SYN-6436).
//!
//! The opening never names an event by `run/seq`: models read such labels as workspace
//! paths and spend their steps on refused `read_file` calls instead of the assignment.
pub(crate) mod agents_md;
pub(crate) mod docs;
pub(crate) mod memory_index;
pub(crate) mod research_record;
pub(crate) mod shipped_docs;

use anyhow::{Context, Result};
use serde::Deserialize;

use crate::advice::facts::WakeOrigin;
use crate::turn_conversation::Conversation;

/// The heading of an engine-queued Core input: it names what the input is not.
pub(crate) const ENGINE_INPUT_HEADING: &str = "Engine notice (not a new owner request):";
/// What a Core turn does with an engine notice: carry on with the owner's request.
const ENGINE_INPUT_DIRECTIVE: &str = "Act on the notice. When it continues an owner request under Conversation \
so far, finish whatever that request still asks for (files to write or save included) before you report.";
/// Marks where the directive ends and inline reference data begins.
pub(crate) const REFERENCE_HEADING: &str = "Journal context (reference data, inline; not workspace files):";

/// Why the turn started, as `roles::reserve` read it from the cause event.
pub(crate) enum TurnCause<'a> {
    /// The owner's queued request to Core; its `run/seq` label is pinned by routing tests.
    /// Turns are not threaded, so the role's recent exchanges follow the request inline.
    OwnerRequest { run: &'a str, cause: i64, request: &'a str, conversation: &'a Conversation },
    /// An input the engine queued to Core (a fired monitor or deadline wake, a campaign
    /// notice). It is not an owner request: the owner's request stays the one under
    /// Conversation so far, and the turn finishes what that request still asks for.
    EngineInput { text: &'a str, conversation: &'a Conversation },
    /// Owner input queued to another role, with that role's recent exchanges inline.
    QueuedInput { text: &'a str, conversation: &'a Conversation },
    /// The core file-edit request; its reply is the whole new file, so no history.
    FileEdit { text: &'a str },
    /// A scheduled wake; the payload is the `wake.scheduled` fact, and the conversation
    /// is the role's recent exchanges, so the woken turn knows what it is continuing.
    Wake { origin: WakeOrigin, payload: &'a str, conversation: &'a Conversation },
    /// Any other cause event, delivered with its payload inline.
    Event { kind: &'a str, payload: &'a str },
}

/// The fields of a `wake.scheduled` payload that carry instructions for the woken turn.
#[derive(Deserialize)]
struct WakeBrief {
    #[serde(default)]
    goal: Option<String>,
    #[serde(default)]
    from: Option<String>,
}

/// Render the directive for `role` and the inline trigger data, ending in the reference heading.
pub(crate) fn opening(role: &str, assignment: &str, cause: &TurnCause<'_>) -> Result<String> {
    let mut text = format!("Role {role}. ");
    match cause {
        TurnCause::OwnerRequest { run, cause, request, conversation } => {
            text.push_str(&format!("Current owner request ({run}/{cause}):\n{request}\n\n"));
            push_conversation(&mut text, conversation);
            text.push_str("Journal context (reference data):");
            return Ok(text);
        }
        TurnCause::EngineInput { text: notice, conversation } => {
            text.push_str(&format!("{ENGINE_INPUT_HEADING}\n{notice}\n\n{ENGINE_INPUT_DIRECTIVE}\n\n"));
            push_conversation(&mut text, conversation);
        }
        TurnCause::QueuedInput { text: request, conversation } => {
            push_assignment(&mut text, assignment);
            text.push_str(&format!("Current request:\n{request}\n\n"));
            push_conversation(&mut text, conversation);
        }
        TurnCause::FileEdit { text: request } => {
            push_assignment(&mut text, assignment);
            text.push_str(&format!("Current request:\n{request}\n\n"));
        }
        TurnCause::Wake { origin, payload, conversation } => {
            push_wake_directive(&mut text, assignment, *origin, payload)?;
            push_conversation(&mut text, conversation);
        }
        TurnCause::Event { kind, payload } => {
            push_assignment(&mut text, assignment);
            text.push_str(&format!("Triggering {kind} event (inline): {payload}\n\n"));
        }
    }
    text.push_str(REFERENCE_HEADING);
    Ok(text)
}

/// The role's recent exchanges, after the directive and before the reference data.
fn push_conversation(text: &mut String, conversation: &Conversation) {
    if let Some(history) = conversation.render() {
        text.push_str(&history);
        text.push('\n');
    }
}

/// What a woken turn must do: its goal or assignment, before any conversation.
fn push_wake_directive(text: &mut String, assignment: &str, origin: WakeOrigin, payload: &str) -> Result<()> {
    match origin {
        // The node's goal is the whole task; the wake payload is scheduler bookkeeping.
        WakeOrigin::Delegated => push_assignment(text, assignment),
        WakeOrigin::Monitor | WakeOrigin::Message | WakeOrigin::Machine | WakeOrigin::Box => {
            let brief: WakeBrief = serde_json::from_str(payload).context("read scheduled wake brief")?;
            if let Some(goal) = brief.goal.as_deref().filter(|goal| !goal.is_empty()) {
                text.push_str(&format!("Your task now: {goal}\n\n"));
            }
            if let Some(from) = brief.from.as_deref() {
                text.push_str(&format!("This wake is a message from {from}.\n\n"));
            }
            push_standing_assignment(text, assignment);
        }
        // The advice prompt interprets the wake's grade data, so it stays inline.
        WakeOrigin::Advice => {
            push_assignment(text, assignment);
            text.push_str(&format!("Wake data (inline): {payload}\n\n"));
        }
    }
    Ok(())
}

fn push_assignment(text: &mut String, assignment: &str) {
    if !assignment.is_empty() {
        text.push_str(&format!("Your assignment: {assignment}\n\n"));
    }
}

fn push_standing_assignment(text: &mut String, assignment: &str) {
    if !assignment.is_empty() {
        text.push_str(&format!("Your standing assignment: {assignment}\n\n"));
    }
}
