"""First-class Morph OpenAI-compatible step provider for Agents Core and side agents.

Reads the owner's Morph API key from Synth Code's private notebook provider registry
(`providers.json`), persistent `~/.synth-code/`, `$MORPH_API_KEY`, or private `0600`
`~/.hillclimb/.env.hillclimb`. Never prints or logs credentials.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from socket import gaierror
from time import monotonic
from time import sleep as _default_sleep
from urllib import error, request
from urllib.parse import urlparse
from uuid import uuid4

from . import dev_wire, shoal
from .limits import LIMITS
from .limits_python import LIMITS as PY_LIMITS
from .model_routes import provider_routes
from .provider_frames import AdapterBudgets
from .versioning import HOST_RELEASE

__all__ = [
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "EFFORTS",
    "MODELS",
    "MODEL_CATALOG",
    "MORPH_ORIGIN",
    "PROVIDER_ID",
    "ModelSpec",
    "MorphAuth",
    "infer_step",
    "is_connected",
    "read_auth",
    "request_step",
]

PROVIDER_ID = "morph-subscription"
MORPH_ORIGIN = "https://api.morphllm.com/v1"
DEFAULT_MODEL = "morph-dsv41flash-1214"
DEFAULT_EFFORT = "medium"
EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_MIN_REASONING_TOKENS = 4096
_MORPH_MAX_OUTPUT_TOKENS = 65_536
_EFFORT_STEP_DOWN: Mapping[str, str] = {
    "max": "high",
    "xhigh": "high",
    "high": "medium",
    "medium": "low",
    "low": "minimal",
}
_RETRYABLE_HTTP_STATUS = frozenset({429, 503})
_EMPTY_REASONING_NUDGE = (
    "Your previous step exhausted its thinking budget without emitting a tool call or final answer. "
    "Keep reasoning brief and emit your next tool call or final answer now."
)


def _min_tokens_for_effort(effort: object, *, cap: int) -> int:
    floors = {
        "minimal": 8_192,
        "low": 8_192,
        "medium": 16_384,
        "high": 32_768,
        "xhigh": 65_536,
        "max": 65_536,
    }
    floor = floors.get(effort, _MIN_REASONING_TOKENS) if isinstance(effort, str) else _MIN_REASONING_TOKENS
    return min(floor, cap)


@dataclass(frozen=True, slots=True)
class ModelSpec:
    model: str
    max_output_tokens: int = _MORPH_MAX_OUTPUT_TOKENS
    efforts: tuple[str, ...] = EFFORTS
    default_effort: str = DEFAULT_EFFORT


@dataclass(frozen=True, slots=True)
class MorphAuth:
    api_key: str = field(repr=False)
    base_url: str
    source: str


def _build_catalog() -> Mapping[str, ModelSpec]:
    routes = provider_routes(PROVIDER_ID)
    if routes is not None and routes.models:
        return {mid: ModelSpec(mid) for mid in routes.models}
    return {DEFAULT_MODEL: ModelSpec(DEFAULT_MODEL)}


MODEL_CATALOG: Mapping[str, ModelSpec] = _build_catalog()
MODELS: tuple[str, ...] = tuple(MODEL_CATALOG)


def _read_private_bytes(path: Path, *, max_bytes: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
            return None
        if info.st_size > max_bytes:
            return None
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(max_bytes + 1)
        return data if len(data) <= max_bytes else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_private_secret(path: Path, *, max_bytes: int = 16 * 1024) -> str | None:
    data = _read_private_bytes(path, max_bytes=max_bytes)
    if data is None:
        return None
    val = data.decode("utf-8", errors="replace").strip()
    return val if val and "\n" not in val and "\r" not in val else None


def _read_dotenv_key(path: Path, env_var: str) -> str | None:
    raw = _read_private_bytes(path, max_bytes=128 * 1024)
    if raw is None:
        return None
    for raw_line in raw.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.removeprefix("export ").split("=", 1)
        if k.strip() == env_var:
            val = v.strip().strip('"').strip("'")
            if val and val != "workshop-proxy":
                return val
    return None


def _is_temp_path(path: Path) -> bool:
    resolved = path.resolve(strict=False)
    roots = (
        Path("/tmp"), Path("/private/tmp"), Path("/var/folders"), Path("/private/var/folders"),
        Path(tempfile.gettempdir()).resolve(strict=False),
    )
    return any(resolved == root or root in resolved.parents for root in roots) or any(
        part.startswith("pytest-of-") for part in resolved.parts
    )


def _global_dir() -> Path:
    return Path.home() / ".synth-code"


def _global_allowed(own: Path, gdir: Path) -> bool:
    if (os.environ.get("SYNTH_TEST_ISOLATE_PROVIDERS") or "").strip() == "1":
        return False
    return not (_is_temp_path(own) and not _is_temp_path(gdir))


def _write_private_atomic(target: Path, payload: bytes) -> None:
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pinfo = parent.lstat()
    if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != os.getuid():
        raise OSError("unsafe_parent")
    if pinfo.st_mode & 0o077:
        os.chmod(parent, 0o700)
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp_name = f".{target.name}.{uuid4().hex}.tmp"
    replaced = False
    try:
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, target.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        os.fsync(dir_fd)
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        os.close(dir_fd)


def _default_owner_dir() -> Path:
    raw = os.environ.get("SYNTH_NOTEBOOK_STATE")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "Library/Application Support/Synth Code/notebook-profile"


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_base_url(raw: str | None, *, default: str, error_code: str) -> str:
    """Require https:// or loopback http:// (127.0.0.1 / localhost / ::1) with parsed hostname."""
    candidate = (raw or "").strip()
    if not candidate:
        return default
    if any(ch in candidate for ch in ("\r", "\n", "\x00", "\\")) or any(
        ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in candidate
    ):
        raise shoal.ShoalError(error_code, detail="base_url contains forbidden characters")
    try:
        parsed = urlparse(candidate)
        _ = parsed.port
    except ValueError as exc:
        raise shoal.ShoalError(error_code, detail="base_url is malformed") from exc
    if parsed.username is not None or parsed.password is not None:
        raise shoal.ShoalError(error_code, detail="base_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise shoal.ShoalError(error_code, detail="base_url must not contain query or fragment")
    host = (parsed.hostname or "").lower()
    if not host:
        raise shoal.ShoalError(error_code, detail="base_url must include a hostname")
    if parsed.scheme == "https" or (parsed.scheme == "http" and host in _LOOPBACK_HOSTS):
        return candidate.rstrip("/")
    raise shoal.ShoalError(error_code, detail="base_url must use https:// or loopback http://")


def _read_global_auth(gdir: Path) -> MorphAuth | None:
    base_url = MORPH_ORIGIN
    if gdir.is_dir():
        try:
            from . import notebook_provider_registry as reg

            profile = reg.get_provider(gdir, "morph")
            base_url = _validate_base_url(profile.base_url, default=MORPH_ORIGIN, error_code="morph_base_url_invalid")
            secret, matched, _ = reg.resolve_provider_secret(gdir, profile, env={})
            if secret:
                return MorphAuth(api_key=secret, base_url=base_url, source=matched or "global:providers.json")
        except shoal.ShoalError:
            raise
        except (ImportError, OSError, ValueError, KeyError):
            pass
    for name in ("morph.secret", "morph.key"):
        if (secret := _read_private_secret(gdir / "provider-secrets" / name)):
            return MorphAuth(api_key=secret, base_url=base_url, source=f"global:{name}")
    if (dotenv_key := _read_dotenv_key(gdir / ".env", "MORPH_API_KEY")):
        return MorphAuth(api_key=dotenv_key, base_url=base_url, source="global:.env")
    return None


def read_auth(*, owner: Path | None = None) -> MorphAuth:
    """Resolve the owner's Morph API key and base URL from local private config (read-only)."""
    own = owner or _default_owner_dir()
    gdir = _global_dir()
    allow_global = _global_allowed(own, gdir)

    # 1. Synth Code notebook provider registry (`providers.json`)
    if own.is_dir():
        try:
            from . import notebook_provider_registry as reg

            profile = reg.get_provider(own, "morph")
            secret, matched, _ = reg.resolve_provider_secret(own, profile)
            if secret:
                base_url = _validate_base_url(
                    profile.base_url, default=MORPH_ORIGIN, error_code="morph_base_url_invalid"
                )
                return MorphAuth(
                    api_key=secret,
                    base_url=base_url,
                    source=matched or "providers.json",
                )
        except shoal.ShoalError:
            raise
        except (ImportError, OSError, ValueError, KeyError):
            pass

    # 2. Persistent ~/.synth-code/providers.json (+ provider-secrets/morph.secret or .env)
    if allow_global:
        global_auth = _read_global_auth(gdir)
        if global_auth is not None:
            return global_auth

    # 3. Direct environment variable
    env_key = (os.environ.get("MORPH_API_KEY") or "").strip()
    if env_key:
        base = _validate_base_url(
            os.environ.get("MORPH_BASE_URL"), default=MORPH_ORIGIN, error_code="morph_base_url_invalid"
        )
        return MorphAuth(api_key=env_key, base_url=base, source="env:MORPH_API_KEY")

    # 4. Private 0600 ~/.hillclimb/.env.hillclimb fallback
    hc = Path.home() / ".hillclimb/.env.hillclimb"
    key = _read_dotenv_key(hc, "MORPH_API_KEY")
    if key:
        return MorphAuth(api_key=key, base_url=MORPH_ORIGIN, source="dotenv:.env.hillclimb")

    raise shoal.ShoalError("morph_auth_missing")


def is_connected(*, owner: Path | None = None) -> bool:
    try:
        read_auth(owner=owner)
        return True
    except shoal.ShoalError:
        return False


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _translate_messages(instructions: str, items: list[Mapping[str, object]]) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})
    pending_calls: list[dict[str, object]] = []

    def flush_calls() -> None:
        if pending_calls:
            messages.append({"role": "assistant", "content": None, "tool_calls": list(pending_calls)})
            pending_calls.clear()

    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            raw_args = item.get("arguments")
            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {})
            pending_calls.append(
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": args_str}}
            )
            continue
        flush_calls()
        if kind == "function_call_output":
            call_id = str(item.get("call_id") or "")
            output = item.get("output")
            text = output if isinstance(output, str) else json.dumps(output)
            messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
            continue
        role = str(item.get("role") or "user")
        if role == "developer":
            role = "system"
        text = _content_text(item.get("content"))
        if text:
            messages.append({"role": role, "content": text})
    flush_calls()
    return messages or [{"role": "user", "content": ""}]


