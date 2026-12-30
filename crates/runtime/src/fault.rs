use serde::{Deserialize, Serialize};
use std::borrow::Cow;
use std::fmt;

macro_rules! fault_codes {
    ($($variant:ident => ($code:literal, $label:literal)),+ $(,)?) => {
        #[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
        pub enum FaultCode {
            $(#[serde(rename = $code)] $variant),+
        }

        impl FaultCode {
            pub fn name(self) -> &'static str {
                match self { $(Self::$variant => $code),+ }
            }

            pub(crate) fn label(self) -> &'static str {
                match self { $(Self::$variant => $label),+ }
            }
        }
    };
}

fault_codes! {
    JournalUnavailable => ("journal_unavailable", "Journal temporarily unavailable"),
    JournalFailed => ("journal_failed", "Journal operation failed"),
    RequestTransport => ("request_transport", "Daemon request read failed"),
    CommandFailed => ("command_failed", "Daemon command failed"),
    EffectWorkerUnavailable => ("effect_worker_unavailable", "Effect worker could not start"),
    AdapterTransport => ("adapter_transport", "Provider adapter communication failed"),
    AdapterProtocol => ("adapter_protocol", "Invalid provider adapter frame"),
    PolicyConfigInvalid => ("policy_config_invalid", "Invalid policy configuration: missing or invalid [temper.permissions] section"),
    AgentToolNotAvailable => ("agent_tool_not_available", "Native agent tools are retired"),
    OutputBudgetExceeded => ("output_budget_exceeded", "Turn output budget exhausted"),
    // Retired 2026-12-11 (turns have no step limit): nothing produces it; earlier journals decode.
    StepBudgetExhausted => ("step_budget_exhausted", "Turn step limit reached"),

    AdapterStart => ("adapter_start", "Could not start provider adapter"),
    AdapterExited => ("adapter_exited", "Provider adapter exited unsuccessfully"),
    Deadline => ("deadline", "Turn timed out"),
    QueueDeadlineExceeded => ("queue_deadline_exceeded", "Shoal queue wait expired"),
    Incomplete => ("incomplete", "Provider returned an incomplete result"),
    DaemonRestarted => ("daemon_restarted", "Harness restarted during the turn"),
    CancelRequested => ("cancel_requested", "Turn stopped"),
    Interrupted => ("interrupted", "Provider interrupted the turn"),
    Quota => ("quota", "Provider allowance exhausted"),
    SideRouteBudgetExhausted => ("side_route_budget_exhausted", "Side-agent inference is paused"),
    SignedOut => ("signed_out", "Sign in required"),
    AccessDenied => ("access_denied", "Provider access denied"),
    ProviderUnavailable => ("provider_unavailable", "Provider unavailable"),
    // The service took the request and cannot say whether it answered. Its usage is uncertain, so
    // after the bounded repeats of `step_transport`, which end at the first output, only the owner asks again.
    AnswerLost => ("answer_lost", "Answer lost"),
    // A settled answer that the output limit cut, again after the turn went on from the first one.
    OutputLimitReached => ("output_limit_reached", "The answer was too long"),
    // A failure without a code of ours. `ProviderFault::words` says what is known about it.
    ProviderError => ("provider_error", "The model service failed"),
    UpstreamProviderFundingUnavailable => ("upstream_provider_funding_unavailable", "Upstream provider funding unavailable"),
    UpstreamProviderSpendLimitExceeded => ("upstream_provider_spend_limit_exceeded", "Upstream provider spend limit reached"),
    ProviderDisconnected => ("provider_disconnected", "Provider connection closed"),
    ProviderProtocol => ("provider_protocol", "Invalid provider response"),
    ProviderStartFailed => ("provider_start_failed", "Could not start provider"),
    ImageProviderUnsupported => ("image_provider_unsupported", "Provider does not accept images"),
    ContextWindowExceeded => ("context_window_exceeded", "Provider context window exceeded"),
    EmptyStepOutputRecoveryExhausted => ("empty_step_output_recovery_exhausted", "Provider returned another empty response after continuing"),
    SessionBudgetExceeded => ("session_budget_exceeded", "Provider session budget exhausted"),
    UsageLimitExceeded => ("usage_limit_exceeded", "Provider usage limit exhausted"),
    ApiKeySpendLimitExceeded => ("api_key_spend_limit_exceeded", "Provider API key spend limit exhausted"),
    ProjectSpendLimitExceeded => ("project_spend_limit_exceeded", "Provider project spend limit exhausted"),
    OrganizationSpendLimitExceeded => ("organization_spend_limit_exceeded", "Provider organization spend limit exhausted"),
    RateLimitExceeded => ("rate_limit_exceeded", "Provider rate limit reached"),
    FlexUnavailable => ("flex_unavailable", "Provider flex service unavailable"),
    ServerOverloaded => ("server_overloaded", "Provider overloaded"),
    ModelNotFound => ("model_not_found", "Provider model unavailable"),
    // The person has not let this model get the project's text (`python/synth_code/model_access.py`). Nothing was sent.
    ModelNotAllowed => ("model_not_allowed", "Nothing was sent. This model needs your yes for this project: /model-access"),
    // The look for secrets in the finished request broke (`python/synth_code/outgoing.py`). Nothing was sent.
    SecretsUnchecked => ("secrets_unchecked", "Nothing was sent. The check for secrets broke. Send it again, or report it with /feedback"),
    ModelProviderMismatch => ("model_provider_mismatch", "Provider thread bound to another provider or model"),
    PolicyCapacityUnavailable => ("policy_capacity_unavailable", "Provider policy capacity unavailable"),
    CyberPolicy => ("cyber_policy", "Provider refused under its cyber policy"),
    BioPolicy => ("bio_policy", "Provider refused under its biology policy"),
    MisalignmentPolicyViolation => ("misalignment_policy_violation", "Provider refused under its misalignment policy"),
    TooManyDenials => ("too_many_denials", "Provider stopped after repeated denials"),
    InternalServerError => ("internal_server_error", "Provider internal error"),
    Unauthorized => ("unauthorized", "Provider authorization required"),
    BadRequest => ("bad_request", "Provider rejected the request"),
    ThreadRollbackFailed => ("thread_rollback_failed", "Provider could not roll back the thread"),
    SandboxError => ("sandbox_error", "Provider sandbox failed"),
    InferenceHookDenied => ("inference_hook_denied", "Workspace inference hook denied the turn"),
    HttpConnectionFailed => ("http_connection_failed", "Provider HTTP connection failed"),
    ResponseStreamConnectionFailed => ("response_stream_connection_failed", "Provider response stream could not connect"),
    ResponseStreamDisconnected => ("response_stream_disconnected", "Provider response stream disconnected"),
    ResponseTooManyFailedAttempts => ("response_too_many_failed_attempts", "Provider exhausted stream retries"),
    ActiveTurnNotSteerable => ("active_turn_not_steerable", "Provider turn cannot accept steering"),
    // Legacy readers: journal rows written by the retired provider keep their
    // recorded codes. No live provider produces these.
    RetiredProviderOther => ("codex_other", "Retired provider reported another error"),
    RetiredProviderUnrecognized => ("unrecognized_codex_error", "Retired provider reported an unrecognized error"),
}

