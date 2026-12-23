//! lane:refusecause: the typed refusal an effect adapter returned, carried to core and the TUI.
//!
//! The research effect process answers a refused effect with the plugin refusal shape
//! (`synth_code_plugins/_sdk/backend_process.py` `BackendRefused.payload`: code, stage, cause).
//! Delivery keeps it typed so core's `function_call_output` and the `effect.refused` fact both
//! say why, e.g. `workspace_evaluator_refused` / `evaluate` / `evaluator_exit_1: ... Exec format error`.
//! The cause is bounded ([`TOOL_REFUSAL_CAUSE_CHARS_MAX`]) to one printable line; the adapter's
//! full reply stays in the fact's `detail`.
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::Refusal;
use engine_core::limits::TOOL_REFUSAL_CAUSE_CHARS_MAX;
use serde::{Deserialize, Serialize};
use std::fmt;

/// Longest code or stage name accepted from an adapter (a snake_case identifier).
const NAME_CHARS_MAX: usize = 64;
/// Marks a cause cut at [`TOOL_REFUSAL_CAUSE_CHARS_MAX`].
const ELLIPSIS: char = '…';

/// A refusal an effect adapter reported: what refused, at which stage, and why.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct EffectRefusal {
    pub(crate) code: String,
    pub(crate) stage: String,
    pub(crate) cause: String,
}

#[derive(Deserialize)]
struct AdapterRefusal {
    code: String,
    stage: String,
    cause: String,
}

impl EffectRefusal {
    /// Decode an adapter's refusal reply; `None` when it is not the typed shape (named absence:
    /// the caller then reports the generic delivery code).
    pub(crate) fn from_adapter(reply: &str) -> Option<Self> {
        let wire: AdapterRefusal = serde_json::from_str(reply).ok()?;
        (name(&wire.code) && name(&wire.stage)).then(|| Self {
            code: wire.code,
            stage: wire.stage,
            cause: bounded_cause(&wire.cause),
        })
    }
}

fn name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= NAME_CHARS_MAX
        && value.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

/// One printable line: control characters and runs of whitespace become one space, then the
/// text is cut at [`TOOL_REFUSAL_CAUSE_CHARS_MAX`] characters (the last one an ellipsis).
pub(crate) fn bounded_cause(raw: &str) -> String {
    let line = raw
        .split(|c: char| c.is_whitespace() || c.is_control())
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if line.chars().count() <= TOOL_REFUSAL_CAUSE_CHARS_MAX {
        return line;
    }
    let mut cut: String = line.chars().take(TOOL_REFUSAL_CAUSE_CHARS_MAX - 1).collect();
    cut.push(ELLIPSIS);
    cut
}

/// The research adapter refused an approved effect; `detail` is its full reply.
#[derive(Debug)]
pub(crate) struct ResearchRefused {
    pub(crate) refusal: Option<EffectRefusal>,
    pub(crate) detail: String,
}

impl fmt::Display for ResearchRefused {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "research_effect_refused: {}", self.detail)
    }
}

impl std::error::Error for ResearchRefused {}

/// The [`ResearchRefused`] display prefix; a refused effect's stored failure starts with it.
const RESEARCH_REFUSED_PREFIX: &str = "research_effect_refused: ";

impl ResearchRefused {
    /// lane:followups. The refusal behind a refused effect's stored failure text (its own
    /// [`fmt::Display`]), so a later read of the effect answers typed, not `command_failed`.
    /// `None` for any other failure text.
    pub(crate) fn from_failure(failure: &str) -> Option<Self> {
        let detail = failure.strip_prefix(RESEARCH_REFUSED_PREFIX)?;
        Some(Self { refusal: EffectRefusal::from_adapter(detail), detail: detail.to_owned() })
    }
}

