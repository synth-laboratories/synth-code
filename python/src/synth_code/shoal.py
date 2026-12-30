"""One admitted Responses turn using a pre-scoped customer session."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import select
import ssl
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from time import monotonic, time
from urllib import error, parse, request

try:
    import certifi
except ImportError:
    certifi = None  # type: ignore[assignment]

from .accounting import receipt_accounting
from .limits import LIMITS
from .provider_problem import GRANT_ENDED, GrantCode
from .shoal_stream import (
    PROGRESS_DELTAS,
    IncompleteResponse,
    ResponseCursor,
    ShoalError,
    StreamInterrupted,
    require_served_model,
    response_body,
    without_credential,
)
from .step_images import is_picture_output

__all__ = [
    "CUSTODY_POLL_SECONDS",
    "AttemptCustodyLost",
    "FunctionCall",
    "LeaseRoute",
    "RetryState",
    "SameOrigin",
    "ShoalError",
    "StepInvalid",
    "StepInvalidCode",
    "StepRole",
    "function_calls",
    "infer_step",
    "infer_turn",
    "opener",
    "refusal_code",
    "request_step",
    "request_turn",
    "resend_after_renewal",
    "response_body",
    "step_body",
    "step_idempotency_key",
    "step_messages",
    "supervisor_custody",
    "tls_context",
    "turn_conversation_key",
]

# The runtime owns the total adapter deadline. Let a queued response stay quiet
# on the socket longer than a short connect-style timeout would allow.
SOCKET_IDLE_TIMEOUT_SECONDS = LIMITS.provider_socket_idle_timeout_seconds
SHOAL_PROVIDER = "inkling-2-mini"
STEP_MODEL = "inkling-2-mini"


class AttemptCustodyLost(RuntimeError):
    """Supervising runtime custody ended before an outbound provider POST."""

    code = "attempt_custody_lost"

    def __init__(self, reason: str = "supervisor_custody_lost") -> None:
        self.reason = reason
        super().__init__(f"{self.code}: {reason}")


class RetryState(StrEnum):
    """Observed backoff phase reported while waiting to retry an unstarted provider call."""

    ADMISSION_BACKOFF = "admission_backoff"
    UPSTREAM_THROTTLE = "upstream_throttle"


def _stream_fd(stream: object) -> int | None:
    fileno = getattr(stream, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, ValueError):
        return None
    return fd if type(fd) is int and fd >= 0 else None


def _inspect_peer_fd(fd: int, *, explicit: bool) -> int | None | bool:
    """Return `fd` if it is a pipe or socket to poll, `None` to ignore, or `False` if closed."""
    if fd < 0:
        return False if explicit else None
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return False if explicit else None
    return fd if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) else None


def supervisor_custody(
    *,
    parent_pid: int | None = None,
    stdin_fd: int | None = None,
    stdout_fd: int | None = None,
    watch_stdio: bool = False,
) -> Callable[[], bool]:
    """Build a non-blocking liveness probe tied to the supervising process and its stdio pipes."""
    expected_ppid = os.getppid() if parent_pid is None else parent_pid
    candidates: list[tuple[int, bool]] = []
    if stdin_fd is not None:
        candidates.append((stdin_fd, True))
    elif watch_stdio and (resolved := _stream_fd(sys.stdin)) is not None:
        candidates.append((resolved, False))
    if stdout_fd is not None:
        candidates.append((stdout_fd, True))
    elif watch_stdio and (resolved := _stream_fd(sys.stdout)) is not None:
        candidates.append((resolved, False))
    watched: list[int] = []
    for fd, explicit in candidates:
        inspected = _inspect_peer_fd(fd, explicit=explicit)
        if inspected is False:
            return lambda: False
        if type(inspected) is int:
            watched.append(inspected)
    watched_fds = tuple(watched)
    if expected_ppid <= 0 or (parent_pid is not None and parent_pid == 1 and not watched_fds):
        return lambda: False
    disconnect_mask = select.POLLHUP | select.POLLERR | select.POLLNVAL

    def held() -> bool:
        if os.getppid() != expected_ppid:
            return False
        for fd in watched_fds:
            try:
                poller = select.poll()
                poller.register(fd, select.POLLHUP | select.POLLERR)
                events = poller.poll(0)
            except OSError:
                return False
            if any(revents & disconnect_mask for _, revents in events):
                return False
        return True

    return held


def _require_custody(has_custody: Callable[[], bool]) -> None:
    if not has_custody():
        raise AttemptCustodyLost()


def _utc_timestamp(epoch_seconds: float) -> str:
    return (
        datetime.fromtimestamp(epoch_seconds, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _sleep_with_custody(
    delay: float,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    has_custody: Callable[[], bool],
    slice_seconds: float | None = None,
) -> None:
    """Sleep `delay` seconds in bounded slices, re-checking custody before and after each slice."""
    _require_custody(has_custody)
    if delay <= 0:
        return
    bound = CUSTODY_POLL_SECONDS if slice_seconds is None else slice_seconds
    if not math.isfinite(bound) or bound <= 0:
        raise ValueError("custody poll slice must be positive and finite")
    end = clock() + delay
    while True:
        _require_custody(has_custody)
        left = end - clock()
        if left <= 0:
            return
        step = min(left, bound)
        before = clock()
        sleep(step)
        if clock() <= before:
            end -= step


class SameOrigin(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Inference credential redirect refused")


@cache
def tls_context() -> ssl.SSLContext:
    """Verify servers against certifi's bundle when installed, else system trust store.

    SSL_CERT_FILE adds the certificates of an organization's own network. The installer names it
    and sign-in reads it, so without it here a person could sign in and then reach nothing.
    """
    if certifi is None:
        return ssl.create_default_context()
    context = ssl.create_default_context(cafile=certifi.where())
    own = os.environ.get("SSL_CERT_FILE")
    if own and os.path.isfile(own):  # OpenSSL also passes over a name without a file.
        context.load_verify_locations(cafile=own)
    return context


def opener() -> request.OpenerDirector:
    """Same-origin HTTPS opener for credentialed account and inference calls."""
    return request.build_opener(SameOrigin(), request.HTTPSHandler(context=tls_context()))


def step_opener() -> request.OpenerDirector:
    """`opener`, whose first Shoal request uses the connection opened ahead of the step."""
    from .shoal_connection import step_handler

    return request.build_opener(SameOrigin(), step_handler(tls_context()))


def open_step_connection() -> None:
    """Open the next step's connection where that step will go. Reads no credential."""
    from .edition import beta_env, qualification_shoal_origin
    from .enrollment import SHOAL
    from .shoal_connection import open_ahead

    if qualification_shoal_origin() is None:
        open_ahead(beta_env("SYNTH_CODE_SHOAL_ORIGIN", SHOAL), tls_context())


def _endpoint(*, side=False):
    """Resolve the Shoal origin and credential: (origin, token, organization, fixture)."""
    from .edition import beta_env, qualification_shoal_origin
    from .enrollment import SHOAL

    if (twin := qualification_shoal_origin()) is not None:
        return twin, "fixture-only", None, True
    origin = beta_env("SYNTH_CODE_SHOAL_ORIGIN", SHOAL)
    url = parse.urlsplit(origin)
    fixture = (
        url.scheme == "http"
        and url.hostname == "127.0.0.1"
        and beta_env("SYNTH_CODE_FIXTURE") == "1"
    )
    if (
        (url.scheme != "https" and not fixture)
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or url.username
    ):
        raise ValueError("Invalid Shoal origin")
    from .grant import read

    if fixture:
        return origin, "fixture-only", None, True
    token, organization = read(origin, side=True) if side else read(origin)
    return origin, token, organization, False


