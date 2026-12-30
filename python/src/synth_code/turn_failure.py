"""Why a turn ended without an answer: the one sentence that the terminal, the Mac app and the pill show."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from .agent_incidents import SIGN_IN_NEEDED
from .home_paths import home_relative
from .provider_fault import REFUSALS, Code

__all__ = [
    "SERVICE_FAILED",
    "failed_turn",
    "fault_may_pass",
    "may_ask_again",
    "turn_failure_detail",
    "turn_failure_label",
    "turn_failure_meta",
]

SERVICE_FAILED: Final = "The model service failed"
# Runtimes before 0.0.7 recorded this label with `provider_error`. It named our code, not what happened.
_RETIRED_LABEL: Final = "Provider reported an untyped error"
# What the agent could not do for want of a sign-in is a state with its next step. Nothing is broken.
_QUIET: Final[Mapping[str, str]] = {Code.SIGNED_OUT: SIGN_IN_NEEDED}
# The runtime pauses the provider for these (`FaultCode::pauses_provider`, src/fault.rs), and the red row of that
# pause names the way on. The turn's own row stays quiet beside it.
_PAUSES_PROVIDER: Final = frozenset({
    Code.QUOTA, Code.SESSION_BUDGET_EXCEEDED, Code.USAGE_LIMIT_EXCEEDED, Code.API_KEY_SPEND_LIMIT_EXCEEDED,
    Code.PROJECT_SPEND_LIMIT_EXCEEDED, Code.ORGANIZATION_SPEND_LIMIT_EXCEEDED,
})
# The same question fails the same way until something else is changed.
_FAILS_AGAIN: Final = REFUSALS | {
    Code.BAD_REQUEST, Code.CANCEL_REQUESTED, Code.IMAGE_PROVIDER_UNSUPPORTED, Code.MODEL_NOT_FOUND,
    Code.PROVIDER_RETIRED, Code.TOO_MANY_DENIALS,
}
_CAUSE_WORDS: Final = {
    "session_turn_in_flight": "Inkling grant already has a turn in flight",
    "prior_call_in_flight": "Gateway reservation still settling a prior call",
    "rate_hold": "Gateway reservation still settling a prior call",
    "upstream_rate_limit_exceeded": "Upstream inference rate limit reached",
    "shoal_cancel_confirmed": "Shoal confirmed cancellation",
    "shoal_cancel_already_finished": "Shoal request already finished",
    "shoal_cancel_pending": "Shoal cancellation pending",
    "shoal_cancel_refused": "Shoal refused cancellation",
    "shoal_cancel_unconfirmed": "Shoal cancellation unconfirmed",
    "max_tool_calls_exceeded": "Inkling tool-call budget exhausted",
    "stdin write timed out": "Provider adapter timed out writing the step request",
    "owner_step_steering_reservation_changed": "Turn superseded while steering reservation changed",
    "provider_interpreter_required": "Provider Python interpreter is not configured",
    "model_dispatch_authorized": "Account plan is not eligible for this model — sign in to an eligible org or switch provider",
}


def _cause_word(cause: object) -> str | None:
    if not isinstance(cause, str):
        return None
    if (words := _CAUSE_WORDS.get(cause)) is not None:
        return words
    if cause == "shoal_budget_limit_exceeded":
        from .account_http import FreeUsageRefusal

        return FreeUsageRefusal.LEASE_CAP_REACHED.message
    return None
_CAUSE_PREFIX_RE: Final = re.compile(r"^(?:step_fault|step_adapter_(?:write|read|start|exit)|step_transport):\s*")
_IDLE_TIMEOUT_RE: Final = re.compile(r"^idle timeout after (\d+)s$", re.IGNORECASE)
_EXIT_STATUS_RE: Final = re.compile(r"exit status:\s*(\d+)")
_SIGNAL_RE: Final = re.compile(r"signal:\s*(\d+)")
_SECRET_REDACT_RE: Final = re.compile(
    r"(?i)((?:authorization\s*[:=]\s*)?bearer\s+[^\s'\",;]{4,}|(?:sk|pk|xai|ref|synth|ghp|gho|github_pat)[-_][A-Za-z0-9._-]{8,}|(?:api[_-]?key|authorization|token)\s*[:=]\s*['\"]?[^\s'\",;]{6,})"
)
_CAUSE_DETAIL_CHARS_MAX: Final = 320


def _redact_diagnostic(text: str) -> str:
    cleaned = " ".join(text.split())
    cleaned = _SECRET_REDACT_RE.sub("[redacted]", cleaned)
    if len(cleaned) > _CAUSE_DETAIL_CHARS_MAX:
        return cleaned[: _CAUSE_DETAIL_CHARS_MAX - 1].rstrip() + "…"
    return cleaned


def _permit_wait(fault: Mapping) -> int | None:
    """Recognize only the two runtime encodings of a permit expiry before dispatch."""
    if fault.get("upstream_status") is not None or fault.get("shoal_response_id"):
        return None
    cause = fault.get("cause")
    if not isinstance(cause, str):
        return None
    match fault.get("code"), fault.get("stage"):
        case Code.RATE_LIMIT_EXCEEDED, "adapter" if cause.startswith("rate_limit_exceeded: "):
            cause = cause.removeprefix("rate_limit_exceeded: ")
        case Code.QUEUE_DEADLINE_EXCEEDED, "admission":
            pass
        case _:
            return None
    wait = re.fullmatch(
        r"credential_admission_wait: the credential stayed busy for ([0-9]{1,9})ms "
        r"across [0-9]+ attempts; nothing was sent", cause,
    )
    return int(wait[1]) // 1000 if wait else None


def _diagnostic_fields(fault: Mapping) -> Mapping:
    """The older generic adapter fault set in_doubt even though a permit was never granted."""
    if fault.get("code") != Code.RATE_LIMIT_EXCEEDED or _permit_wait(fault) is None:
        return fault
    return dict(fault, code=Code.QUEUE_DEADLINE_EXCEEDED, stage="admission", in_doubt=False,
                cause=fault["cause"].removeprefix("rate_limit_exceeded: "))


def _typed_transport_label(fault: Mapping) -> str | None:
    """Classify runtime-authored adapter/transport causes without exposing arbitrary raw strings."""
    code = fault.get("code")
    raw_cause = fault.get("cause")
    if not isinstance(raw_cause, str):
        return None
    cause = _CAUSE_PREFIX_RE.sub("", raw_cause.strip())
    if not cause:
        return None
    if (words := _cause_word(cause)) is not None:
        return words
    if (code == Code.PROVIDER_PROTOCOL and fault.get("stage") == "provider"
            and fault.get("service") == "on-device"
            and raw_cause == "step_fault: empty_step_output: response carried no text and no function call"
            and fault.get("upstream_status") is None and not fault.get("shoal_response_id")):
        return "Local model returned no text or tool call"
    if (waited := _permit_wait(fault)) is not None:
        subject = "Local model busy" if fault.get("service") == "on-device" else "Provider slot busy"
        return f"{subject} · waited {waited} s"
    if (code == Code.QUEUE_DEADLINE_EXCEEDED and fault.get("stage") == "admission"
            and raw_cause in ("on_device_busy", "step_fault: on_device_busy") and fault.get("service") == "on-device"
            and fault.get("upstream_status") is None and not fault.get("shoal_response_id")):
        return "Local model busy · wait expired"
    if code == "adapter_transport" and "stdin write timed out" in cause.lower():
        return "Provider adapter timed out writing the step request"
    if code == "adapter_transport" and "broken pipe" in cause.lower():
        return "Provider adapter closed stdin before reading the request"
    if match := _IDLE_TIMEOUT_RE.fullmatch(cause):
        return f"Provider stream went silent after {match.group(1)}s"
    if code == "adapter_exited":
        if match := _EXIT_STATUS_RE.search(cause):
            return f"Provider adapter exited (status {match.group(1)})"
        if match := _SIGNAL_RE.search(cause):
            return f"Provider adapter killed (signal {match.group(1)})"
    return None


def _display_service(service: object, provider: str | None) -> str | None:
    for candidate in (service, provider):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def turn_failure_meta(
    fault: Mapping | None,
    *,
    model: str | None = None,
    provider: str | None = None,
) -> str | None:
    """Compact SynthStyle fault context line preserving service, stage, HTTP status, and uncertainty."""
    if not isinstance(fault, Mapping):
        return None
    fault = _diagnostic_fields(fault)
    parts: list[str] = []
    svc = _display_service(fault.get("service"), provider)
    if svc:
        parts.append(svc)
    if isinstance(model, str) and model.strip() and model.strip() != svc:
        parts.append(model.strip())
    stage = fault.get("stage")
    if isinstance(stage, str) and stage.strip():
        parts.append(stage.strip())
    status = fault.get("upstream_status")
    if type(status) is int and 100 <= status <= 599:
        parts.append(f"HTTP {status}")
    in_doubt = fault.get("in_doubt")
    if in_doubt is True:
        parts.append("in doubt")
    elif in_doubt is False and stage in {"request", "admission"}:
        parts.append("not sent")
    retryable = fault.get("retryable")
    if retryable is True:
        parts.append("retryable")
    elif retryable is False:
        parts.append("not retryable")
    return " · ".join(parts) if parts else None


def turn_failure_detail(
    fault: Mapping | None,
    *,
    model: str | None = None,
    provider: str | None = None,
) -> str | None:
    """Structured, secret-redacted SynthStyle diagnostic receipt for a failed provider turn."""
    if not isinstance(fault, Mapping):
        return None
    recorded = fault
    fault = _diagnostic_fields(fault)
    lines: list[str] = []
    code = fault.get("code")
    if isinstance(code, str) and code.strip():
        lines.append(f"Code:     {code.strip()}")
    stage = fault.get("stage")
    if isinstance(stage, str) and stage.strip():
        lines.append(f"Stage:    {stage.strip()}")
    svc = _display_service(fault.get("service"), provider)
    model_str = model.strip() if isinstance(model, str) and model.strip() else None
    if svc and model_str and model_str != svc:
        lines.append(f"Service:  {svc} · {model_str}")
    elif svc:
        lines.append(f"Service:  {svc}")
    elif model_str:
        lines.append(f"Model:    {model_str}")
    status = fault.get("upstream_status")
    if type(status) is int and 100 <= status <= 599:
        lines.append(f"Status:   HTTP {status}")
    custody_parts: list[str] = []
    if fault.get("in_doubt") is True:
        custody_parts.append("In doubt (upstream receipt unknown)")
    elif fault.get("in_doubt") is False:
        custody_parts.append("Settled locally (not sent)" if stage in {"request", "admission"} else "Settled")
    if fault.get("retryable") is True:
        custody_parts.append("Retryable")
    elif fault.get("retryable") is False:
        custody_parts.append("Not retryable")
    if custody_parts:
        lines.append(f"Custody:  {' · '.join(custody_parts)}")
    response_id = fault.get("shoal_response_id")
    if isinstance(response_id, str) and response_id.strip():
        lines.append(f"Response: {response_id.strip()}")
    cause = fault.get("cause")
    if isinstance(cause, str) and cause.strip():
        lines.append(f"Cause:    {_redact_diagnostic(cause)}")
    if fault is not recorded:
        lines.append("Legacy code: rate_limit_exceeded · adapter")
    stderr_log = fault.get("stderr_log")
    if isinstance(stderr_log, str) and stderr_log.strip():
        lines.append(f"Log:      {home_relative(Path(stderr_log.strip()))}")
    return "\n".join(lines) if lines else None


def fault_may_pass(code: str) -> bool:
    """The same question may be answered when it is asked again."""
    return code not in _FAILS_AGAIN


def may_ask_again(data: Mapping) -> bool:
    """A `turn.finished` payload of a turn that failed on the way, not one that was refused or stopped."""
    match data:
        case {"outcome": {"kind": "failed"}, "fault": {"code": str(code)}}:
            return fault_may_pass(code)
    return False


def failed_turn(data: Mapping) -> tuple[str, str]:
    """The colour and the words of a failed turn's row."""
    fault = data.get("fault")
    code = fault.get("code") if isinstance(fault, Mapping) else None
    if (quiet := _QUIET.get(code)) is not None:
        return "status", quiet
    return "status" if code in _PAUSES_PROVIDER else "error", turn_failure_label(data)


def turn_failure_label(data: Mapping) -> str:
    """The sentence for a `turn.finished` payload.

    The runtime's label is a sentence of its own for every code, so a code that this version does
    not know still reads as words.
    """
    fault = data.get("fault")
    if fault is not None:
        from .policy_config import classify_policy_fault

        policy_label = classify_policy_fault(fault)
        if policy_label is not None:
            return policy_label
        cause = fault.get("cause")
        if isinstance(cause, str) and (words := _cause_word(cause.removeprefix("step_fault: "))) is not None:
            return words
        if (typed := _typed_transport_label(fault)) is not None:
            return typed
        label = fault["label"]
        return SERVICE_FAILED if label == _RETIRED_LABEL else label
    # Older journals stored only the reason. Their cancellation label is kept
    # so replay preserves the status row shown when the turn originally stopped.
    reason = data.get("reason") or data.get("outcome")
    if reason == "cancel_requested":
        return "Turn stopped"
    return reason or "Turn did not complete"