/// Closed mapping from stored file-delivery refusal failure text back to its typed, non-retryable
/// domain [`Refusal`], preserving wire parity when a refused effect is replayed.
fn stored_file_refusal(failure: &str) -> Option<Refusal> {
    let (code, failed_check) = match failure {
        "plugin_grant_revoked" => (DomainRefusalCode::PluginGrantRevoked, "active_plugin_binding_matches"),
        "target_revision_conflict" => (DomainRefusalCode::TargetRevisionConflict, "target_revision_matches"),
        "target_already_exists" => (DomainRefusalCode::TargetAlreadyExists, "target_absent"),
        "expected_revision" => (DomainRefusalCode::ExpectedRevision, "expected_revision_provided"),
        "target_not_found" => (DomainRefusalCode::TargetNotFound, "target_exists"),
        "target_access_denied" => (DomainRefusalCode::TargetAccessDenied, "target_access_granted"),
        "target_symlink_denied" => (DomainRefusalCode::TargetSymlinkDenied, "target_is_not_symlink"),
        "bounded_regular_file_required" => (DomainRefusalCode::BoundedRegularFileRequired, "regular_file"),
        _ => return None,
    };
    Some(code.required(None, failed_check))
}

/// lane:followups. The error a refused effect answers with, from its stored failure text: a
/// [`ResearchRefused`] or typed file-delivery [`Refusal`] (encoded typed on the wire by
/// `gateway::response`) when recognized, else the text as is.
pub(crate) fn refused_error(failure: &str) -> anyhow::Error {
    if let Some(refused) = ResearchRefused::from_failure(failure) {
        anyhow::Error::new(refused)
    } else if let Some(refused) = stored_file_refusal(failure) {
        anyhow::Error::new(refused)
    } else {
        anyhow::anyhow!("{failure}")
    }
}

/// lane:followups. The daemon's answer to a command whose effect the research adapter refused:
/// `{ok:false, error, code: research_effect_refused, refusal?: {code, stage, cause}}`. The
/// cause is bounded; the full adapter reply stays in the `effect.refused` fact.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub(crate) struct RefusedAnswer {
    ok: bool,
    error: String,
    code: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    refusal: Option<AnsweredRefusal>,
}

/// The adapter's refusal on the answer, marked not retryable: the effect is settled refused,
/// so retrying the execute answers the same refusal.
#[derive(Debug, PartialEq, Eq, Serialize)]
struct AnsweredRefusal {
    #[serde(flatten)]
    refusal: EffectRefusal,
    retryable: bool,
}

/// The wire code of a research refusal (`ToolRefusalCode::ResearchEffectRefused`).
pub(crate) const RESEARCH_EFFECT_REFUSED: &str = "research_effect_refused";

impl RefusedAnswer {
    pub(crate) fn of(refused: &ResearchRefused) -> Self {
        let error = match &refused.refusal {
            Some(refusal) => format!("{RESEARCH_EFFECT_REFUSED}: {} at {}: {}", refusal.code, refusal.stage, refusal.cause),
            None => format!("{RESEARCH_EFFECT_REFUSED}: {}", bounded_cause(&refused.detail)),
        };
        let refusal = refused.refusal.clone().map(|refusal| AnsweredRefusal { refusal, retryable: false });
        Self { ok: false, error, code: RESEARCH_EFFECT_REFUSED, refusal }
    }
}