SESSION_EXPIRED = "shoal_session_expired"
CREDENTIAL_EXPIRED = "shoal_credential_expired"
EXPIRED_SESSION_CODES: frozenset[str] = frozenset({SESSION_EXPIRED, CREDENTIAL_EXPIRED})


def _renew_refused_session() -> object:
    from .lease_renewal import renew_refused_session

    return renew_refused_session()


def _renew_refused_side(refused: str) -> object:
    from .side_enrollment import recover_side_route_credential

    return recover_side_route_credential(force_refresh=False, refused=refused)


def managed_run(identity: str) -> bool:
    """Whether the turn IDENTITY belongs to a run that Manager started. It has a session of its own."""
    parts = identity.split("/")
    return len(parts) >= 2 and parts[-2].startswith("mgr-task-")


def _keep_turn_account(request: Mapping[str, object], origin: str, token: str) -> None:
    from . import turn_account
    from .grant import renewable

    identity = request.get("identity")
    if not _nonempty(identity) or not renewable(origin):
        return  # a request without an identity is refused where it is built
    if request.get("role") == "side":
        from .side_grant import id_of

        granted = id_of(token)
        turn_account.keep_grant(identity, granted)
        if granted is not None:
            return  # the grant pays, whoever is signed in
    if (binding := turn_account.lease_binding()) is not None:
        turn_account.keep(identity, binding)


def _through_outage(call, *, on_event, has_custody):
    """CALL's result. While Synth cannot be reached it is asked again, for about two minutes: a restart passes.

    Only for reading whose session it is, before anything is sent. So nothing can be charged twice.
    """
    from time import sleep

    from .account_check import synth_unreachable
    from .account_http import AdapterError
    from .lease_renewal import LeaseRenewalFailed
    from .provider_fault import STOPPED_BEFORE_SENDING, SYNTH_UNREACHABLE, ProviderFault
    from .shoal_cancellation import Requested

    deadline, attempt = monotonic() + LIMITS.turn_outage_wait_seconds, 1
    while True:
        try:
            return call()
        except AdapterError as error:
            if not (error.passes if isinstance(error, LeaseRenewalFailed) else synth_unreachable(error)):
                raise
            if monotonic() >= deadline:
                raise ProviderFault(SYNTH_UNREACHABLE) from error
        except Requested as stop:
            raise ProviderFault(STOPPED_BEFORE_SENDING) from stop
        attempt += 1
        delay = LIMITS.turn_outage_pause_seconds
        if on_event is not None:
            on_event({
                "type": RETRYING_EVENT, "state": RetryState.ADMISSION_BACKOFF.value, "attempt": attempt,
                "code": "service_unreachable", "cause": SYNTH_UNREACHABLE.cause, "delay_seconds": delay,
            })
        try:
            _sleep_with_custody(delay, clock=monotonic, sleep=sleep, has_custody=has_custody)
        except Requested as stop:
            raise ProviderFault(STOPPED_BEFORE_SENDING) from stop


def _patient(route: LeaseRoute, *, on_event, has_custody) -> LeaseRoute:
    """ROUTE, whose credential reads outlast a restart of Synth."""
    def through(call):
        return _through_outage(call, on_event=on_event, has_custody=has_custody)

    return replace(
        route,
        endpoint=lambda *, side=False: through(lambda: route.endpoint(side=side)),
        renew=lambda: through(route.renew),
        renew_side=lambda refused: through(lambda: route.renew_side(refused)),
    )


def _asked(request: Mapping[str, object]):
    """The first call of a person's own turn need not wait for the pace of sign-in renewals."""
    from . import turn_account
    from .sign_in_token import person_asks

    identity = request.get("identity")
    return person_asks(
        lambda: request.get("role") != "side" and _nonempty(identity) and turn_account.asked_now(identity)
    )


def _side_renewable(origin: str) -> bool:
    from .grant import side_renewable

    return side_renewable(origin)


def _renewable(origin: str) -> bool:
    from .grant import renewable

    return renewable(origin)


@dataclass(frozen=True, slots=True)
class LeaseRoute:
    """How an inference call resolves and renews its credential; tests inject fakes."""

    # Resolved at call time so the live module function is always used.
    endpoint: Callable[..., tuple] = lambda *, side=False: _endpoint(side=side)
    renew: Callable[[], object] = _renew_refused_session
    renewable: Callable[[str], bool] = _renewable
    renew_side: Callable[[str], object] = _renew_refused_side
    side_renewable: Callable[[str], bool] = _side_renewable


def _refused_before_acceptance(refusal: ShoalError) -> bool:
    """Shoal refused the bearer as expired before accepting the call.

    The 401 arrives before admission, so no response id exists and nothing is stored under
    the Idempotency-Key: one resend with the same key cannot run or charge the call twice.
    Anything that started a response or named a response id is never resent.
    """
    return (
        refusal.code in EXPIRED_SESSION_CODES
        and refusal.status == 401
        and not refusal.response_started
        and refusal.shoal_response_id is None
    )


def resend_after_renewal(send, route: LeaseRoute, *, side: bool = False):
    """Send once; if Shoal refused the session lease as expired before accepting the call,
    renew the lease once and resend once (SYN-6704). When the stored lease already changed
    (another process renewed it), resend on that lease without renewing again.

    Only a renewing lease qualifies, Core's or a side agent's (not a fixture, grant file or
    supplied session). A failed renewal raises its own plain error instead of resending.
    """
    endpoint = route.endpoint(side=side)
    try:
        return send(endpoint)
    except ShoalError as refusal:
        origin, _token, _organization, fixture = endpoint
        renewable = route.side_renewable if side else route.renewable
        if fixture or not _refused_before_acceptance(refusal) or not renewable(origin):
            raise
        # Another process may have renewed already; renewing again would revoke its fresh lease.
        current = route.endpoint(side=side)
        if current[1] == endpoint[1]:
            if side:
                route.renew_side(endpoint[1])
            else:
                route.renew()
            current = route.endpoint(side=side)
        if current[1] == endpoint[1]:
            # Nothing newer to send with, so the service would refuse it again.
            raise
    return send(current)


# Single-shot turns share the step output budget: Inkling spends reasoning tokens from the
# same `max_output_tokens`, so no role (side included) gets a lower provider cap.
TURN_OUTPUT_TOKENS = LIMITS.step_output_tokens


def turn_conversation_key(identity: str) -> str:
    """`sha256(identity + "\x1f" + "turn")`: a single-shot turn's `prompt_cache_key`.

    The Gateway refuses a catalog-bound call without a conversation identity
    (`binding_identity_missing`); see `step_conversation_key`. The single-shot request
    identity (`<journal>/<run>/<role>/<turn>/<revision>`) already names the role, and its
    journal namespace keeps state directories that reuse run and turn ids apart. The suffix
    keeps the cache key distinct from the turn's `Idempotency-Key` (`sha256(identity)`).
    """
    return hashlib.sha256(f"{identity}\x1fturn".encode()).hexdigest()