def _translate_tools(raw_tools: object) -> list[dict[str, object]]:
    if not isinstance(raw_tools, list):
        return []
    out: list[dict[str, object]] = []
    for tool in raw_tools:
        if not isinstance(tool, Mapping) or tool.get("type") != "function":
            continue
        fn: dict[str, object] = {
            "name": str(tool.get("name") or ""),
            "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
        }
        if isinstance(tool.get("description"), str) and tool["description"]:
            fn["description"] = tool["description"]
        out.append({"type": "function", "function": fn})
    return out


def _chat_body(step: Mapping[str, object], *, stream: bool = True) -> dict[str, object]:
    if step.get("provider") != PROVIDER_ID:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, f"provider is not {PROVIDER_ID}")
    model = str(step.get("model") or DEFAULT_MODEL)
    if not model.isprintable():
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "model is not a model id")
    v3 = shoal.step_body({**step, "provider": shoal.STEP_MODEL}, stream=stream, effort=None, pictures=False)
    messages = _translate_messages(str(v3.get("instructions") or ""), list(v3.get("input") or ()))
    requested_max = v3.get("max_output_tokens")
    max_tokens = int(requested_max) if type(requested_max) is int and requested_max > 0 else 16_384
    effort = step.get("effort")
    if isinstance(effort, str) and effort in EFFORTS and effort != "none":
        max_tokens = max(max_tokens, _min_tokens_for_effort(effort, cap=_MORPH_MAX_OUTPUT_TOKENS))
    body: dict[str, object] = {
        "model": model,
        "messages": messages,
        "max_tokens": min(max_tokens, _MORPH_MAX_OUTPUT_TOKENS),
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    if isinstance(effort, str) and effort in EFFORTS:
        body["reasoning_effort"] = effort
    tools = _translate_tools(v3.get("tools"))
    if tools and v3["tool_choice"] != "none":
        body["tools"] = tools
    return body


def _non_neg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _reasoning_text(mapping: Mapping[str, object]) -> str:
    raw = mapping.get("reasoning_content")
    if isinstance(raw, str) and raw:
        return raw
    alt = mapping.get("reasoning")
    return alt if isinstance(alt, str) and alt else ""


def _emit_delta(on_event, kind: str, item_id: str, delta: str) -> None:
    if on_event is not None:
        on_event({"type": kind, "item_id": item_id, "content_index": 0, "delta": delta})


def _merge_tool_call_delta(tool_calls_by_idx: dict[int, dict[str, str]], tc_deltas: list[object]) -> None:
    for pos, tc in enumerate(tc_deltas):
        if not isinstance(tc, Mapping):
            continue
        raw_idx = tc.get("index")
        idx = raw_idx if type(raw_idx) is int and raw_idx >= 0 else pos
        slot = tool_calls_by_idx.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        tc_id = tc.get("id")
        if isinstance(tc_id, str) and tc_id and tc_id != slot["id"]:
            slot["id"] = tc_id if not slot["id"] else slot["id"] + tc_id
        fn = tc.get("function")
        if isinstance(fn, Mapping):
            fn_name = fn.get("name")
            if isinstance(fn_name, str) and fn_name and fn_name != slot["name"]:
                slot["name"] = fn_name if not slot["name"] else slot["name"] + fn_name
            if isinstance(fn.get("arguments"), str):
                slot["arguments"] += fn["arguments"]


def _parse_sse_stream(
    resp,
    *,
    first_line: bytes | None,
    auth: MorphAuth,
    budgets: AdapterBudgets,
    started: float,
    default_turn_id: str,
    on_event=None,
) -> dict[str, object]:
    line_limit, max_bytes = max(1, budgets.provider_line_bytes), budgets.adapter_stdout_bytes
    total_bytes, reasoning_chars = 0, 0
    turn_id: str | None = None
    content_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, str]] = {}
    usage_raw: Mapping[str, object] | None = None
    ttft_ms: float | None = None
    finish_reason: str | None = None
    emitted_text = False
    data_lines: list[str] = []

    def mark_ttft() -> None:
        nonlocal ttft_ms
        if ttft_ms is None:
            ttft_ms = (monotonic() - started) * 1000.0

    def process_event(payload: str) -> bool:
        nonlocal turn_id, reasoning_chars, usage_raw, emitted_text, finish_reason
        stripped = payload.strip()
        if not stripped:
            return False
        if stripped == "[DONE]":
            return True
        try:
            chunk = json.loads(stripped)
        except ValueError as exc:
            raise shoal.ShoalError("morph_response_invalid") from exc
        if not isinstance(chunk, Mapping):
            return False
        if isinstance(chunk.get("error"), Mapping):
            detail = shoal.without_credential(json.dumps(chunk["error"]).encode("utf-8"), auth.api_key)
            raise shoal.ShoalError("morph_stream_error", detail=detail.decode("utf-8", errors="replace")[:LIMITS.notebook_provider_error_chars_max])
        if turn_id is None and isinstance(chunk.get("id"), str) and chunk["id"]:
            turn_id = chunk["id"]
        if isinstance(chunk.get("usage"), Mapping):
            usage_raw = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
            return False
        fr = choices[0].get("finish_reason")
        if isinstance(fr, str) and fr:
            finish_reason = fr
        delta = choices[0].get("delta") if isinstance(choices[0].get("delta"), Mapping) else choices[0].get("message")
        if not isinstance(delta, Mapping):
            return False
        r_chunk = _reasoning_text(delta)
        if r_chunk:
            mark_ttft()
            reasoning_chars += len(r_chunk)
            turn_id = turn_id or default_turn_id
            _emit_delta(on_event, "response.reasoning_text.delta", f"{turn_id}:rsn:0", r_chunk)
        t_chunk = delta.get("content")
        if isinstance(t_chunk, str) and t_chunk:
            mark_ttft()
            content_parts.append(t_chunk)
            turn_id = turn_id or default_turn_id
            if on_event is not None:
                _emit_delta(on_event, "response.output_text.delta", f"{turn_id}:msg:0", t_chunk)
                emitted_text = True
        tc_deltas = delta.get("tool_calls")
        if isinstance(tc_deltas, list) and tc_deltas:
            mark_ttft()
            _merge_tool_call_delta(tool_calls_by_idx, tc_deltas)
        return False

    pending, done = first_line, False
    while not done:
        raw_line = pending if pending is not None else resp.readline(line_limit + 1)
        pending = None
        if not raw_line:
            break
        if len(raw_line) > line_limit:
            raise shoal.ShoalError("morph_response_too_large")
        total_bytes += len(raw_line)
        if total_bytes > max_bytes:
            raise shoal.ShoalError("morph_response_too_large")
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data_lines:
                done = process_event("\n".join(data_lines))
                data_lines.clear()
        elif line.startswith("data:"):
            data_lines.append(line[6:] if line[5:6] == " " else line[5:])
    if not done and data_lines:
        done = process_event("\n".join(data_lines))
    if not done and finish_reason is None:
        raise shoal.StreamInterrupted("incomplete_stream")

    message: dict[str, object] = {"role": "assistant", "content": "".join(content_parts)}
    if tool_calls_by_idx:
        message["tool_calls"] = [
            {"id": s["id"], "type": "function", "function": {"name": s["name"], "arguments": s["arguments"]}}
            for _, s in sorted(tool_calls_by_idx.items())
        ]
    return {
        "id": turn_id or default_turn_id, "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": dict(usage_raw) if usage_raw is not None else None,
        "_reasoning_chars": reasoning_chars, "_ttft_ms": ttft_ms, "_streamed_text": emitted_text,
        "_finish_reason": finish_reason,
    }


