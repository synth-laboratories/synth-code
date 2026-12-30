"""The models that run on this machine: the person's switch for agents, and one model step on the engine.

Actor: the person, in the app's account menu or with `/login local`; no agent tool leads here. The switch is one
private file in the owner's folder. It names the address, so another address needs a new decision.
The engine is reached on 127.0.0.1 alone: no proxy of the environment is asked and no redirect is followed.
An engine that is down is an error. Work on it never moves to a service by itself.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from http.client import HTTPException
from pathlib import Path
from typing import Final
from urllib import error, request

from . import dev_wire, model_access, model_request, outgoing, shoal
from .accounting import UnreportedReason
from .chat_stream import joined_reply
from .edition import BUILD_EDITION, Edition
from .limits import LIMITS
from .loopback_url import (
    LocalRuntimeError,
    LocalRuntimeErrorCode,
    ValidatedLoopbackEndpoint,
    refuse_non_loopback,
    validate_loopback_url,
)
from .model_capability_matrix import documented_catalog_entry
from .model_routes import provider_routes
from .morph_sub import _normalize_tool_arguments, _normalize_usage, _translate_messages, _translate_tools
from .project_rules import Label
from .provider_frames import AdapterBudgets
from .this_mac_only import Lines, parted

_SECRETS_DIR: Final = "provider-secrets"

__all__ = (
    "KEY",
    "LABEL",
    "MODELS",
    "ORIGIN",
    "PROVIDER_ID",
    "ensure_engine_started",
    "infer_step",
    "is_on",
    "opener",
    "request_step",
    "switch",
    "switch_path",
)

PROVIDER_ID: Final = "on-device"
KEY: Final = "local"
LABEL: Final = "On-device"
ORIGIN: Final = "http://127.0.0.1:8123/v1"
_SCHEMA: Final = "synth.on-device-use.v1"
_RECORD: Final = {"schema": _SCHEMA, "provider": PROVIDER_ID, "origin": ORIGIN}
_BASE_FAULTS: Final = (OSError, ValueError, RecursionError)


def _models() -> tuple[str, ...]:
    routes = provider_routes(PROVIDER_ID)
    if routes is None:
        raise ValueError("model_routes.json has no on-device provider")
    # Engines can publish draft weights alongside the chat target in /models.
    # Keep retired routes recognizable to history without sending a step to one.
    return tuple(name for name in routes.models if not documented_catalog_entry(name).visibility.hidden)


MODELS: Final = _models()
_STOP_MODEL: Final = "Inkling-2-Mini-UD-Q4_K_M"


def switch_path(owner: Path) -> Path:
    return owner / _SECRETS_DIR / f"{KEY}.agents"


def is_on(owner: Path | None = None) -> bool:
    """Whether agents may use it. Reads one file; says nothing about the engine. No clear answer is a no."""
    try:
        from .notebook_provider_registry import ProviderRegistryError, _owner_lock, _read_private_file
        from .notebook_runtime import RuntimeConfigError, default_owner_dir, resolve_owner_dir
    except ImportError:
        return False
    if owner is None and not os.path.lexists(os.environ.get("SYNTH_NOTEBOOK_STATE") or default_owner_dir()):
        return False
    try:
        place = resolve_owner_dir(create=False) if owner is None else owner
        with _owner_lock(place, exclusive=False):
            text, fault = _read_private_file(switch_path(place))
        return fault is None and text is not None and json.loads(text) == _RECORD
    except (RuntimeConfigError, ProviderRegistryError, *_BASE_FAULTS):
        return False


def _engine_start_script() -> Path | None:
    # Only the lab's own Macs have this script. Elsewhere the person starts the engine.
    if BUILD_EDITION is Edition.PUBLIC:
        return None
    override = os.environ.get("SYNTH_ON_DEVICE_ENGINE_START", "").strip()
    if override:
        cand = Path(override).expanduser()
        return cand if cand.is_file() else None
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    default = Path.home() / "GitHub" / "artifacts" / "synth-code-local-ai" / "bin" / "start_engine.sh"
    return default if default.is_file() else None


def _require_loopback_origin(origin: str) -> ValidatedLoopbackEndpoint:
    """Refuse any origin that is not a plain loopback HTTP endpoint on this Mac."""
    endpoint = validate_loopback_url(origin)
    if endpoint.host == "localhost":
        try:
            infos = socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM)
        except OSError as fault:
            raise shoal.ShoalError("on_device_unreachable", detail=str(fault)) from fault
        if not infos:
            refuse_non_loopback("localhost resolved to no addresses")
        for _family, _kind, _proto, _canon, sockaddr in infos:
            raw_ip = str(sockaddr[0]).split("%", 1)[0]
            try:
                parsed_ip = ipaddress.ip_address(raw_ip)
            except ValueError as fault:
                raise LocalRuntimeError(
                    LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED, "localhost resolved to invalid IP"
                ) from fault
            if not parsed_ip.is_loopback:
                refuse_non_loopback(f"localhost resolved to non-loopback IP {raw_ip!r}")
    return endpoint


def _engine_reachable(origin: str = ORIGIN) -> bool:
    try:
        endpoint = _require_loopback_origin(origin)
    except (LocalRuntimeError, shoal.ShoalError):
        return False
    req = request.Request(f"{endpoint.base_url}/models", method="GET")
    try:
        with opener().open(req, timeout=LIMITS.on_device_list_timeout_seconds) as resp:
            return getattr(resp, "status", 200) == 200
    except (error.URLError, OSError, HTTPException, ValueError):
        return False


def ensure_engine_started(owner: Path | None = None) -> bool:
    """Start the local oMLX engine in the background when On-device is enabled and not yet listening.

    Never downloads anything and does nothing while the On-device switch is off.
    """
    if os.environ.get("SYNTH_ON_DEVICE_NO_AUTOSTART"):
        return False
    if not is_on(owner):
        return False
    if _engine_reachable():
        return True
    script = _engine_start_script()
    if script is None:
        return False
    try:
        subprocess.Popen(
            ["/bin/zsh", str(script)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def switch(on: bool, owner: Path | None = None) -> bool:
    """Turn it on or off, and say which it is now. Once it is off, the next model step is refused."""
    from .notebook_project import ProjectError, _write
    from .notebook_provider_registry import ProviderRegistryError, _owner_lock
    from .notebook_runtime import resolve_owner_dir

    place = resolve_owner_dir() if owner is None else owner
    path = switch_path(place)
    with _owner_lock(place, exclusive=True):
        if not on:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                _write(folder, path.name, json.dumps(_RECORD, sort_keys=True).encode() + b"\n")
            except ProjectError as fault:
                raise ProviderRegistryError("on_device_not_written", str(fault)) from fault
            finally:
                os.close(folder)
    return is_on(place)


def opener() -> request.OpenerDirector:
    return request.build_opener(request.ProxyHandler({}), shoal.SameOrigin())


def _step_project(step: Mapping[str, object], project: Path | None) -> Path | None:
    if project is not None:
        return project
    for field in ("workspace", "project"):
        raw = step.get(field)
        if isinstance(raw, Path):
            return raw
        if isinstance(raw, str) and raw.strip():
            return Path(raw)
    return None


def _session_label(step: Mapping[str, object]) -> Label:
    try:
        return Label[str(step.get("session_label", "public")).upper()]
    except KeyError as fault:
        raise model_request.RequestRefused(model_access.MODEL_CLOSED, "The label of this session is not known") from fault


def _chat_body(step: Mapping[str, object], *, lines: tuple[str, ...] = ()) -> dict[str, object]:
    if step.get("provider") != PROVIDER_ID or step.get("model") not in MODELS:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "not an on-device model")
    # The local template defaults to high. Use the same explicit default for
    # old journal entries, new turns, and the tool-free checkpoint worker.
    routes = provider_routes(PROVIDER_ID)
    if routes is None:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "missing on-device model routes")
    level = step.get("effort")
    effort = routes.efforts.default if level is None else level
    if not isinstance(effort, str) or effort not in routes.efforts.levels:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "unsupported on-device reasoning effort")
    if step.get("effort_update") is not None:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "on-device effort changes require a fresh prefix")
    plain = shoal.step_body({**step, "provider": shoal.STEP_MODEL}, stream=True, effort=None, pictures=False)
    instructions = str(plain.get("instructions") or "")
    if lines:
        instructions = Lines(lines).added_to(instructions)
    asked = plain.get("max_output_tokens")
    body: dict[str, object] = {
        "model": step["model"],
        "reasoning_effort": effort,
        "messages": _translate_messages(instructions, list(plain.get("input") or ())),
        "max_tokens": min(asked, LIMITS.step_output_tokens) if type(asked) is int and asked > 0 else LIMITS.step_output_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if plain["tool_choice"] != "none" and (tools := _translate_tools(plain.get("tools"))):
        body["tools"] = tools
    return body


def _post(body: Mapping[str, object], *, origin: str, identity: str, limit: int, on_event, via: request.OpenerDirector) -> Mapping[str, object]:
    endpoint = _require_loopback_origin(origin)
    payload = shoal.ready_body(json.dumps(body, ensure_ascii=False).encode(), on_event)
    call = request.Request(
        f"{endpoint.base_url}/chat/completions", data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    try:
        answer = via.open(call, timeout=shoal.SOCKET_IDLE_TIMEOUT_SECONDS)
    except error.HTTPError as fault:
        said = fault.read(LIMITS.account_http_response_bytes_max).decode("utf-8", errors="replace")
        raise shoal.ShoalError("on_device_failed", status=fault.code, detail=f"HTTP {fault.code}: {said:.300}") from fault
    except (OSError, HTTPException) as fault:
        raise shoal.ShoalError("on_device_unreachable", detail=str(fault)) from fault
    with answer:
        return joined_reply(
            answer, identity, limit=limit, on_event=on_event,
            stop_model=_STOP_MODEL if body["model"] == _STOP_MODEL else None,
        )


def _calls(message: Mapping[str, object], body: Mapping[str, object], turn: str) -> list[shoal.FunctionCall]:
    schemas = {tool["function"]["name"]: tool["function"]["parameters"] for tool in body.get("tools", ())}
    calls = []
    for index, call in enumerate(message["tool_calls"]):
        name = call["function"]["name"]
        if not isinstance(name, str) or not name:
            raise shoal.ShoalError("invalid_response", detail="a call without a name")
        calls.append(shoal.FunctionCall(
            item=f"{turn}:fc:{index}", call_id=str(call["id"] or f"{turn}:call:{index}"), name=name,
            arguments=_normalize_tool_arguments(name, call["function"]["arguments"], schemas),
        ))
    return calls


def request_step(
    step: Mapping[str, object], *, on_event: Callable[[Mapping[str, object]], None] | None = None,
    origin: str = ORIGIN, project: Path | None = None, home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """One stateless step. The text is shown as it comes."""
    endpoint = _require_loopback_origin(origin)
    clean_step, lines = parted(step)
    body = _chat_body(clean_step, lines=lines)
    if (target_project := _step_project(clean_step, project)) is not None:
        route = model_access.Route(PROVIDER_ID, str(body["model"]), origin=endpoint.base_url)
        model_request.admit(target_project, route, home, environ, read=_session_label(clean_step))
    outgoing.keep_here(lines, leaves=False)
    key = shoal.step_idempotency_key(clean_step["identity"], clean_step["step"])
    turn = f"on_device_{key}"
    reply = dev_wire.observe(
        _post, key, body, origin=endpoint.base_url, identity=turn,
        limit=AdapterBudgets.resolve(clean_step).adapter_stdout_bytes,
        on_event=on_event, via=opener(),
    )
    message = reply["choices"][0]["message"]
    text = message["content"]
    messages = [{"item": f"{turn}:text", "content_index": 0, "text": text}] if text else []
    calls = _calls(message, body, turn) if shoal.offers_tools(shoal.StepRole(clean_step["role"]), clean_step) else []
    disposition = {}
    if not messages and not calls and not shoal.empty_output_allowed(clean_step):
        if clean_step["role"] != shoal.StepRole.CORE or body["model"] != _STOP_MODEL or reply.get("one_stop") is not True:
            raise shoal.StepInvalid(shoal.StepInvalidCode.EMPTY_STEP_OUTPUT, "response carried no text and no function call")
        # Core decides whether another step is safe. Never resend the request from the adapter.
        disposition["disposition"] = shoal.StepDisposition.COMPLETED_EMPTY
    return {
        **disposition,
        "provider": PROVIDER_ID,
        "organization": None,
        "request_idempotency_key": key,
        "shoal_receipt_id": None,
        "accounting": {
            "usage_record": {"status": "unreported", "reason": UnreportedReason.ON_DEVICE.value},
            "funding_source": {"status": "reported", "value": "local"},
        },
        "pricing": None,
        "model": body["model"],
        "checkpoint": None,
        "turn": turn,
        "step": clean_step["step"],
        "messages": messages,
        "function_calls": calls,
        "usage": _normalize_usage(reply["usage"]),
        "fixture": False,
        "history_verified": False,
    }


@contextmanager
def _engine_slot(owner: Path, *, wait_seconds: float) -> Iterator[None]:
    """Serialize separate notebook runtimes without blocking changes to the owner's settings."""
    import fcntl

    from .notebook_lock import let_go
    from .notebook_provider_registry import private_owner

    path = private_owner(owner) / ".on-device-inference.lock"
    try:
        handle = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600)
    except OSError as fault:
        raise shoal.ShoalError("on_device_lock_unavailable", stage="admission") from fault
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise shoal.ShoalError("on_device_lock_unavailable", stage="admission")
        deadline = time.monotonic() + wait_seconds
        held = shoal.supervisor_custody()
        while held():
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise shoal.ShoalError("on_device_busy", stage="admission") from busy
                time.sleep(min(remaining, LIMITS.provider_retry_custody_poll_seconds))
            except OSError as fault:
                raise shoal.ShoalError("on_device_lock_unavailable", stage="admission") from fault
            else:
                break
        else:
            raise shoal.AttemptCustodyLost()
        yield
    finally:
        let_go(handle)


def infer_step(
    step: Mapping[str, object], *, on_event=None, project: Path | None = None,
    home: Path | None = None, environ: Mapping[str, str] | None = None, wait_for_slot: bool = True,
) -> dict[str, object]:
    from .provider_fault import Code, Fault, ProviderFault, exception_fault

    if not is_on():
        raise ProviderFault(exception_fault(shoal.ShoalError("on_device_off")))
    from .notebook_runtime import resolve_owner_dir

    owner = resolve_owner_dir(create=False)
    try:
        with _engine_slot(owner, wait_seconds=LIMITS.provider_admission_wait_seconds if wait_for_slot else 0):
            # A queued request never extends the lifetime of the owner's original consent.
            if not is_on(owner):
                raise ProviderFault(exception_fault(shoal.ShoalError("on_device_off")))
            return request_step(step, on_event=on_event, project=project, home=home, environ=environ)
    except model_request.RequestRefused as refused:
        raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, refused.detail)) from refused