def infer_turn(turn, on_delta=None, *, on_event=None, has_custody=None, route: LeaseRoute | None = None):
    from .edition import beta_env

    _check_grant_file_model(_selected_model(turn))
    custody = supervisor_custody(watch_stdio=True) if has_custody is None else has_custody

    def send(endpoint):
        origin, token, organization, fixture = endpoint
        if not fixture:
            _keep_turn_account(turn, origin, token)
        return request_turn(
            turn,
            origin=origin,
            token=token,
            organization=organization,
            fixture=fixture,
            output_limit=TURN_OUTPUT_TOKENS,
            opener=opener(),
            on_delta=on_delta,
            on_event=on_event,
            checkpoint=beta_env("SYNTH_CODE_INFERENCE_CHECKPOINT"),
            effort=beta_env("SYNTH_CODE_INFERENCE_EFFORT"),
            has_custody=custody,
        )

    with _asked(turn):
        return resend_after_renewal(send, _patient(route or LeaseRoute(), on_event=on_event, has_custody=custody))


def infer_step(step, *, on_event=None, has_custody=None, route: LeaseRoute | None = None):
    """Send an ordinary or capped step to Shoal and return its step receipt."""
    from .account_http import AdapterError
    from .edition import beta_env
    from .provider_fault import Code, ProviderFault, exception_fault, side_route_fault

    _check_grant_file_model(_selected_model(step))
    side = step.get("role") == "side"
    custody = supervisor_custody(watch_stdio=True) if has_custody is None else has_custody
    route = _patient(route or LeaseRoute(), on_event=on_event, has_custody=custody)

    def admitted(call):
        try:
            return call()
        except (ShoalError, AdapterError) as error:
            fault = exception_fault(error)
            if side:
                fault = side_route_fault(fault)
            if fault.code in {Code.SIGNED_OUT, Code.SIDE_ROUTE_BUDGET_EXHAUSTED}:
                raise ProviderFault(replace(fault, stage="admission")) from error
            raise

    def send(endpoint):
        origin, token, organization, fixture = endpoint
        if not fixture:
            _keep_turn_account(step, origin, token)
        try:
            return request_step(
                step,
                origin=origin,
                token=token,
                organization=organization,
                fixture=fixture,
                opener=step_opener(),
                on_event=on_event,
                checkpoint=beta_env("SYNTH_CODE_INFERENCE_CHECKPOINT"),
                effort=beta_env("SYNTH_CODE_INFERENCE_EFFORT"),
                has_custody=custody,
            )
        except (ShoalError, ProviderFault) as error:
            if side:
                fault = exception_fault(error)
                scoped = side_route_fault(fault)
                if scoped is not fault:
                    raise ProviderFault(scoped) from error
            raise

    # A managed side run has a scoped identity assigned by the local journal.
    # Resolve it before any generic endpoint, injected grant or renewal fallback.
    parts = step.get("identity", "").split("/")
    if managed_run(step.get("identity", "")):
        from .side_enrollment import worker_endpoint

        worker = re.fullmatch(r"mgr-task-([0-9a-f]{32})-[0-9a-f]{24}", parts[-2])
        if not worker or not side or not parts[-1].startswith("pill-") or _selected_model(step) != STEP_MODEL:
            raise _refuse_request("invalid managed session")
        worker_route = _patient(LeaseRoute(
            endpoint=lambda *, side: worker_endpoint(worker[1]),
            renew_side=lambda refused: worker_endpoint(worker[1], refused=refused),
        ), on_event=on_event, has_custody=custody)
        managed = LeaseRoute(
            endpoint=lambda *, side: admitted(worker_route.endpoint),
            renew_side=lambda refused: admitted(lambda: worker_route.renew_side(refused)),
            side_renewable=lambda origin: True,
        )
        return resend_after_renewal(send, managed, side=True)

    # Credential reads and renewal map to admission faults exactly as the first read does.
    guarded = LeaseRoute(
        endpoint=lambda *, side: admitted(lambda: route.endpoint(side=side)),
        renew=lambda: admitted(route.renew),
        renewable=route.renewable,
        renew_side=lambda refused: admitted(lambda: route.renew_side(refused)),
        side_renewable=route.side_renewable,
    )
    with _asked(step):
        return resend_after_renewal(send, guarded, side=side)


def request_turn(
    turn,
    *,
    origin,
    token,
    organization,
    fixture,
    output_limit,
    opener,
    on_delta=None,
    checkpoint=None,
    on_event=None,
    effort=None,
    has_custody=None,
):
    """One single-shot turn. `effort` is the admitted offer's reasoning effort on a
    catalog-bound Gateway session, which must repeat it; hosted Shoal passes None."""
    from .provider_frames import AdapterBudgets

    if effort is not None and effort not in GATEWAY_EFFORTS:
        raise ValueError(f"effort {effort!r} is not a Gateway effort")
    model = _selected_model(turn)
    budgets = AdapterBudgets.resolve(turn)
    data = {
        "model": model,
        "input": turn["context"],
        "max_output_tokens": output_limit,
        "prompt_cache_key": turn_conversation_key(turn["request_identity"]),
        "stream": on_delta is not None or on_event is not None,
    }
    if effort is not None:
        data["reasoning"] = {"effort": effort}
    key = hashlib.sha256(turn["request_identity"].encode()).hexdigest()
    result = _post(
        data,
        key,
        origin=origin,
        token=token,
        opener=opener,
        budgets=budgets,
        on_delta=on_delta,
        on_event=on_event,
        has_custody=has_custody,
    )
    served = _served(result, organization=organization, checkpoint=checkpoint, expected_model=model)
    messages = output_messages(result)
    if not messages:
        raise ValueError("Missing model output")
    return {
        "provider": SHOAL_PROVIDER,
        "organization": organization,
        "request_idempotency_key": key,
        **served,
        "thread": None,
        "turn": result["id"],
        "messages": messages,
        "usage": result.get("usage"),
        "fixture": fixture,
        "history_verified": False,
    }


def refusal_code(payload: object) -> str:
    """The upstream code of an HTTP refusal body, or `untyped_http_error` when it carries none.

    Shoal and OpenAI-style bodies nest it (`{"error": {"code": ...}}`); the Synth Responses
    gateway puts it at the top level (`{"error_code": ..., "message": ...}`).
    """
    if not isinstance(payload, Mapping):
        return "untyped_http_error"
    problem = payload.get("error")
    for code in (
        problem.get("code") if isinstance(problem, Mapping) else None,
        payload.get("error_code"),
    ):
        if _nonempty(code):
            return code
    return "untyped_http_error"


def refusal_stage(payload: object) -> str | None:
    """The stage an HTTP refusal body names (nested ``error.stage`` or top-level ``stage``), if any."""
    if not isinstance(payload, Mapping):
        return None
    problem = payload.get("error")
    for stage in (problem.get("stage") if isinstance(problem, Mapping) else None, payload.get("stage")):
        if _nonempty(stage):
            return stage
    return None