def _parse_json_response(raw: bytes, *, started: float) -> dict[str, object]:
    ttft_ms = (monotonic() - started) * 1000.0
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise shoal.ShoalError("morph_response_invalid") from exc
    if not isinstance(parsed, Mapping):
        raise shoal.ShoalError("morph_response_invalid")
    choices = parsed.get("choices")
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
    msg = first.get("message") if isinstance(first, Mapping) else {}
    fr = first.get("finish_reason") if isinstance(first, Mapping) and isinstance(first.get("finish_reason"), str) else None
    return {
        **parsed, "_reasoning_chars": len(_reasoning_text(msg)) if isinstance(msg, Mapping) else 0,
        "_ttft_ms": ttft_ms, "_streamed_text": False, "_finish_reason": fr,
    }


def _read_bounded_json(resp, prefix: bytes, *, limit: int, started: float) -> dict[str, object]:
    raw = prefix + resp.read(max(0, limit + 1 - len(prefix)))
    if len(raw) > limit:
        raise shoal.ShoalError("morph_response_too_large")
    return _parse_json_response(raw, started=started)


def _retry_after_seconds(exc: error.HTTPError, attempt: int) -> float:
    headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if headers is not None and hasattr(headers, "get") else None
    if isinstance(raw, str):
        with contextlib.suppress(ValueError):
            val = float(raw.strip())
            if val > 0:
                return min(val, 10.0)
    return min(0.75 * (2**attempt), 6.0)