impl FaultCode {
    pub fn pauses_provider(self) -> bool {
        matches!(
            self,
            Self::Quota
                | Self::SessionBudgetExceeded
                | Self::UsageLimitExceeded
                | Self::ApiKeySpendLimitExceeded
                | Self::ProjectSpendLimitExceeded
                | Self::OrganizationSpendLimitExceeded
        )
    }

    pub fn is_refusal(self) -> bool {
        self.pauses_provider()
            || matches!(
                self,
                Self::SignedOut
                    | Self::SideRouteBudgetExhausted
                    | Self::UpstreamProviderFundingUnavailable
                    | Self::UpstreamProviderSpendLimitExceeded
                    | Self::AccessDenied
                    | Self::ModelProviderMismatch
                    | Self::ModelNotAllowed
                    | Self::SecretsUnchecked
                    | Self::Unauthorized
                    | Self::ContextWindowExceeded
                    | Self::CyberPolicy
                    | Self::BioPolicy
                    | Self::MisalignmentPolicyViolation
                    | Self::InferenceHookDenied
            )
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    Request,
    Admission,
    Journal,
    Adapter,
    Provider,
    Settlement,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ProviderFault {
    pub code: FaultCode,
    pub stage: Stage,
    pub retryable: bool,
    pub upstream_status: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shoal_response_id: Option<String>,
    pub cause: String,
    /// The service's own sentence, when the adapter found it plain. It is only read for the label,
    /// which the journal keeps.
    #[serde(default, skip_serializing)]
    pub said: Option<String>,
}

impl ProviderFault {
    /// What a person reads. A code of ours has its own words; a failure without one says where it
    /// happened, and what the service said about it.
    fn words(&self) -> Cow<'static, str> {
        if self.code != FaultCode::ProviderError {
            return Cow::Borrowed(self.code.label());
        }
        let known = match self.stage {
            Stage::Request | Stage::Admission => "The model service did not take the request",
            Stage::Adapter => "The request to the model service failed",
            Stage::Provider if self.shoal_response_id.is_some() => "The model service failed while answering",
            Stage::Provider if matches!(self.upstream_status, Some(400..=499)) => {
                "The model service did not take the request"
            }
            Stage::Journal | Stage::Provider | Stage::Settlement => self.code.label(),
        };
        self.said.as_deref().map_or(Cow::Borrowed(known), |said| Cow::Owned(format!("{known}: {said}")))
    }
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct FaultIds {
    pub run: Option<String>,
    pub turn: Option<String>,
}

impl FaultIds {
    pub fn turn(run: &str, id: &str) -> Self {
        Self {
            run: Some(run.to_owned()),
            turn: Some(id.to_owned()),
        }
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct EngineFault {
    #[serde(flatten)]
    pub detail: ProviderFault,
    pub service: String,
    pub ids: FaultIds,
    pub label: Cow<'static, str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stderr_log: Option<String>,
    pub in_doubt: bool,
}

impl EngineFault {
    pub fn new(
        service: &str,
        stage: Stage,
        code: FaultCode,
        cause: impl Into<String>,
        ids: FaultIds,
    ) -> Self {
        Self::from_provider(
            service,
            ProviderFault {
                code,
                stage,
                retryable: code == FaultCode::JournalUnavailable,
                upstream_status: None,
                shoal_response_id: None,
                cause: cause.into(),
                said: None,
            },
            ids,
        )
    }

    pub fn from_provider(service: &str, detail: ProviderFault, ids: FaultIds) -> Self {
        Self {
            label: detail.words(),
            detail,
            service: service.to_owned(),
            ids,
            stderr_log: None,
            in_doubt: false,
        }
    }
}

impl fmt::Display for EngineFault {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.detail.code.name(), self.detail.cause)
    }
}
impl std::error::Error for EngineFault {}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum RefusalCode {
    WorkerCapacity,
    #[serde(rename = "invalid_frame")]
    FrameLimit,
    FrameTimeout,
    WatchTimeoutLimit,
    #[serde(rename = "unsupported_protocol")]
    ProtocolVersion,
    ViewerAccessDenied,
    InvalidRequest,
    UnsupportedServerRequest,
    ProviderApprovalLimit,
    SteeringBudgetExhausted,
    InputLimit,
    InputConflict,
    EditionUnavailable,
    #[serde(untagged)]
    Domain(crate::domain_refusal::DomainRefusalCode),
}

impl RefusalCode {
    fn name(self) -> &'static str {
        match self {
            Self::WorkerCapacity => "worker_capacity",
            Self::FrameLimit => "invalid_frame",
            Self::FrameTimeout => "frame_timeout",
            Self::WatchTimeoutLimit => "watch_timeout_limit",
            Self::ProtocolVersion => "unsupported_protocol",
            Self::ViewerAccessDenied => "viewer_access_denied",
            Self::InvalidRequest => "invalid_request",
            Self::UnsupportedServerRequest => "unsupported_server_request",
            Self::ProviderApprovalLimit => "provider_approval_limit",
            Self::SteeringBudgetExhausted => "steering_budget_exhausted",
            Self::InputLimit => "input_limit",
            Self::InputConflict => "input_conflict",
            Self::EditionUnavailable => "edition_unavailable",
            Self::Domain(code) => code.name(),
        }
    }
}

#[derive(Clone, Debug, Serialize)]
#[serde(untagged)]
pub enum CheckValue {
    Count(u64),
    Signed(i64),
    Decimal(f64),
    Flag(bool),
    Text(String),
}

#[derive(Clone, Debug, Serialize)]
pub struct Refusal {
    pub code: RefusalCode,
    pub stage: Stage,
    pub retryable: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub retry_after_ms: Option<u64>,
    pub failed_check: &'static str,
    pub expected: CheckValue,
    pub actual: CheckValue,
    pub ids: FaultIds,
}

impl Refusal {
    pub fn limit(
        code: RefusalCode,
        stage: Stage,
        failed_check: &'static str,
        expected: u64,
        actual: u64,
        ids: FaultIds,
    ) -> Self {
        Self {
            code,
            stage,
            retryable: false,
            retry_after_ms: None,
            failed_check,
            expected: CheckValue::Count(expected),
            actual: CheckValue::Count(actual),
            ids,
        }
    }