def _retry_after_ms(payload: object) -> float | None:
    """Server-requested retry delay in seconds from JSON `retry_after_ms` (nested or top-level)."""
    if not isinstance(payload, Mapping):
        return None
    problem = payload.get("error")
    for raw in (
        problem.get("retry_after_ms") if isinstance(problem, Mapping) else None,
        payload.get("retry_after_ms"),
    ):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            seconds = float(raw) / 1000.0
            if math.isfinite(seconds) and seconds > 0:
                return seconds
    return None


def _retry_after_header(headers: object) -> float | None:
    """Numeric `Retry-After` HTTP header delay in seconds, if positive and finite."""
    if headers is None:
        return None
    raw: object = None
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                raw = value
                break
    elif hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if not isinstance(raw, str):
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _refusal_retry_after(payload: object, headers: object) -> float | None:
    if (from_body := _retry_after_ms(payload)) is not None:
        return from_body
    return _retry_after_header(headers)


# The Gateway admits one call per reservation; a concurrent call on the same credential is
# refused before dispatch (`prior_call_in_flight`, 503, retryable) until the prior settles.
# The slot Gateway reports the same concurrent-call hold as `rate_hold` (SYN-6247 live
# delegation: two subagents stepping at once); transient admission/capacity holds share this
# bounded wait budget.
ADMISSION_WAIT_SECONDS = LIMITS.provider_admission_wait_seconds
CUSTODY_POLL_SECONDS = LIMITS.provider_retry_custody_poll_seconds
ERROR_BODY_BYTES_MAX = LIMITS.shoal_error_body_bytes_max
_ADMISSION_BACKOFF_SECONDS = (0.25, 0.5, 1.0, 2.0)
_SINGLE_FLIGHT_REFUSALS = frozenset({
    "prior_call_in_flight",
    "rate_hold",
})
_ADMISSION_REFUSALS = frozenset({
    *_SINGLE_FLIGHT_REFUSALS,
    "call_in_progress",
    "concurrency_hold",
    "account_rate_limited",
    "overloaded",
    "call_admission_timeout",
    "concurrency_limit",
    "request_rate_limit",
    "token_rate_limit",
    "user_concurrency_limit",
    "user_rate_limit",
    "queue_full",
    "session_turn_in_flight",
    "session_capacity_saturated",
    "model_capacity_limit",
    "provider_rate_limited",
})


# Shoal's code when the model supplier answered HTTP 429 before producing anything: Shoal
# proves no execution and releases the hold, but it has accepted the request and stores it as
# failed under its Idempotency-Key, so a re-send with that key replays the failure. A retry
# therefore sends a key derived per attempt (dspy-live-1209b seq 574: OpenRouter absorber 429).
UPSTREAM_THROTTLES = frozenset({"upstream_rate_limit_exceeded"})
UPSTREAM_THROTTLE_WAIT_SECONDS = LIMITS.provider_upstream_throttle_wait_seconds
_UPSTREAM_BACKOFF_SECONDS = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
SECRETS_REMOVED_EVENT = "synth_code.secrets_removed"
# The synthetic stream event a throttle retry reports to `on_event` (the adapter frames it).
RETRYING_EVENT = "synth_code.retrying"
_MODEL_OUTPUT_EVENTS = PROGRESS_DELTAS | {"response.output_item.added"}


def upstream_retry_key(key: str, attempt: int) -> str:
    """The Idempotency-Key of throttle retry `attempt` (1-based) of a call first sent as `key`."""
    return hashlib.sha256(f"{key}:upstream-throttle:{attempt}".encode()).hexdigest()


def _post(
    data,
    key,
    *,
    origin,
    token,
    opener,
    budgets,
    on_delta,
    on_event,
    clock=monotonic,
    sleep=None,
    fail_fast_single_flight: bool = False,
    has_custody: Callable[[], bool] | None = None,
    wall_clock: Callable[[], float] = time,
    resume_stream: bool = False,
):
    """POST; wait out admission refusals, then supplier throttles that produced no output.

    An admission refusal never reached the provider, so its retry reuses the Idempotency-Key.
    When `fail_fast_single_flight` is True (the runtime confirms sibling calls are in flight on
    the same credential lane), single-flight holds (`prior_call_in_flight`, `rate_hold`) return
    immediately on the first refusal so the runtime can lower credential concurrency and re-queue
    at the gate instead of spinning ~60 s inside the adapter (SYN-6598).
    A supplier throttle was accepted and stored as failed, so its retry derives a new key and
    waits at most `UPSTREAM_THROTTLE_WAIT_SECONDS` in total.
    """
    from time import sleep as default_sleep

    sleep = sleep or default_sleep
    custody = supervisor_custody() if has_custody is None else has_custody
    deadline = clock() + UPSTREAM_THROTTLE_WAIT_SECONDS
    throttles = 0
    output = False

    def observed(event):
        nonlocal output
        output = output or event.get("type") in _MODEL_OUTPUT_EVENTS
        if on_event is not None:
            on_event(event)

    while True:
        output = False
        try:
            return _admitted(
                data, upstream_retry_key(key, throttles) if throttles else key,
                origin=origin, token=token, opener=opener, budgets=budgets,
                on_delta=on_delta, on_event=observed if on_event is not None else None,
                clock=clock, sleep=sleep, fail_fast_single_flight=fail_fast_single_flight,
                has_custody=custody, wall_clock=wall_clock, resume_stream=resume_stream,
            )
        except ShoalError as refusal:
            if refusal.code not in UPSTREAM_THROTTLES or output:
                raise
            # Each wait stays under the runtime's adapter idle bound; a retrying frame precedes it.
            delay = min(
                refusal.retry_after if refusal.retry_after is not None
                else _UPSTREAM_BACKOFF_SECONDS[min(throttles, len(_UPSTREAM_BACKOFF_SECONDS) - 1)],
                _UPSTREAM_BACKOFF_SECONDS[-1],
            )
            if delay > deadline - clock():
                raise
            throttles += 1
            if on_event is not None:
                on_event({
                    "type": RETRYING_EVENT,
                    "state": RetryState.UPSTREAM_THROTTLE.value,
                    "attempt": throttles + 1,
                    "code": refusal.code,
                    "cause": refusal.code,
                    "upstream_status": refusal.status,
                    "retry_after_seconds": delay,
                    "delay_seconds": delay,
                    "retry_at": _utc_timestamp(wall_clock() + delay),
                })
            _sleep_with_custody(delay, clock=clock, sleep=sleep, has_custody=custody)


def _admitted(data, key, *, origin, token, opener, budgets, on_delta, on_event, clock, sleep,
              fail_fast_single_flight, has_custody, wall_clock, resume_stream):
    """POST once; wait out admission refusals for at most `ADMISSION_WAIT_SECONDS`.

    The refused attempt never reached the provider, so the retry reuses the Idempotency-Key.
    A single-flight hold returns at once when `fail_fast_single_flight` (see `_post`).
    Custody is verified before each sleep slice and immediately prior to every outbound POST.
    """
    deadline = clock() + ADMISSION_WAIT_SECONDS
    attempt = 0
    while True:
        _require_custody(has_custody)
        try:
            return _post_once(
                data, key, origin=origin, token=token, opener=opener, budgets=budgets,
                on_delta=on_delta, on_event=on_event, resume_stream=resume_stream,
                has_custody=has_custody,
            )
        except ShoalError as refusal:
            if fail_fast_single_flight and not refusal.response_started and refusal.code in _SINGLE_FLIGHT_REFUSALS:
                raise
            remaining = deadline - clock()
            if refusal.response_started or refusal.code not in _ADMISSION_REFUSALS or remaining <= 0:
                raise
            if refusal.retry_after is not None:
                delay = min(refusal.retry_after, remaining)
            else:
                delay = _ADMISSION_BACKOFF_SECONDS[min(attempt, len(_ADMISSION_BACKOFF_SECONDS) - 1)]
                if delay > remaining:
                    raise
            attempt += 1
            if on_event is not None:
                on_event({
                    "type": RETRYING_EVENT,
                    "state": RetryState.ADMISSION_BACKOFF.value,
                    "attempt": attempt + 1,
                    "code": refusal.code,
                    "cause": refusal.code,
                    "upstream_status": refusal.status,
                    "retry_after_seconds": delay,
                    "delay_seconds": delay,
                    "retry_at": _utc_timestamp(wall_clock() + delay),
                })
            _sleep_with_custody(delay, clock=clock, sleep=sleep, has_custody=has_custody)