class _ChatRequest(request.Request):
    """Once the opener reads the body, transmission is possible even without a status line."""

    body_exposed = False

    @request.Request.data.getter
    def data(self):
        self.body_exposed = True
        return super().data


def _post_chat_once(
    body: Mapping[str, object], *, auth: MorphAuth, opener=None,
    budgets: AdapterBudgets, on_event=None, default_turn_id: str = "morph_turn",
    idempotency_key: str | None = None,
    on_response_started: Callable[[], None] | None = None,
) -> Mapping[str, object]:
    safe_base = _validate_base_url(auth.base_url, default=MORPH_ORIGIN, error_code="morph_base_url_invalid")
    payload_bytes = shoal.ready_body(json.dumps(body, ensure_ascii=False).encode("utf-8"), on_event)
    accept = "text/event-stream, application/json" if body.get("stream") else "application/json"
    req_headers = {
        "Authorization": f"Bearer {auth.api_key}", "Content-Type": "application/json",
        "Accept": accept, "User-Agent": f"SynthCode/{HOST_RELEASE}",
    }
    if idempotency_key:
        req_headers["Idempotency-Key"] = idempotency_key
    req = _ChatRequest(
        f"{safe_base}/chat/completions", data=payload_bytes, method="POST",
        headers=req_headers,
    )
    started, limit = monotonic(), budgets.adapter_stdout_bytes
    req.body_exposed = False
    try:
        response = (opener or shoal.opener()).open(req, timeout=shoal.SOCKET_IDLE_TIMEOUT_SECONDS)
    except error.HTTPError:
        raise  # Explicit refusals have their own retry policy.
    except OSError as exc:
        cause = getattr(exc, "reason", exc)
        if req.body_exposed and not isinstance(cause, (ConnectionRefusedError, gaierror)):
            raise shoal.ShoalError("dispatch_outcome_requires_reconciliation") from exc
        raise
    with response as resp:
        if on_response_started is not None:
            on_response_started()
        headers = getattr(resp, "headers", None)
        ctype = str(headers.get("Content-Type") or "").lower() if headers is not None and hasattr(headers, "get") else ""
        if hasattr(resp, "readline") and "text/event-stream" in ctype:
            return _parse_sse_stream(
                resp, first_line=None, auth=auth, budgets=budgets,
                started=started, default_turn_id=default_turn_id, on_event=on_event,
            )
        if "application/json" in ctype or not hasattr(resp, "readline"):
            return _read_bounded_json(resp, b"", limit=limit, started=started)
        line_limit = max(1, budgets.provider_line_bytes)
        first_line = resp.readline(line_limit + 1)
        if len(first_line) > line_limit:
            raise shoal.ShoalError("morph_response_too_large")
        seen = len(first_line)
        while first_line and not first_line.strip():
            if seen > limit:
                raise shoal.ShoalError("morph_response_too_large")
            first_line = resp.readline(line_limit + 1)
            if len(first_line) > line_limit:
                raise shoal.ShoalError("morph_response_too_large")
            seen += len(first_line)
        if first_line.lstrip().startswith((b"data:", b"event:", b":")):
            return _parse_sse_stream(
                resp, first_line=first_line, auth=auth, budgets=budgets,
                started=started, default_turn_id=default_turn_id, on_event=on_event,
            )
        return _read_bounded_json(resp, first_line, limit=limit, started=started)