/// The typed refusal an error carries, when an adapter reported one.
pub(crate) fn of_error(error: &anyhow::Error) -> Option<EffectRefusal> {
    error.downcast_ref::<ResearchRefused>().and_then(|refused| refused.refusal.clone())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn adapter_reply_decodes_to_a_bounded_printable_refusal() -> anyhow::Result<()> {
        let long = format!("evaluator_exit_1: Traceback\n\x1b[31m  {}\tOSError: [Errno 8] Exec format error", "x".repeat(400));
        let reply = serde_json::json!({"service":"plugins","code":"workspace_evaluator_refused","stage":"evaluate","cause":long});
        let Some(refusal) = EffectRefusal::from_adapter(&reply.to_string()) else {
            anyhow::bail!("typed refusal");
        };
        assert_eq!((refusal.code.as_str(), refusal.stage.as_str()), ("workspace_evaluator_refused", "evaluate"));
        assert_eq!(refusal.cause.chars().count(), TOOL_REFUSAL_CAUSE_CHARS_MAX);
        assert!(refusal.cause.starts_with("evaluator_exit_1: Traceback [31m"), "{}", refusal.cause);
        assert!(refusal.cause.ends_with(ELLIPSIS));
        assert!(!refusal.cause.chars().any(char::is_control));
        assert_eq!(bounded_cause("evaluator_exit_1:  short\n"), "evaluator_exit_1: short");
        Ok(())
    }

    /// lane:followups guard: a refused effect's stored failure (the error's own display)
    /// decodes back to the typed refusal, and the answer carries code, stage and bounded cause.
    /// Dropping `from_failure`'s decode (refusal: None) fails the second assertion.
    #[test]
    fn stored_failure_answers_with_the_typed_refusal() -> anyhow::Result<()> {
        let reply = serde_json::json!({"code":"workspace_evaluator_refused","stage":"evaluate","cause":"evaluator_exit_1:\n Exec format error"});
        let refused = ResearchRefused { refusal: EffectRefusal::from_adapter(&reply.to_string()), detail: reply.to_string() };
        let Some(decoded) = ResearchRefused::from_failure(&refused.to_string()) else {
            anyhow::bail!("own display decodes");
        };
        assert_eq!(decoded.refusal, refused.refusal);
        let answer = serde_json::to_value(RefusedAnswer::of(&decoded))?;
        assert_eq!(
            answer,
            serde_json::json!({"ok":false,"code":"research_effect_refused",
                "error":"research_effect_refused: workspace_evaluator_refused at evaluate: evaluator_exit_1: Exec format error",
                "refusal":{"code":"workspace_evaluator_refused","stage":"evaluate","cause":"evaluator_exit_1: Exec format error","retryable":false}})
        );
        assert!(ResearchRefused::from_failure("effect_refused").is_none());
        // The delivery path rebuilds its error from the stored text: it must still downcast.
        let rebuilt = refused_error(&refused.to_string());
        assert_eq!(of_error(&rebuilt), refused.refusal, "the rebuilt error lost its typed refusal");
        assert_eq!(refused_error("effect_refused").to_string(), "effect_refused");
        let Some(untyped_refused) = ResearchRefused::from_failure("research_effect_refused: boom") else {
            anyhow::bail!("prefix");
        };
        let untyped = serde_json::to_value(RefusedAnswer::of(&untyped_refused))?;
        assert_eq!(untyped, serde_json::json!({"ok":false,"code":"research_effect_refused","error":"research_effect_refused: boom"}));
        Ok(())
    }

    #[test]
    fn stored_file_refusal_decodes_identically_to_typed_non_retryable_refusal() -> anyhow::Result<()> {
        let original = DomainRefusalCode::TargetRevisionConflict.required(None, "target_revision_matches");
        let rebuilt = refused_error(&original.to_string());
        let decoded = rebuilt
            .downcast_ref::<Refusal>()
            .ok_or_else(|| anyhow::anyhow!("expected typed Refusal on replay"))?;
        assert_eq!(serde_json::to_value(decoded)?, serde_json::to_value(&original)?);
        assert!(!decoded.retryable);

        let exists = DomainRefusalCode::TargetAlreadyExists.required(None, "target_absent");
        let rebuilt_exists = refused_error(&exists.to_string());
        let decoded_exists = rebuilt_exists
            .downcast_ref::<Refusal>()
            .ok_or_else(|| anyhow::anyhow!("expected target_already_exists Refusal"))?;
        assert_eq!(serde_json::to_value(decoded_exists)?, serde_json::to_value(&exists)?);
        assert!(refused_error("unknown_plain_failure").downcast_ref::<Refusal>().is_none());
        Ok(())
    }

    #[test]
    fn untyped_or_unnamed_replies_are_named_absence() {
        for reply in ["", "not json", r#"{"code":"x"}"#, r#"{"code":"Bad Code","stage":"evaluate","cause":"c"}"#] {
            assert_eq!(EffectRefusal::from_adapter(reply), None, "{reply}");
        }
    }
}
