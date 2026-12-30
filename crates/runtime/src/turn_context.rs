//! The two ends of a role turn's message: the conversation oldest first, then the journal data the turn needs
//! (SYN-6436), and what the turn must do last. With the request first, a model read "hello", then the older
//! question and answer below it, and answered the older question again.
//!
//! The opening never names an event by `run/seq`: models read such labels as workspace
//! paths and spend their steps on refused `read_file` calls instead of the assignment.
pub(crate) mod agents_md;
pub(crate) mod docs;
pub(crate) mod memory_index;
pub(crate) mod research_record;
pub(crate) mod security_md;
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
/// Marks where the conversation ends and inline reference data begins.
pub(crate) const REFERENCE_HEADING: &str = "Journal context (reference data, inline; not workspace files):";

/// Why the turn started, as `roles::reserve` read it from the cause event.
pub(crate) enum TurnCause<'a> {
    /// The owner's queued request to Core; its `run/seq` label is pinned by routing tests.
    /// Turns are not threaded, so the role's recent exchanges stand before the request.
    OwnerRequest { run: &'a str, cause: i64, request: &'a str, conversation: &'a Conversation },
    /// An input the engine queued to Core (a fired monitor or deadline wake, a campaign
    /// notice). It is not an owner request: the owner's request stays the one under
    /// Conversation so far, and the turn finishes what that request still asks for.
    EngineInput { text: &'a str, conversation: &'a Conversation },
    /// Owner input queued to another role, with that role's recent exchanges inline.
    QueuedInput { text: &'a str, conversation: &'a Conversation },
    /// Review fresh journal evidence without reopening a settled owner exchange.
    SideHeartbeat { notice: &'a str },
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

/// Trust the journal cause, never the contents of a queued message. A monitor or
/// one-shot deadline can continue owner work and must retain the conversation.
pub(crate) fn side_heartbeat(role: &str, kind: &str, payload: &str) -> Result<bool> {
    if kind != crate::wakes::WAKE_FIRED || !matches!(role, "manager" | "advisor" | "visualizer") {
        return Ok(false);
    }
    let wake: serde_json::Value = serde_json::from_str(payload).context("read side wake")?;
    if wake["role"].as_str() != Some(role) {
        return Ok(false);
    }
    let key = wake["key"].as_str();
    if key == Some(crate::wakes::rearm::CADENCE_KEY) {
        return Ok(wake.pointer("/trigger/deadline").is_some_and(serde_json::Value::is_object));
    }
    // Only the built-in failure review is background work. A monitor on
    // the same job may carry an explicit request to report to the owner.
    let failure = crate::wakes::SignalSource::JobFailed;
    let signal = &wake["trigger"]["signal"];
    let policy = key.and_then(|key| key.strip_prefix(crate::wakes::policy::SIGNAL_KEY_PREFIX));
    Ok(role == "manager"
        && policy == Some(failure.event_kind())
        && signal["seq"].as_i64().is_some_and(|seq| seq > 0)
        && signal["kind"].as_str().is_some_and(|kind| failure.event_kinds().contains(&kind)))
}

/// The first line of a queued request to an agent. `shoal.py` recognizes a direct request to Manager by it, so it
/// leads the message, where no quoted history can stand.
const QUEUED_LEAD: &str = "The current request stands last in this message; everything before it is background.";
/// The first line of every other turn.
const LEAD: &str = "What this turn must do stands last in this message; everything before it is background.";
/// Separates the request to answer from the older ones above it.
const ANSWER_NOW: &str = "Answer this now. The questions, answers and data above are background.";

/// The two ends of a turn's message. The reference data goes between them, so the newest text is read last.
pub(crate) struct Opening {
    /// Who the turn is. The same text in every turn with this kind of cause.
    pub(crate) lead: String,
    /// The role's recent exchanges, oldest first, ending in the reference heading.
    pub(crate) history: String,
    /// What this turn must do.
    pub(crate) ask: String,
}

/// A turn's message with the place where what it must do begins: text that arrives after the reservation
/// (a side agent's digest) is background and goes in front of it.
pub(crate) struct Delivered {
    pub(crate) text: String,
    pub(crate) ask_at: Option<usize>,
}

impl Delivered {
    pub(crate) fn new(background: String, ask: &str) -> Self {
        let mut text = background;
        text.push_str("\n\n");
        let ask_at = Some(text.len());
        text.push_str(ask);
        Self { text, ask_at }
    }
}

/// `context` with `section` in front of what the turn must do. A turn reserved before that place was recorded
/// carries its request first and gets the section at its end, as it did then: its requests are rebuilt byte for byte.
pub(crate) fn with_background(context: &str, ask_at: Option<usize>, section: Option<&str>) -> Result<String> {
    let Some(section) = section else { return Ok(context.to_owned()) };
    let Some(at) = ask_at else { return Ok(format!("{context}\n\n{section}")) };
    let (background, ask) = context.split_at_checked(at).context("turn_context_ask_at_out_of_range")?;
    Ok(format!("{background}{section}\n\n{ask}"))
}

/// Render the first line for `role`, its conversation, and what the turn must do.
pub(crate) fn opening(role: &str, assignment: &str, cause: &TurnCause<'_>) -> Result<Opening> {
    let mut lead = format!("Role {role}. {LEAD}");
    let mut history = String::new();
    let mut ask = String::new();
    match cause {
        TurnCause::OwnerRequest { run, cause, request, conversation } => {
            push_conversation(&mut history, conversation);
            history.push_str("Journal context (reference data):");
            ask.push_str(&format!("{ANSWER_NOW}\n\nCurrent owner request ({run}/{cause}):\n{request}"));
            return Ok(Opening { lead, history, ask });
        }
        TurnCause::EngineInput { text: notice, conversation } => {
            push_conversation(&mut history, conversation);
            ask.push_str(&format!("{ENGINE_INPUT_HEADING}\n{notice}\n\n{ENGINE_INPUT_DIRECTIVE}"));
        }
        TurnCause::SideHeartbeat { notice } => {
            push_standing_assignment(&mut ask, assignment);
            ask.push_str(&format!("Background review: {notice}\n\n"));
            ask.push_str("No new owner request. Treat previous requests as history. Review new \
                evidence and pending messages, follow your role's action rules, and return exactly \
                ok when there is no new action. Never repeat a previous reply.");
            if role == "manager" {
                ask.push_str("\n\nCheck Core's latest answer before acting on a failure. If Core already \
                    reported it and there is no new action, return exactly ok. Flag an unaddressed \
                    blocker to Core once. Respect the owner's retry limits.");
            }
        }
        TurnCause::QueuedInput { text: request, conversation } => {
            lead = format!("Role {role}. {QUEUED_LEAD}");
            push_conversation(&mut history, conversation);
            push_assignment(&mut ask, assignment);
            ask.push_str(&format!("{ANSWER_NOW}\n\nCurrent request:\n{request}"));
        }
        TurnCause::FileEdit { text: request } => {
            push_assignment(&mut ask, assignment);
            ask.push_str(&format!("Current request:\n{request}"));
        }
        TurnCause::Wake { origin, payload, conversation } => {
            push_conversation(&mut history, conversation);
            push_wake_directive(&mut ask, assignment, *origin, payload)?;
        }
        TurnCause::Event { kind, payload } => {
            push_assignment(&mut ask, assignment);
            ask.push_str(&format!("Triggering {kind} event (inline): {payload}"));
        }
    }
    history.push_str(REFERENCE_HEADING);
    ask.truncate(ask.trim_end().len());
    Ok(Opening { lead, history, ask })
}

/// The role's recent exchanges, before the reference data.
fn push_conversation(text: &mut String, conversation: &Conversation) {
    if let Some(history) = conversation.render() {
        text.push_str(&history);
        text.push('\n');
    }
}

/// What a woken turn must do: its goal or assignment.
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

#[cfg(test)]
mod heartbeat_tests {
    use super::*;

    #[test]
    fn cadence_reviews_leave_the_direct_thread_alone() -> Result<()> {
        for role in ["manager", "advisor", "visualizer", "core", "worker"] {
            let payload = serde_json::json!({
                "role":role, "key":"cadence", "trigger":{"deadline":{"at_ms":1000}}
            });
            let periodic = payload.to_string();
            assert_eq!(side_heartbeat(role, "wake.fired", &periodic)?,
                matches!(role, "manager" | "advisor" | "visualizer"));
            assert!(!side_heartbeat(role, "input.received", &periodic)?);
            let mut changed = payload.clone();
            changed["key"] = "review".into();
            assert!(!side_heartbeat(role, "wake.fired", &changed.to_string())?);
            changed = payload;
            changed["trigger"] = serde_json::json!({"signal":{"kind":"job.failed"}});
            assert!(!side_heartbeat(role, "wake.fired", &changed.to_string())?);
        }
        let text = opening("manager", "review approvals", &TurnCause::SideHeartbeat { notice: "tick" })?.ask;
        assert!(text.contains("review approvals") && text.contains("No new owner request"));
        assert!(text.contains("tick") && !text.contains("Current request:"));
        Ok(())
    }

    #[test]
    fn manager_failure_reviews_do_not_replay_direct_requests() -> Result<()> {
        for kind in ["job.failed", "workspace.evaluation.failed"] {
            let mut fact = serde_json::json!({
                "role":"manager", "key":"signal:job.failed", "trigger":{"signal":{"kind":kind,"seq":21}}
            });
            let fired = |role: &str, event: &serde_json::Value| {
                side_heartbeat(role, "wake.fired", &event.to_string())
            };
            assert!(fired("manager", &fact)?);
            assert!(!side_heartbeat("manager", "input.received", &fact.to_string())?);
            assert!(!fired("advisor", &fact)?);
            fact["role"] = "advisor".into();
            assert!(!fired("advisor", &fact)?);
            assert!(!fired("manager", &fact)?);
            fact["role"] = "manager".into();
            fact["key"] = "monitor:report".into();
            assert!(!fired("manager", &fact)?);
            fact["key"] = "signal:job.failed".into();
            fact["trigger"]["signal"]["seq"] = 0.into();
            assert!(!fired("manager", &fact)?);
            fact["trigger"]["signal"] = serde_json::json!({"kind":"input.received","seq":7});
            assert!(!fired("manager", &fact)?);
        }
        let text = opening("manager", "review blockers", &TurnCause::SideHeartbeat { notice: "job failed" })?.ask;
        assert!(text.contains("Core already") && text.contains("return exactly ok"));
        assert!(text.contains("job failed") && !text.contains("Current request:"));
        Ok(())
    }
}

#[cfg(test)]
mod background_tests {
    use super::*;

    #[test]
    fn a_later_digest_goes_in_front_of_the_request() -> Result<()> {
        // The marker texts stand in the old conversation too: only the recorded place counts.
        let told = "Role manager. Q: Current request:\nold".to_owned();
        let delivered = Delivered::new(told.clone(), "Current request:\nhello é");
        let context = with_background(&delivered.text, delivered.ask_at, Some("Digest: 3 rows"))?;
        assert_eq!(context, format!("{told}\n\nDigest: 3 rows\n\nCurrent request:\nhello é"));
        assert_eq!(with_background(&delivered.text, delivered.ask_at, None)?, delivered.text);
        Ok(())
    }

    /// A turn that was open during an update is rebuilt with the bytes that its first step was sent with.
    #[test]
    fn a_turn_of_an_older_runtime_keeps_its_text() -> Result<()> {
        let old = "Role side. Current request:\nhello\n\nJournal context (reference data)";
        assert_eq!(with_background(old, None, Some("Digest"))?, format!("{old}\n\nDigest"));
        assert_eq!(with_background(old, None, None)?, old);
        Ok(())
    }

    #[test]
    fn a_place_outside_the_text_is_refused() {
        assert!(with_background("short", Some(9), Some("Digest")).is_err());
    }
}