def _validated_response_id(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"resp_[A-Za-z0-9_-]{1,123}", value) else None


def _stream_disconnected(cause: str, response_id: str | None, *, status: int | None = None):
    from .provider_fault import Code, Fault, ProviderFault

    return ProviderFault(Fault(
        Code.RESPONSE_STREAM_DISCONNECTED, cause, status, shoal_response_id=response_id,
    ))


def _resume_step_response(
    url, token, opener, cursor, *, budgets, on_event, expected_model, has_custody
):
    from .provider_fault import ProviderFault, exception_fault

    on_event({"type": "synth_code.shoal_resuming"})
    query = parse.urlencode({"stream": "true", "starting_after": cursor.sequence})
    lookup = request.Request(
        f"{url}/{cursor.response_id}?{query}",
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    cursor.resuming = True
    try:
        _require_custody(has_custody)
        with opener.open(lookup, timeout=SOCKET_IDLE_TIMEOUT_SECONDS) as response:
            if response.headers.get("X-Shoal-Response-Id") != cursor.response_id:
                raise StreamInterrupted("shoal_resume_response_id_mismatch")
            return response_body(
                response, None, on_event,
                line_bytes=budgets.provider_line_bytes,
                stream_bytes=budgets.adapter_stdout_bytes,
                response_id=cursor.response_id, expected_model=expected_model, cursor=cursor, credential=token,
            )
    except error.HTTPError as failure:
        with failure:
            raise _stream_disconnected(
                "shoal_resume_refused", cursor.response_id, status=failure.code
            ) from failure
    except StreamInterrupted as failure:
        raise _stream_disconnected(failure.code, cursor.response_id) from failure
    except IncompleteResponse:
        # The answer ended and was settled; `_post_once` binds it to the accepted response.
        raise
    except AttemptCustodyLost as failure:
        raise _stream_disconnected("shoal_resume_custody_lost", cursor.response_id) from failure
    except OSError as failure:
        raise _stream_disconnected("shoal_resume_transport_failed", cursor.response_id) from failure
    except ShoalError as failure:
        # Readback is already bound to an accepted POST. A terminal provider refusal cannot
        # enter the POST admission, credential renewal, or supplier throttle retry policy.
        failure.response_started = True
        failure.shoal_response_id = cursor.response_id
        raise ProviderFault(exception_fault(failure)) from failure


def _refused_grant(code: str, token: str) -> str | None:
    """Which side grant the refusal is about. Only side agents have one, so other callers load nothing."""
    if code not in GRANT_ENDED:
        return None
    from .side_grant import ended_by_issuer

    return ended_by_issuer(token, GrantCode(code))


def ready_body(body: bytes, on_event: Callable[[Mapping[str, object]], None] | None) -> bytes:
    """BODY as it may leave: `outgoing.strip` took the secrets out, and ON_EVENT hears how many."""
    from .outgoing import StripFailed, strip

    try:
        clean = strip(body)
    except StripFailed as failed:
        raise ShoalError(failed.code, detail=str(failed)) from failed
    if clean.count and on_event is not None:
        on_event({"type": SECRETS_REMOVED_EVENT, "count": clean.count})
    return clean.body


def _post_once(
    data, key, *, origin, token, opener, budgets, on_delta, on_event, resume_stream, has_custody,
):
    from .shoal_cancellation import Requested, cancel

    url = origin.rstrip("/") + "/v1/responses"
    submission = request.Request(
        url,
        data=ready_body(json.dumps(data).encode(), on_event),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        },
    )
    response_id = None
    cursor = None
    try:
        try:
            with opener.open(submission, timeout=SOCKET_IDLE_TIMEOUT_SECONDS) as response:
                response_id = _validated_response_id(response.headers.get("X-Shoal-Response-Id"))
                cursor = (
                    ResponseCursor.retained(response_id, response.headers.get("X-Shoal-Data-Retention"))
                    if resume_stream else None
                )
                if response_id is not None and on_event is not None:
                    on_event({"type": "synth_code.shoal_accepted", "response_id": response_id})
                return response_body(
                    response, on_delta, on_event,
                    line_bytes=budgets.provider_line_bytes,
                    stream_bytes=budgets.adapter_stdout_bytes,
                    response_id=response_id, expected_model=data.get("model"), cursor=cursor, credential=token,
                )
        except StreamInterrupted as failure:
            if not resume_stream:
                raise
            if cursor is None or not cursor.can_resume:
                raise _stream_disconnected("shoal_resume_unavailable", response_id) from failure
            return _resume_step_response(
                url, token, opener, cursor, budgets=budgets, on_event=on_event,
                expected_model=data.get("model"), has_custody=has_custody,
            )
    except Requested as interruption:
        if response_id is None:
            raise
        raise cancel(origin, token, response_id, opener) from interruption
    except ShoalError as failure:
        failure.response_started = True
        failure.shoal_response_id = response_id
        raise
    except error.HTTPError as exc:
        try:
            raw = exc.read(ERROR_BODY_BYTES_MAX + 1)
            if len(raw) > ERROR_BODY_BYTES_MAX:
                raise ValueError("HTTP error body exceeded byte limit")
            payload = json.loads(without_credential(raw, token))
        except (OSError, ValueError) as decode_error:
            raise ShoalError(
                "invalid_http_error_body", status=exc.code
            ) from decode_error
        code = refusal_code(payload)
        raise ShoalError(
            code,
            status=exc.code,
            stage=refusal_stage(payload),
            retry_after=_refusal_retry_after(payload, exc.headers),
            detail=_refused_grant(code, token),
        ) from exc
    except error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError("Shoal response timed out") from exc
        raise
    except (OSError, ValueError) as failure:
        from .provider_fault import ProviderFault, exception_fault

        if response_id is None:
            raise
        fault = replace(exception_fault(failure), shoal_response_id=response_id)
        raise ProviderFault(fault) from failure