    pub fn capacity(limit: u32, actual: u32, run: &str, id: &str) -> Self {
        let mut refusal = Self::limit(
            RefusalCode::WorkerCapacity,
            Stage::Admission,
            "active_workers_lt",
            limit.into(),
            actual.into(),
            FaultIds::turn(run, id),
        );
        refusal.retryable = true;
        refusal.retry_after_ms = Some(250);
        refusal
    }
}

impl fmt::Display for Refusal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.code {
            RefusalCode::Domain(code) => f.write_str(code.label()),
            code => f.write_str(code.name()),
        }
    }
}
impl std::error::Error for Refusal {}

#[cfg(test)]
mod tests {
    use super::{EngineFault, FaultCode, FaultIds, ProviderFault};

    /// The fault as an adapter sends it, and what the runtime shows and journals for it.
    fn shown(wire: &str) -> anyhow::Result<serde_json::Value> {
        let detail: ProviderFault = serde_json::from_str(wire)?;
        Ok(serde_json::to_value(EngineFault::from_provider("inkling-2-mini", detail, FaultIds::default()))?)
    }

    #[test]
    fn a_lost_answer_has_its_own_words_and_holds_nothing_back() -> anyhow::Result<()> {
        let row = shown(r#"{"code":"answer_lost","stage":"provider","retryable":false,"upstream_status":null,"shoal_response_id":"resp_1","cause":"worker_execution_uncertain"}"#)?;
        assert_eq!(row["label"], "Answer lost");
        assert_eq!(row["code"], "answer_lost");
        assert_eq!(row["retryable"], false);
        // The owner may ask again at once: it is no refusal, and it pauses no provider.
        assert!(!FaultCode::AnswerLost.is_refusal() && !FaultCode::AnswerLost.pauses_provider());
        Ok(())
    }

    #[test]
    fn a_failure_without_a_code_says_where_it_happened_and_what_the_service_said() -> anyhow::Result<()> {
        for (facts, label) in [
            (r#""stage":"provider","upstream_status":null"#, "The model service failed"),
            (r#""stage":"provider","upstream_status":409"#, "The model service did not take the request"),
            (
                r#""stage":"provider","upstream_status":null,"shoal_response_id":"resp_1""#,
                "The model service failed while answering",
            ),
            (r#""stage":"admission","upstream_status":null"#, "The model service did not take the request"),
            (r#""stage":"adapter","upstream_status":null"#, "The request to the model service failed"),
            (
                r#""stage":"provider","upstream_status":null,"shoal_response_id":"resp_1","said":"Region is closed""#,
                "The model service failed while answering: Region is closed",
            ),
        ] {
            let row = shown(&format!(
                r#"{{"code":"provider_error","retryable":false,"cause":"region_closed: Region is closed",{facts}}}"#
            ))?;
            assert_eq!(row["label"], label);
            // Readers of older versions refuse a field they do not know.
            assert!(row.get("said").is_none(), "{row}");
        }
        // Words of our own are never mixed with the service's.
        let typed = shown(r#"{"code":"quota","stage":"provider","retryable":false,"upstream_status":402,"cause":"x","said":"Pay now"}"#)?;
        assert_eq!(typed["label"], "Provider allowance exhausted");
        Ok(())
    }

    #[test]
    fn scoped_funding_refusals_leave_the_provider_unpaused() {
        for (code, label) in [
            (FaultCode::SideRouteBudgetExhausted, "Side-agent inference is paused"),
            (
                FaultCode::UpstreamProviderFundingUnavailable,
                "Upstream provider funding unavailable",
            ),
            (
                FaultCode::UpstreamProviderSpendLimitExceeded,
                "Upstream provider spend limit reached",
            ),
        ] {
            assert!(code.is_refusal());
            assert!(!code.pauses_provider());
            assert_eq!(code.label(), label);
        }
    }

    #[test]
    fn retired_provider_fault_codes_still_decode() -> anyhow::Result<()> {
        for (code, expected) in [
            ("codex_other", FaultCode::RetiredProviderOther),
            ("unrecognized_codex_error", FaultCode::RetiredProviderUnrecognized),
        ] {
            let row = format!(
                r#"{{"code":"{code}","stage":"provider","retryable":false,"upstream_status":null,"cause":"legacy"}}"#
            );
            let fault: ProviderFault = serde_json::from_str(&row)?;
            assert_eq!(fault.code, expected);
            assert_eq!(fault.code.name(), code);
            assert!(!fault.code.is_refusal());
        }
        Ok(())
    }
}