def _post_chat(
    body: Mapping[str, object], *, auth: MorphAuth, opener=None,
    budgets: AdapterBudgets, on_event=None, default_turn_id: str = "morph_turn",
    idempotency_key: str | None = None,
    sleep=_default_sleep, max_retries: int = 3,
) -> Mapping[str, object]:
    for attempt in range(max_retries + 1):
        response_started = False
        output_seen = False

        def _mark_started() -> None:
            nonlocal response_started
            response_started = True

        def _track_event(event: Mapping[str, object]) -> None:
            nonlocal output_seen
            event_type = event.get("type")
            if isinstance(event_type, str) and (
                event_type.endswith(".delta") or event_type == "synth_code.chat_tool_delta"
            ):
                output_seen = True
            if on_event is not None:
                on_event(event)

        try:
            return _post_chat_once(
                body, auth=auth, opener=opener, budgets=budgets,
                on_event=_track_event if on_event is not None else None,
                default_turn_id=default_turn_id,
                on_response_started=_mark_started,
                idempotency_key=idempotency_key,
            )
        except error.HTTPError as exc:
            if exc.code in (408, 500, 502, 504):
                exc.close()
                raise shoal.ShoalError("dispatch_outcome_requires_reconciliation", status=exc.code) from exc
            detail = shoal.without_credential(exc.read(LIMITS.account_http_response_bytes_max), auth.api_key)
            code = "morph_auth_expired" if exc.code in (401, 403) else (
                "rate_limit_exceeded" if exc.code == 429 else f"morph_http_{exc.code}"
            )
            if exc.code in _RETRYABLE_HTTP_STATUS and attempt < max_retries:
                delay = _retry_after_seconds(exc, attempt)
                if on_event is not None:
                    on_event({
                        "type": shoal.RETRYING_EVENT,
                        "attempt": attempt + 2,
                        "code": code,
                        "upstream_status": exc.code,
                        "delay_seconds": delay,
                    })
                sleep(delay)
                continue
            raise shoal.ShoalError(code, status=exc.code, detail=detail.decode("utf-8", errors="replace")[:LIMITS.notebook_provider_error_chars_max]) from exc
        except (HTTPException, TimeoutError) as exc:
            # A missing status line or cut response cannot prove the POST was refused.
            raise shoal.ShoalError("dispatch_outcome_requires_reconciliation") from exc
        except OSError as exc:
            if isinstance(getattr(exc, "reason", None), (TimeoutError, ConnectionResetError, BrokenPipeError)):
                raise shoal.ShoalError("dispatch_outcome_requires_reconciliation") from exc
            detail = shoal.without_credential(str(exc).encode("utf-8", errors="replace"), auth.api_key).decode("utf-8", errors="replace")
            if response_started or output_seen:
                raise shoal.StreamInterrupted(
                    "incomplete_stream",
                    detail=detail[:LIMITS.notebook_provider_error_chars_max],
                ) from exc
            if attempt < max_retries:
                delay = min(0.75 * (2**attempt), PY_LIMITS.morph_retry_seconds)
                if on_event is not None:
                    on_event({
                        "type": shoal.RETRYING_EVENT,
                        "attempt": attempt + 2,
                        "code": "morph_unreachable",
                        "upstream_status": None,
                        "delay_seconds": delay,
                    })
                sleep(delay)
                continue
            raise shoal.ShoalError("morph_unreachable", detail=detail[:LIMITS.notebook_provider_error_chars_max]) from exc
    raise shoal.ShoalError("morph_unreachable", detail="retry loop exhausted")