def _served(result, *, organization, checkpoint, expected_model=STEP_MODEL, ended="completed"):
    """Check the served envelope and return the receipt fields Shoal reported."""
    require_served_model(result, expected_model)
    shoal_meta = result.get("shoal") if isinstance(result.get("shoal"), dict) else {}
    pricing = (
        shoal_meta.get("pricing") if isinstance(shoal_meta.get("pricing"), dict) else {}
    )
    served_checkpoint = shoal_meta.get("model_artifact_id") or result.get("checkpoint")
    # Shoal's receipt and Core's usage record are distinct accounting identities;
    # never substitute one for the other or infer funding from pricing fields.
    customer_pricing = {
        field: pricing[field]
        for field in (
            "schema_version",
            "status",
            "charge_kind",
            "basis",
            "currency",
            "charge",
            "tariff_id",
            "tariff_version",
            "quote_id",
            "quoted_charge",
        )
        if field in pricing
    }
    if checkpoint and served_checkpoint != checkpoint:
        raise ValueError("Served checkpoint differs from grant")
    if (
        organization
        and result.get("organization_id")
        and result["organization_id"] != organization
    ):
        raise ShoalError("account_org_mismatch", status=403)
    if result.get("status") != ended or not result.get("id"):
        raise ShoalError("incomplete_response")
    return {
        "shoal_receipt_id": shoal_meta.get("receipt_id"),
        # Funding proof may arrive at settlement. Preserve an explicit absence.
        "accounting": receipt_accounting(result),
        "pricing": customer_pricing or None,
        "model": result["model"],
        "checkpoint": served_checkpoint,
    }


def output_messages(result):
    return [
        {"item": item["id"], "content_index": content_index, "text": part["text"]}
        for item in result["output"]
        if item.get("type", "message") == "message"
        for content_index, part in enumerate(item.get("content", []))
        if part.get("type") == "output_text"
    ]


# --- Temper tool loop: one stateless Responses step (TEMPER_TOOL_LOOP.md sections 2, 5, 6) ---

STEP_FRAME_VERSION = 3
# The shared decoder also serves Codex. Shoal holds an answer to one call
# whenever parallel_tool_calls is false, even if the caller offers a larger cap.
MAX_TOOL_CALLS = LIMITS.step_tool_calls_max
SERIAL_TOOL_CALLS = LIMITS.shoal_serial_tool_calls_max
SERIAL_TOOL_INSTRUCTION = (
    "Make at most one tool call per response. Wait for its result before calling another tool."
)
TOGETHER_TOOL_INSTRUCTION = (
    "When you need several reads that do not depend on each other, call them together in one response. "
    "Make an edit or a command the only call of its response, and wait for its result."
)
# One output cap for every role. Function-call arguments may carry up to 24 KiB of file
# content plus JSON escaping, and Inkling spends reasoning tokens from the same budget, so a
# side step gets no lower provider cap: its brevity comes from its instructions.
STEP_OUTPUT_TOKENS = LIMITS.step_output_tokens
INPUT_ITEM_TYPES = frozenset({"message", "function_call", "function_call_output"})


class StepRole(StrEnum):
    CORE = "core"
    SIDE = "side"
    DELEGATE = "delegate"

    @property
    def output_limit(self) -> int:
        return STEP_OUTPUT_TOKENS

    @property
    def uses_tools(self) -> bool:
        return self is not StepRole.SIDE


class ToolCalls(StrEnum):
    """How many tools one answer may call."""

    SERIAL = "serial"
    TOGETHER = "together"

    @classmethod
    def of(cls, role: StepRole, model: object) -> ToolCalls:
        """Only the model that is proven to call several, and never a side agent."""
        return cls.TOGETHER if role.uses_tools and model == STEP_MODEL else cls.SERIAL

    @property
    def most(self) -> int:
        return MAX_TOOL_CALLS if self is ToolCalls.TOGETHER else SERIAL_TOOL_CALLS

    @property
    def instruction(self) -> str:
        return TOGETHER_TOOL_INSTRUCTION if self is ToolCalls.TOGETHER else SERIAL_TOOL_INSTRUCTION


class StepInvalidCode(StrEnum):
    # The Rust step frame does not match the version-3 contract; nothing was sent.
    STEP_REQUEST_INVALID = "step_request_invalid"
    # Shoal returned a `function_call` item that is not a complete, well-typed call.
    MALFORMED_FUNCTION_CALL = "malformed_function_call"
    # The streamed function call differs from the call in the completed response.
    FUNCTION_CALL_STREAM_MISMATCH = "function_call_stream_mismatch"
    # Shoal returned more calls than `max_tool_calls`, or calls when tools were off.
    FUNCTION_CALL_BUDGET_EXCEEDED = "function_call_budget_exceeded"
    # A completed response carried neither text nor a function call.
    EMPTY_STEP_OUTPUT = "empty_step_output"


class StepInvalid(ValueError):
    """A step request or answer refused with a stable code and the reason."""

    def __init__(self, code: StepInvalidCode, cause: str) -> None:
        self.code = code
        self.cause = cause
        super().__init__(f"{code}: {cause}")


class StepDisposition(StrEnum):
    """Additional terminal facts attached to a validated provider step receipt."""

    COMPLETED_EMPTY = "completed_empty"
    # The answer reached the output limit before any text or whole tool call.
    OUTPUT_LIMIT = "output_limit"


@dataclass(frozen=True, slots=True)
class FunctionCall:
    item: str
    call_id: str
    name: str
    arguments: str

    def wire(self) -> dict[str, str]:
        return {"call_id": self.call_id, "name": self.name, "arguments": self.arguments}


# The catalog efforts a Gateway admission can bind (responses-gateway `catalog::Effort`).
GATEWAY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def step_idempotency_key(identity: str, step: int) -> str:
    """`sha256(identity + "\x1f" + step)`: one key per step, stable across replays."""
    return hashlib.sha256(f"{identity}\x1f{step}".encode()).hexdigest()


def budget_resend_key(key: str, resend: object) -> str:
    """The Idempotency-Key a step's call is sent under (SYN-6436 budget402).

    The runtime re-sends a step whose budget carve Shoal refused (402
    `shoal_budget_limit_exceeded`) once a sibling call settles, numbering the re-sends from 1
    in the frame's `budget_resend`. Shoal replays a stored funding refusal for a key it has
    seen, so each re-send derives a fresh key: `<key>:budget-resend-<n>`, deterministic from
    the step key and the count, so a replayed step derives the same keys. Safe because a
    funding refusal executed nothing, and an answer that Shoal lost ran no tool. Absent means the step's own key.
    """
    if resend is None:
        return key
    if type(resend) is not int or resend < 1:
        raise _refuse_request("budget_resend is not a positive integer")
    return f"{key}:budget-resend-{resend}"


def step_conversation_key(identity: str, role: StepRole) -> str:
    """`sha256(identity + "\x1f" + role)`: the step's `prompt_cache_key`.

    The Gateway binds a catalog-bound call to its conversation (`prompt_cache_key`, else the
    admission's `credential_session_id`, else `binding_identity_missing`); Core's own callers
    send the key and leave `credential_session_id` to actor execution sessions. One key per
    append-only input stream: a turn's steps of one role extend one history, and roles differ
    in instructions. 64 hex characters, within Shoal's `prompt_cache_key` bounds.
    """
    return hashlib.sha256(f"{identity}\x1f{role}".encode()).hexdigest()


def _refuse_request(cause: str) -> StepInvalid:
    return StepInvalid(StepInvalidCode.STEP_REQUEST_INVALID, cause)


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _selected_model(frame: Mapping[str, object]) -> str:
    model = frame.get("model")
    if model is None:
        return STEP_MODEL
    if not isinstance(model, str) or not model or not model.isprintable() or model.strip() != model:
        raise _refuse_request("model is not a non-empty model ID")
    return model


