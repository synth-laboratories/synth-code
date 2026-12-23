//! How a profile agent's advice turn settles (SYN-6469).
//!
//! Contract: a profile agent (the role [`super::delivery::turn_role`] resolved from the
//! applied agent set) acts through its typed tools: `queue_to` steers Core, `notify_user`
//! and `panel_update` reach the user. Its final reply is prose and completes the advice
//! row. The legacy decision JSON ([`super::PROMPT`]) is asked of, and parsed for, the
//! legacy anonymous `side` actor only. A profile agent that still answers in that
//! legacy shape delivered nothing: its steer never reached Core. That is a typed,
//! journaled fault, never a silent Done.
use serde::Deserialize;
use serde::de::IgnoredAny;

/// The closed set of ways a profile agent's advice reply can settle.
#[derive(Debug, PartialEq, Eq)]
pub(super) enum AgentReply {
    /// Prose, or no final text after a tool-only turn: the agent acted (or chose not to)
    /// through its tools. Completes the row.
    Acted,
    /// The legacy decision JSON. Nothing in it was delivered.
    LegacyDecision(LegacyFields),
}

/// Which legacy decision fields the off-contract reply carried, for the fault detail.
#[derive(Debug, PartialEq, Eq)]
pub(super) struct LegacyFields {
    /// A non-null `steer` value: the steer that was not delivered.
    pub(super) steer: bool,
    pub(super) notify: Notify,
}