def _first_int(*candidates: object) -> int | None:
    return next((val for cand in candidates if (val := _non_neg_int(cand)) is not None), None)


def _normalize_usage(
    raw: object,
    *,
    reasoning_chars: int = 0,
    ttft_ms: float | None = None,
) -> dict[str, object] | None:
    result: dict[str, object] = {}
    reasoning_tok: int | None = None
    if isinstance(raw, Mapping):
        inp = _first_int(raw.get("prompt_tokens"), raw.get("input_tokens"))
        out = _first_int(raw.get("completion_tokens"), raw.get("output_tokens"))
        tot = _non_neg_int(raw.get("total_tokens"))
        if inp is not None:
            result["input_tokens"] = inp
        if out is not None:
            result["output_tokens"] = out
        if tot is not None:
            result["total_tokens"] = tot
        elif inp is not None and out is not None:
            result["total_tokens"] = inp + out
        p_det, i_det = raw.get("prompt_tokens_details"), raw.get("input_tokens_details")
        cached = _first_int(
            p_det.get("cached_tokens") if isinstance(p_det, Mapping) else None,
            i_det.get("cached_tokens") if isinstance(i_det, Mapping) else None,
            raw.get("prompt_cache_hit_tokens"),
            raw.get("cache_read_input_tokens"),
        )
        if cached is not None:
            result["input_tokens_details"] = {"cached_tokens": cached}
        c_det, o_det = raw.get("completion_tokens_details"), raw.get("output_tokens_details")
        reasoning_tok = _first_int(
            c_det.get("reasoning_tokens") if isinstance(c_det, Mapping) else None,
            o_det.get("reasoning_tokens") if isinstance(o_det, Mapping) else None,
            raw.get("reasoning_tokens"),
        )
    if reasoning_tok is not None:
        result["output_tokens_details"] = {"reasoning_tokens": reasoning_tok}
    if isinstance(ttft_ms, (int, float)) and not isinstance(ttft_ms, bool) and ttft_ms >= 0:
        result["ttft_ms"] = round(ttft_ms)
    return result or None