def _check_grant_file_model(model: str) -> None:
    from .edition import beta_env

    # The beta grant-file format is read by grant.read as a single-model Inkling grant.
    if model != STEP_MODEL and beta_env("SYNTH_CODE_INFERENCE_GRANT_FILE"):
        raise ShoalError("inference_grant_scope_mismatch", status=403)


def _input_item(index: int, item: object, pictures: bool) -> Mapping[str, object]:
    if not isinstance(item, Mapping) or item.get("type") not in INPUT_ITEM_TYPES:
        raise _refuse_request(f"input[{index}] is not a message, function_call or function_call_output")
    match item["type"]:
        case "function_call":
            if not all(_nonempty(item.get(field)) for field in ("call_id", "name")) or not isinstance(
                item.get("arguments"), str
            ):
                raise _refuse_request(f"input[{index}] function_call needs call_id, name and string arguments")
        case "function_call_output":
            output = item.get("output")
            if not _nonempty(item.get("call_id")) or not (isinstance(output, str) or (pictures and is_picture_output(output))):
                raise _refuse_request(f"input[{index}] function_call_output needs call_id and string output")
    return item


def _tool(index: int, tool: object) -> Mapping[str, object]:
    if (
        not isinstance(tool, Mapping)
        or tool.get("type") != "function"
        or not _nonempty(tool.get("name"))
        or not isinstance(tool.get("description"), str)
        or not isinstance(tool.get("parameters"), Mapping)
        or tool.get("strict") is not True
    ):
        raise _refuse_request(f"tools[{index}] is not a strict function tool")
    return tool


# `turn_context.rs` QUEUED_LEAD writes it.
_QUEUED_MANAGER_LEAD = "Role manager. The current request stands last in this message;"


def _direct_manager_request(role: StepRole, opening: Mapping[str, object]) -> bool:
    """Match only the runtime's first line of a queued request, never quoted history.

    A turn that was open during an update keeps the text of the older runtime, which began with the request.
    """
    content = opening.get("content")
    return (
        role is StepRole.SIDE
        and opening.get("type") == "message"
        and opening.get("role") == "user"
        and isinstance(content, str)
        and content.startswith((_QUEUED_MANAGER_LEAD, "Role manager. Current request:\n"))
    )


DIRECT_MANAGER_INSTRUCTION = (
    "This turn is a direct user conversation with Manager. Answer the Current request "
    "in a visible final message, even when the run is idle. The heartbeat checklist and "
    "quiet ok convention apply only to automatic wakes. Give the requested answer, "
    "ask a specific clarifying question, or explain the concrete blocker. "
    "Keep existing tool permissions and approval limits. Never claim an action without a receipt."
)


def step_body(
    step: Mapping[str, object], *, stream: bool, effort: str | None = None, pictures: bool = False
) -> dict[str, object]:
    """The `/v1/responses` body for one step frame. Byte-identical across replays.

    `effort` is the admitted offer's reasoning effort on a catalog-bound Gateway session,
    which must repeat it (Gateway `validate_choice`); hosted Shoal sessions pass None.
    `pictures` admits an inline PNG in a call output; Shoal itself answers `unsupported_modality`.
    """
    if effort is not None and effort not in GATEWAY_EFFORTS:
        raise _refuse_request(f"effort {effort!r} is not a Gateway effort")
    ceiling = step.get("advisor_ceiling_micros")
    if step.get("version") == 4:
        if (step.get("role") != "side" or type(ceiling) is not int
                or not 0 < ceiling <= 2**63 - 1 or effort is not None):
            raise _refuse_request("invalid metered Advisor frame")
    elif step.get("version") != STEP_FRAME_VERSION or "advisor_ceiling_micros" in step:
        raise _refuse_request("unrecognized step frame version or cap")
    if step.get("kind") != "step":
        raise _refuse_request("invalid step kind")
    if step.get("provider") != SHOAL_PROVIDER:
        raise _refuse_request(f"provider is not {SHOAL_PROVIDER}")
    try:
        role = StepRole(step.get("role"))
    except ValueError as error:
        raise _refuse_request("role is not core, side or delegate") from error
    if not _nonempty(step.get("identity")):
        raise _refuse_request("identity is empty")
    index = step.get("step")
    if type(index) is not int or index < 0:
        raise _refuse_request("step is not an unsigned integer")
    if not isinstance(step.get("instructions"), str):
        raise _refuse_request("instructions is not a string")
    items = step.get("input")
    if not isinstance(items, list) or not items:
        raise _refuse_request("input is not a non-empty list")
    tools = step.get("tools", [])
    if not isinstance(tools, list):
        raise _refuse_request("tools is not a list")
    tool_choice = step.get("tool_choice", "auto" if role.uses_tools else "none")
    if "checkpoint_request" in step and (
        step["checkpoint_request"] is not True or not role.uses_tools or tool_choice != "none"
    ):
        raise _refuse_request("checkpoint_request requires a Core or delegate step with tools off")
    if "awaiting_wake" in step and (step["awaiting_wake"] is not True or role is not StepRole.CORE):
        raise _refuse_request("awaiting_wake is true on a Core step only")
    if role.uses_tools:
        # A checkpoint step (Temper `step_context`, owner 2026-12-11) keeps the turn's tools but
        # turns them off with tool_choice none, so it answers with text only.
        if tool_choice not in ("auto", "none"):
            raise _refuse_request(f"{role} steps use tool_choice auto, or none for a checkpoint")
    # SYN-6425: a side step carries its effective tool set (class grant intersected with the
    # agent's profile `tools`). Tools go with tool_choice auto, no tools with none; a forced
    # tool_choice, or auto over an empty set, is refused.
    elif tool_choice not in ("auto", "none"):
        raise _refuse_request("side steps use tool_choice auto or none, never a forced tool")
    elif (tool_choice == "auto") != bool(tools):
        raise _refuse_request("side steps use tool_choice auto with tools and none without")
    if step.get("parallel_tool_calls", False) is not False:
        # A field of the journaled frame that never varies: `ToolCalls` decides what is asked of the model.
        raise _refuse_request("parallel_tool_calls must be false")
    limit = step.get("max_output_tokens", role.output_limit)
    if limit != role.output_limit:
        raise _refuse_request(f"max_output_tokens for {role} is {role.output_limit}, not {limit!r}")
    model = _selected_model(step)
    offered = offers_tools(role, step)
    tool_calls = ToolCalls.of(role, model)
    body: dict[str, object] = {
        "model": model,
        "instructions": step["instructions"],
        "input": [dict(_input_item(i, item, pictures)) for i, item in enumerate(items)],
        "tools": [dict(_tool(i, tool)) for i, tool in enumerate(tools)],
        "tool_choice": tool_choice,
        "parallel_tool_calls": offered and tool_calls is ToolCalls.TOGETHER,
        "max_output_tokens": role.output_limit,
        "prompt_cache_key": step_conversation_key(step["identity"], role),
        "stream": stream,
    }
    if _direct_manager_request(role, items[0]):
        body["instructions"] = f"{step['instructions']}\n\n{DIRECT_MANAGER_INSTRUCTION}"
    if ceiling is not None:
        # Preserve exact micros on every retry. Shoal checks the whole envelope.
        dollars, micros = divmod(ceiling, 1_000_000)
        body["shoal"] = {"max_charge_usd": f"{dollars}.{micros:06d}"}
    if offered:
        body["max_tool_calls"] = tool_calls.most
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    return body