/// The reply's `notify` as it was sent.
#[derive(Debug, PartialEq, Eq)]
pub(super) enum Notify {
    Value(bool),
    /// `notify` missing or null.
    Absent,
    /// `notify` present with a non-boolean value.
    NotBoolean,
    /// The decision was cut off before it could be read whole. // lane:roles
    Unreadable,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum NotifyField {
    Bool(bool),
    Other(IgnoredAny),
}

/// The fault code a legacy-shaped profile-agent reply fails its advice row with.
pub(super) const UNROUTED_DECISION: &str = "advice_decision_unrouted";

/// Any of the legacy decision keys marks the shape; a value of any JSON type counts
/// (the trial's `visual` was an object). A non-object or prose fails to deserialize.
#[derive(Deserialize)]
struct LegacyShape {
    summary: Option<IgnoredAny>,
    steer: Option<IgnoredAny>,
    visual: Option<IgnoredAny>,
    notify: Option<NotifyField>,
}

/// The reply body with one surrounding markdown code fence removed, if present.
fn unfenced(text: &str) -> &str {
    let trimmed = text.trim();
    let Some(body) = trimmed
        .strip_prefix("```")
        .and_then(|rest| rest.strip_suffix("```"))
    else {
        return trimmed;
    };
    body.split_once('\n').map_or(body, |(_, rest)| rest).trim()
}

pub(super) fn classify(final_text: Option<&str>) -> AgentReply {
    let Some(text) = final_text else {
        return AgentReply::Acted;
    };
    match serde_json::from_str::<LegacyShape>(unfenced(text)) {
        Ok(shape) => shape.fields().or_else(|| embedded(text)), // lane:roles
        Err(_) => embedded(text), // lane:roles
    }
    .map_or(AgentReply::Acted, AgentReply::LegacyDecision)
}

const STEER_KEY: &str = "\"steer\"";

impl LegacyShape {
    /// The legacy fields this object carried; `None` when it carries none of the keys.
    fn fields(self) -> Option<LegacyFields> {
        let legacy = self.summary.is_some() || self.steer.is_some() || self.visual.is_some() || self.notify.is_some();
        legacy.then(|| LegacyFields {
            steer: self.steer.is_some(),
            notify: match self.notify {
                Some(NotifyField::Bool(value)) => Notify::Value(value),
                Some(NotifyField::Other(_)) => Notify::NotBoolean,
                None => Notify::Absent,
            },
        })
    }
}

/// lane:roles (SYN-6469 limit, sa15): a legacy decision *steer* inside prose ("Here is my
/// decision: {...}"), or cut off before its closing brace, delivered nothing either. Scan each
/// `{`: the first whole object carrying a non-null `steer` is the decision; an object that runs
/// to the end of the reply unclosed is a truncated decision when it names `steer`. Only the
/// steer counts here, so prose quoting tool output (a `summary` field) still completes.
fn embedded(text: &str) -> Option<LegacyFields> {
    for (start, _) in text.match_indices('{') {
        let rest = &text[start..];
        match serde_json::Deserializer::from_str(rest).into_iter::<LegacyShape>().next() {
            Some(Ok(shape)) => {
                if let Some(fields) = shape.fields().filter(|fields| fields.steer) {
                    return Some(fields);
                }
            }
            Some(Err(error)) if error.is_eof() => return truncated(rest),
            Some(Err(_)) | None => (),
        }
    }
    None
}

/// A decision object cut off at the end of the reply: legacy when it names a non-null `steer`.
fn truncated(rest: &str) -> Option<LegacyFields> {
    (rest.contains(STEER_KEY) && !rest.contains("\"steer\":null"))
        .then_some(LegacyFields { steer: true, notify: Notify::Unreadable })
}

impl LegacyFields {
    pub(super) fn detail(&self) -> String {
        format!(
            "profile agent advice turn returned the legacy decision JSON (steer: {}, notify: {}); \
             agents act through queue_to, notify_user and panel_update, so nothing in it was delivered",
            if self.steer { "present" } else { "null" },
            match self.notify {
                Notify::Value(true) => "true",
                Notify::Value(false) => "false",
                Notify::Absent => "absent",
                Notify::NotBoolean => "not_boolean",
                Notify::Unreadable => "unreadable", // lane:roles
            },
        )
    }
}

/// The live trial's reply (SYN-6469): legacy shape, `visual` as an object.
#[cfg(test)]
pub(super) const TRIAL_REPLY: &str = r#"{"summary":"Grade 13: public-split only, no held-out paired CI.","steer":"Do not promote grade 13. Require a held-out paired run with a CI above zero before any promotion.","visual":{"decision_note":"grade 13: public-split only; held-out paired CI MISSING"},"notify":false}"#;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_shapes_are_faults_and_prose_is_acted() {
        assert_eq!(
            classify(Some(TRIAL_REPLY)),
            AgentReply::LegacyDecision(LegacyFields { steer: true, notify: Notify::Value(false) })
        );
        let fenced = format!("```json\n{TRIAL_REPLY}\n```");
        assert!(matches!(classify(Some(&fenced)), AgentReply::LegacyDecision(_)));
        assert_eq!(
            classify(Some(r#"{"summary":"ok","steer":null,"visual":"decision_note","notify":false}"#)),
            AgentReply::LegacyDecision(LegacyFields { steer: false, notify: Notify::Value(false) })
        );
        assert_eq!(classify(Some("Queued: don't promote; add held-out worlds.")), AgentReply::Acted);
        assert_eq!(
            classify(Some(r#"{"summary":"ok","notify":true}"#)),
            AgentReply::LegacyDecision(LegacyFields { steer: false, notify: Notify::Value(true) })
        );
        assert_eq!(
            classify(Some(r#"{"summary":"ok","notify":"yes"}"#)),
            AgentReply::LegacyDecision(LegacyFields { steer: false, notify: Notify::NotBoolean })
        );
        assert_eq!(classify(Some(r#"{"unrelated":1}"#)), AgentReply::Acted);
        assert_eq!(classify(None), AgentReply::Acted);
    }

    /// lane:roles (sa15): the SYN-6469 limit. A decision wrapped in prose, or cut off before
    /// its end, is a fault too; prose with braces or an unrelated object still acts.
    #[test]
    fn wrapped_and_truncated_decisions_are_faults() {
        let wrapped = format!("Here is my decision:\n{TRIAL_REPLY}\nThat is all.");
        assert_eq!(
            classify(Some(&wrapped)),
            AgentReply::LegacyDecision(LegacyFields { steer: true, notify: Notify::Value(false) }),
            "a decision wrapped in prose completed as prose"
        );
        let (cut, _) = TRIAL_REPLY.split_at(TRIAL_REPLY.len() / 2);
        assert_eq!(
            classify(Some(cut)),
            AgentReply::LegacyDecision(LegacyFields { steer: true, notify: Notify::Unreadable }),
            "a truncated decision completed as prose"
        );
        assert_eq!(classify(Some("Set {x} to 1 and rerun; queued to core.")), AgentReply::Acted);
        assert_eq!(classify(Some(r#"Monitor spec: {"source":"jobs"} is live."#)), AgentReply::Acted);
        assert_eq!(classify(Some("Unclosed {brace with no keys")), AgentReply::Acted);
        // Quoted tool output with a `summary` (nested or not) is not a decision.
        assert_eq!(classify(Some(r#"Read it: {"unrelated":{"summary":"x"}} and queued to core."#)), AgentReply::Acted);
        assert_eq!(classify(Some(r#"glyph_summarize said {"summary":"loss flat"}"#)), AgentReply::Acted);
    }
}