def _allows_null(schema: object) -> bool:
    if not isinstance(schema, Mapping):
        return False
    typ = schema.get("type")
    if typ == "null" or (isinstance(typ, list) and "null" in typ):
        return True
    enum = schema.get("enum")
    if isinstance(enum, list) and None in enum:
        return True
    for branch_key in ("anyOf", "oneOf"):
        branches = schema.get(branch_key)
        if isinstance(branches, list) and any(_allows_null(b) for b in branches):
            return True
    return False


def _is_empty_or_nullish(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip().lower() in ("", "null"))


def _dedup_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, val in pairs:
        if key in out and _is_empty_or_nullish(val) and not _is_empty_or_nullish(out[key]):
            continue
        out[key] = val
    return out


def _normalize_tool_arguments(name: str, raw_args: object, tool_schemas: Mapping[str, Mapping[str, object]]) -> str:
    """Repair Morph DeepSeek V4.1 tool-call JSON quirks (duplicate keys, literal string 'null' on nullable fields)."""
    if isinstance(raw_args, Mapping):
        parsed: object = dict(raw_args)
    elif isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args, object_pairs_hook=_dedup_object_pairs)
        except ValueError:
            return raw_args
    else:
        return json.dumps(raw_args or {}, ensure_ascii=False)
    if not isinstance(parsed, dict):
        return raw_args if isinstance(raw_args, str) else json.dumps(parsed, ensure_ascii=False)

    schema = tool_schemas.get(name)
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    if isinstance(props, Mapping):
        for key, val in list(parsed.items()):
            prop = props.get(key)
            if isinstance(val, str) and val.strip().lower() == "null" and _allows_null(prop):
                parsed[key] = None
    if name == "command_run":
        argv = parsed.get("argv")
        cmd = parsed.get("command")
        if isinstance(argv, list) and argv and isinstance(cmd, str) and cmd.strip().lower() in ("", "null"):
            parsed["command"] = None
        elif isinstance(cmd, str) and cmd.strip() and cmd.strip().lower() != "null" and (
            argv == [] or (isinstance(argv, str) and argv.strip().lower() in ("", "null"))
        ):
            parsed["argv"] = None
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _extract_step_output(
    result: Mapping[str, object],
    *,
    step: Mapping[str, object],
    body: Mapping[str, object],
    role: shoal.StepRole,
    key: str,
    default_turn_id: str,
    on_event=None,
) -> tuple[str, list[dict[str, object]], list[shoal.FunctionCall], int, float | None, str | None]:
    choices = result.get("choices")
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
    msg = first.get("message") if isinstance(first, Mapping) else {}
    if not isinstance(msg, Mapping):
        msg = {}
    finish_reason = result.get("_finish_reason")
    if not isinstance(finish_reason, str) and isinstance(first, Mapping):
        fr = first.get("finish_reason")
        finish_reason = fr if isinstance(fr, str) else None

    text = msg.get("content") if isinstance(msg.get("content"), str) else ""
    turn_id = str(result.get("id") or default_turn_id)
    messages: list[dict[str, object]] = []
    if text:
        item_id = f"{turn_id}:msg:0"
        if on_event is not None and not result.get("_streamed_text"):
            on_event({"type": "response.output_text.delta", "item_id": item_id, "content_index": 0, "delta": text})
        messages.append({"item": item_id, "content_index": 0, "text": text})

    raw_reasoning_chars = result.get("_reasoning_chars")
    reasoning_chars = (
        raw_reasoning_chars
        if type(raw_reasoning_chars) is int and raw_reasoning_chars >= 0
        else len(_reasoning_text(msg))
    )
    raw_ttft = result.get("_ttft_ms")
    ttft_ms = float(raw_ttft) if isinstance(raw_ttft, (int, float)) and not isinstance(raw_ttft, bool) else None

    calls: list[shoal.FunctionCall] = []
    if shoal.offers_tools(role, step) and isinstance(msg.get("tool_calls"), list):
        tool_schemas: dict[str, Mapping[str, object]] = {}
        raw_tools = body.get("tools")
        if isinstance(raw_tools, list):
            for entry in raw_tools:
                fn_spec = entry.get("function") if isinstance(entry, Mapping) else None
                if (
                    isinstance(fn_spec, Mapping)
                    and isinstance(fn_spec.get("name"), str)
                    and isinstance(fn_spec.get("parameters"), Mapping)
                ):
                    tool_schemas[fn_spec["name"]] = fn_spec["parameters"]
        for idx, tc in enumerate(msg["tool_calls"]):
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                continue
            call_id = str(tc.get("id") or f"call_{key[:8]}_{idx}")
            args_str = _normalize_tool_arguments(name, fn.get("arguments"), tool_schemas)
            calls.append(shoal.FunctionCall(item=f"{turn_id}:fc:{idx}", call_id=call_id, name=name, arguments=args_str))
    return turn_id, messages, calls, reasoning_chars, ttft_ms, finish_reason


