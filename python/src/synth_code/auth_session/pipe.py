"""Private-pipe NDJSON & companion RPC adapter for `auth-session`."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from typing import Any, BinaryIO

from ..limits import LIMITS
from .schema import (
    AuthContractError,
    AuthOperation,
    CancelRequest,
    FinalAuthEvent,
    FundingKind,
    ReasonCategory,
    RetryAction,
    parse_request,
)
from .service import AuthSessionService

__all__ = [
    "dispatch_companion_auth_session",
    "run_pipe_operation",
    "serve_pipe_session",
    "service_for_local",
]


def _encode_line(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def _contract_error_event(error: AuthContractError) -> dict[str, Any]:
    return FinalAuthEvent(
        operation=AuthOperation.STATUS,
        authenticated=False,
        inference_grant="contract_refused",
        effective_model_eligibility=[],
        funding=FundingKind.NONE,
        reason_category=ReasonCategory.RETRY_LATER,
        retry_action=RetryAction.RETRY,
        ready=False,
        detail=error.detail,
    ).model_dump(mode="json")


def run_pipe_operation(
    raw_input: bytes,
    writer: BinaryIO,
    *,
    service: AuthSessionService | None = None,
) -> int:
    """Execute one single-shot `auth-session` request and stream NDJSON events to `writer`."""
    if len(raw_input) > LIMITS.stdio_frame_bytes_max:
        writer.write(
            _encode_line(
                _contract_error_event(
                    AuthContractError("frame_too_large", "Auth session request exceeds frame size limit.")
                )
            )
        )
        writer.flush()
        return 2

    try:
        decoded = json.loads(raw_input.decode("utf-8"))
        request = parse_request(decoded)
    except (ValueError, UnicodeDecodeError) as error:
        err = error if isinstance(error, AuthContractError) else AuthContractError(
            "invalid_json", "Auth session request must be valid JSON."
        )
        writer.write(_encode_line(_contract_error_event(err)))
        writer.flush()
        return 2

    active_service = service or AuthSessionService()
    write_lock = threading.Lock()

    def _emit(event: dict[str, Any]) -> None:
        with write_lock:
            writer.write(_encode_line(event))
            writer.flush()

    try:
        final = active_service.execute(request, emit=_emit)
    except AuthContractError as error:
        _emit(_contract_error_event(error))
        return 2
    _emit(final.model_dump(mode="json"))
    return 0


def serve_pipe_session(
    reader: BinaryIO,
    writer: BinaryIO,
    *,
    service: AuthSessionService | None = None,
) -> None:
    """Serve a short-lived multi-frame NDJSON private pipe (supports concurrent `begin` + `cancel`)."""
    active_service = service or AuthSessionService()
    write_lock = threading.Lock()
    workers: list[threading.Thread] = []
    cap = LIMITS.stdio_frame_bytes_max

    def _emit(event: dict[str, Any]) -> None:
        with write_lock:
            writer.write(_encode_line(event))
            writer.flush()

    while True:
        raw = reader.readline(cap + 1)
        if not raw:
            break
        if len(raw) > cap or not raw.endswith(b"\n"):
            _emit(
                _contract_error_event(
                    AuthContractError("frame_too_large", "Auth session request frame is invalid or too large.")
                )
            )
            break
        try:
            decoded = json.loads(raw.decode("utf-8"))
            request = parse_request(decoded)
        except (ValueError, UnicodeDecodeError) as error:
            err = error if isinstance(error, AuthContractError) else AuthContractError(
                "invalid_json", "Auth session request must be valid JSON."
            )
            _emit(_contract_error_event(err))
            continue

        if isinstance(request, CancelRequest):
            final = active_service.cancel(request)
            _emit(final.model_dump(mode="json"))
            continue

        def _run(req: Any = request) -> None:
            try:
                final = active_service.execute(req, emit=_emit)
            except AuthContractError as error:
                _emit(_contract_error_event(error))
                return
            _emit(final.model_dump(mode="json"))

        worker = threading.Thread(target=_run, daemon=True)
        workers.append(worker)
        worker.start()

    for worker in workers:
        worker.join(timeout=LIMITS.oauth_http_timeout_seconds)
    # The caller is gone. A browser sign-in it started must not wait on without it.
    active_service.cancel_all()
    for worker in workers:
        worker.join(timeout=LIMITS.oauth_http_timeout_seconds)


def service_for_local(local: Any) -> AuthSessionService:
    """Return or initialize a shared `AuthSessionService` attached to a companion `Local` context."""
    existing = getattr(local, "auth_session_service", None)
    if isinstance(existing, AuthSessionService):
        return existing
    service = AuthSessionService()
    local.auth_session_service = service
    return service


def dispatch_companion_auth_session(local: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Companion RPC entrypoint (`auth-session`) returning redacted events plus the final result."""
    if not isinstance(arguments, Mapping):
        raise ValueError("invalid_arguments")
    request = parse_request(arguments)
    service = service_for_local(local)
    streamed: list[dict[str, Any]] = []
    final = service.execute(request, emit=streamed.append)
    result = final.model_dump(mode="json")
    if streamed:
        result["events"] = streamed
    return result