def offers_tools(role: StepRole, step: Mapping[str, object]) -> bool:
    """Core and Delegate steps use tools, except a checkpoint step (tool_choice none); a side
    step only when it carries some."""
    if step.get("tool_choice") == "none":
        return False
    return role.uses_tools or bool(step.get("tools"))


def function_calls(
    result: Mapping[str, object], *, tools_enabled: bool, maximum: int = MAX_TOOL_CALLS
) -> list[FunctionCall]:
    """Strictly parse `function_call` output items. Unknown names pass: Rust settles them `unknown_tool`."""
    calls: list[FunctionCall] = []
    seen: set[str] = set()
    for index, item in enumerate(result["output"]):
        if not isinstance(item, Mapping) or item.get("type") != "function_call":
            continue
        fields = {field: item.get(field) for field in ("id", "call_id", "name", "arguments")}
        missing = [field for field, value in fields.items() if not _nonempty(value)]
        if missing:
            raise StepInvalid(
                StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] lacks string {', '.join(missing)}"
            )
        if item.get("status", "completed") != "completed":
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] status {item.get('status')!r}")
        try:
            arguments = json.loads(fields["arguments"])
        except ValueError as error:
            raise StepInvalid(
                StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] arguments are not JSON"
            ) from error
        if not isinstance(arguments, dict):
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] arguments are not an object")
        if fields["call_id"] in seen:
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] repeats call_id")
        seen.add(fields["call_id"])
        calls.append(FunctionCall(fields["id"], fields["call_id"], fields["name"], fields["arguments"]))
    if calls and not tools_enabled:
        raise StepInvalid(StepInvalidCode.FUNCTION_CALL_BUDGET_EXCEEDED, "function call on a step without tools")
    if len(calls) > maximum:
        raise StepInvalid(
            StepInvalidCode.FUNCTION_CALL_BUDGET_EXCEEDED, f"{len(calls)} calls exceed max_tool_calls {maximum}"
        )
    return calls


def step_messages(result: Mapping[str, object]) -> list[dict[str, object]]:
    """Text parts with content. Inkling opens an empty `message` beside every function call;
    it carries nothing, so it is not a message. `reasoning` items are never messages."""
    return [message for message in output_messages(result) if message["text"]]


def _measured(result: Mapping[str, object]) -> bool:
    """Require a bounded response identity and a consistent usage."""
    if _validated_response_id(result.get("id")) is None:
        return False
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return False
    input_tokens, output_tokens, total_tokens = (
        usage.get(name) for name in ("input_tokens", "output_tokens", "total_tokens")
    )
    if any(type(value) is not int or not 0 <= value < 2**64 for value in (
        input_tokens, output_tokens, total_tokens
    )):
        return False
    return total_tokens == input_tokens + output_tokens


def _cut_before_any_output(cut: IncompleteResponse) -> bool:
    """The output limit ended a measured answer that had shown no text: no tool can have started from it."""
    return (
        cut.reason == "max_output_tokens"
        and isinstance(cut.response.get("output"), list)
        and _measured(cut.response)
        and not step_messages(cut.response)
    )


def _confirmed_empty_core_output(result: Mapping[str, object]) -> bool:
    """Require a measured completed response with no visible tokens."""
    if not _measured(result):
        return False
    usage = result["usage"]
    output_tokens = usage["output_tokens"]
    details = usage.get("output_tokens_details")
    reasoning_tokens = 0 if details is None else (
        details.get("reasoning_tokens") if isinstance(details, dict) else None
    )
    if type(reasoning_tokens) is not int or reasoning_tokens != output_tokens:
        return False
    output = result.get("output")
    if not isinstance(output, list):
        return False
    for item in output:
        if not isinstance(item, dict) or item.get("status", "completed") != "completed":
            return False
        if item.get("type") == "reasoning":
            continue
        parts = item.get("content")
        if item.get("type", "message") != "message" or not isinstance(parts, list):
            return False
        if any(
            not isinstance(part, dict) or part.get("type") != "output_text" or part.get("text") != ""
            for part in parts
        ):
            return False
    return True


def empty_output_allowed(step):
    """A checkpoint step, or a Core step whose delegated subagents will wake it, may answer nothing."""
    return step.get("checkpoint_request") is True or step.get("awaiting_wake") is True


def request_step(
    step,
    *,
    origin,
    token,
    organization,
    fixture,
    opener,
    on_event=None,
    checkpoint=None,
    effort=None,
    has_custody=None,
):
    """One stateless step. Returns the step receipt fields; the adapter never runs a tool."""
    from .provider_frames import AdapterBudgets

    budgets = AdapterBudgets.resolve(step)
    body = step_body(step, stream=on_event is not None, effort=effort)
    role = StepRole(step["role"])
    enabled = offers_tools(role, step)
    tool_calls = ToolCalls.of(role, body["model"])
    if enabled:
        # The supplier sees the rule even when it ignores the wire flag.
        # Leave tool-less checkpoints, Codex and the journaled input untouched.
        body["instructions"] = f"{body['instructions']}\n\n{tool_calls.instruction}"
    key = step_idempotency_key(step["identity"], step["step"])
    raw_fail_fast = step.get("fail_fast_single_flight", False)
    if type(raw_fail_fast) is not bool:
        raise _refuse_request("fail_fast_single_flight is not a bool")
    disposition = {}
    try:
        result = _post(
            body,
            budget_resend_key(key, step.get("budget_resend")),
            origin=origin,
            token=token,
            opener=opener,
            budgets=budgets,
            on_delta=None,
            on_event=on_event,
            fail_fast_single_flight=raw_fail_fast,
            has_custody=has_custody,
            resume_stream=on_event is not None,
        )
    except IncompleteResponse as cut:
        if role is not StepRole.CORE or not enabled or not _cut_before_any_output(cut):
            raise
        result = cut.response
        disposition["disposition"] = StepDisposition.OUTPUT_LIMIT
    served = _served(
        result, organization=organization, checkpoint=checkpoint, expected_model=body["model"],
        ended="incomplete" if disposition else "completed",
    )
    messages = step_messages(result)
    # A call that was cut is no call: it is never parsed, reported or run.
    calls = [] if disposition else function_calls(result, tools_enabled=enabled, maximum=tool_calls.most)
    if not disposition and not messages and not calls and not empty_output_allowed(step):
        if role is not StepRole.CORE or body["model"] != STEP_MODEL or not _confirmed_empty_core_output(result):
            raise StepInvalid(StepInvalidCode.EMPTY_STEP_OUTPUT, "response carried no text and no function call")
        disposition["disposition"] = StepDisposition.COMPLETED_EMPTY
    return {
        "provider": SHOAL_PROVIDER,
        "organization": organization,
        "request_idempotency_key": key,
        **served,
        "turn": result["id"],
        "step": step["step"],
        "messages": messages,
        "function_calls": calls,
        "usage": result.get("usage"),
        "fixture": fixture,
        "history_verified": False,
        **disposition,
    }