def _execute_chat_step_with_recovery(
    *,
    provider_id: str,
    step: Mapping[str, object],
    body: dict[str, object],
    auth: MorphAuth,
    allowed_efforts: tuple[str, ...],
    opener=None,
    on_event=None,
    fixture: bool = False,
    sleep=_default_sleep,
) -> dict[str, object]:
    budgets = AdapterBudgets.resolve(step)
    role = shoal.StepRole(step["role"])
    key = shoal.step_idempotency_key(step["identity"], step["step"])
    prefix = "reflection" if provider_id.startswith("reflection") else "morph"
    default_turn_id = f"{prefix}_{key[:16]}"
    current_body = dict(body)
    max_empty_retries = 0 if fixture else 2

    last_reasoning_chars = 0
    last_finish_reason: str | None = None
    for empty_attempt in range(max_empty_retries + 1):
        result = dev_wire.observe(
            _post_chat,
            key,
            current_body,
            auth=auth,
            opener=opener,
            budgets=budgets,
            on_event=on_event,
            default_turn_id=default_turn_id,
            idempotency_key=key,
            sleep=sleep,
        )
        turn_id, messages, calls, reasoning_chars, ttft_ms, finish_reason = _extract_step_output(
            result,
            step=step,
            body=current_body,
            role=role,
            key=key,
            default_turn_id=default_turn_id,
            on_event=on_event,
        )
        last_reasoning_chars = reasoning_chars
        last_finish_reason = finish_reason
        if messages or calls or shoal.empty_output_allowed(step):
            return {
                "provider": provider_id,
                "organization": None,
                "request_idempotency_key": key,
                "shoal_receipt_id": None,
                "accounting": {
                    "usage_record": {"status": "unreported", "reason": "not_reported_by_shoal"},
                    "funding_source": {"status": "reported", "value": "byok"},
                },
                "pricing": None,
                "model": str(current_body["model"]),
                "checkpoint": None,
                "turn": turn_id,
                "step": step["step"],
                "messages": messages,
                "function_calls": calls,
                "usage": _normalize_usage(result.get("usage"), reasoning_chars=reasoning_chars, ttft_ms=ttft_ms),
                "fixture": fixture,
                "history_verified": False,
            }
        if empty_attempt >= max_empty_retries:
            break
        # Recover automatically from reasoning-budget exhaustion or transient empty completion.
        next_body = dict(current_body)
        if reasoning_chars > 0 or finish_reason == "length":
            prior_msgs = list(current_body.get("messages") or ())
            if not prior_msgs or prior_msgs[-1].get("content") != _EMPTY_REASONING_NUDGE:
                prior_msgs.append({"role": "user", "content": _EMPTY_REASONING_NUDGE})
            next_body["messages"] = prior_msgs
            cur_eff = current_body.get("reasoning_effort")
            stepped = _EFFORT_STEP_DOWN.get(cur_eff) if isinstance(cur_eff, str) else None
            if stepped and stepped in allowed_efforts:
                next_body["reasoning_effort"] = stepped
        else:
            sleep(0.5 * (empty_attempt + 1))
        current_body = next_body

    detail = (
        f"response carried no text and no function call "
        f"(finish_reason={last_finish_reason or 'unknown'}, reasoning_chars={last_reasoning_chars})"
    )
    raise shoal.StepInvalid(shoal.StepInvalidCode.EMPTY_STEP_OUTPUT, detail)


def request_step(
    step: Mapping[str, object],
    *,
    auth: MorphAuth,
    opener=None,
    on_event=None,
    fixture: bool = False,
    sleep=_default_sleep,
) -> dict[str, object]:
    """Execute one stateless v3 step against Morph's OpenAI-compatible Chat Completions API."""
    stream = (not fixture) and (step.get("stream") is not False)
    body = _chat_body(step, stream=stream)
    return _execute_chat_step_with_recovery(
        provider_id=PROVIDER_ID,
        step=step,
        body=body,
        auth=auth,
        allowed_efforts=EFFORTS,
        opener=opener,
        on_event=on_event,
        fixture=fixture,
        sleep=sleep,
    )


def infer_step(step: Mapping[str, object], *, on_event=None) -> dict[str, object]:
    """Resolve local Morph credentials and execute one stateless step."""
    from .provider_fault import Code, ProviderFault, exception_fault

    try:
        auth = read_auth()
    except shoal.ShoalError as err:
        fault = exception_fault(err)
        if fault.code is Code.SIGNED_OUT:
            raise ProviderFault(fault) from err
        raise
    return request_step(step, auth=auth, on_event=on_event)
