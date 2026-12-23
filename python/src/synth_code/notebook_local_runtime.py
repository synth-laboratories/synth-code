"""Loopback-only OpenAI-compatible local model runtime adapter (v0.0.7.1 §13 P2).

Supports Ollama, MLX server, llama.cpp server, and custom loopback ports over
strictly local loopback sockets (127.0.0.1, ::1, localhost ONLY) with SSE token
streaming, mid-turn cancellation, and live steering. Never contacts non-loopback
hosts, never honors HTTP proxies, and never follows redirects outside loopback.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import queue
import socket
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import uuid4

from .limits import LIMITS
from .notebook_limited import cut_text

__all__ = (
    "DEFAULT_PROBE_TIMEOUT_SECONDS", "DEFAULT_STREAM_TIMEOUT_SECONDS", "LOOPBACK_HOSTS", "RUNTIME_PRESETS",
    "STEER_CHARS_MAX", "LocalRuntimeConfig", "LocalRuntimeError", "LocalRuntimeErrorCode", "LocalRuntimeKind",
    "LocalRuntimeProbe", "ValidatedLoopbackEndpoint", "config_from_env", "describe_runtime",
    "generate_chat_completion", "next_steer", "probe_local_runtime", "resolve_active_runtime",
    "runtime_identity", "stream_chat_completions", "validate_loopback_url", "validate_runtime_config",
)

DEFAULT_PROBE_TIMEOUT_SECONDS = LIMITS.notebook_local_runtime_default_probe_timeout_seconds
DEFAULT_STREAM_TIMEOUT_SECONDS = LIMITS.notebook_local_runtime_default_stream_timeout_seconds
_POLL_INTERVAL_SECONDS = LIMITS.notebook_local_runtime_poll_interval_seconds
_MAX_URL_CHARS = LIMITS.notebook_local_runtime_max_url_chars
_MAX_REQUEST_BYTES = LIMITS.notebook_local_runtime_max_request_bytes
OUTPUT_TOKENS_MAX = LIMITS.notebook_local_runtime_output_tokens_max
_MAX_OUTPUT_BYTES = LIMITS.notebook_local_runtime_max_output_bytes
_MAX_PROBE_BYTES = LIMITS.notebook_local_runtime_max_probe_bytes
_MAX_SSE_LINE_BYTES = LIMITS.notebook_local_runtime_max_sse_line_bytes
_MAX_STEERS, STEER_CHARS_MAX = LIMITS.notebook_local_runtime_max_steers, 8192

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class LocalRuntimeKind(StrEnum):
    BUNDLED = "bundled"
    OLLAMA = "ollama"
    MLX = "mlx"
    LLAMACPP = "llamacpp"
    LOOPBACK_CUSTOM = "loopback_custom"


RUNTIME_PRESETS: dict[str, str] = {
    LocalRuntimeKind.OLLAMA.value: "http://127.0.0.1:11434/v1",
    LocalRuntimeKind.MLX.value: "http://127.0.0.1:8080/v1",
    LocalRuntimeKind.LLAMACPP.value: "http://127.0.0.1:8080/v1",
}


class LocalRuntimeErrorCode(StrEnum):
    NON_LOOPBACK_REFUSED = "local_runtime_non_loopback_refused"
    INVALID_CONFIG = "local_runtime_invalid_config"
    UNAVAILABLE = "local_runtime_unavailable"
    TIMEOUT = "local_runtime_timeout"
    PROTOCOL_ERROR = "local_runtime_protocol_error"
    CANCELLED = "local_runtime_cancelled"
    LIMIT_EXCEEDED = "local_runtime_limit_exceeded"


class LocalRuntimeError(ValueError):
    """Typed fail-closed error for loopback-only local model runtimes."""

    def __init__(self, code: LocalRuntimeErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class ValidatedLoopbackEndpoint:
    """Normalized, strictly loopback-only HTTP endpoint."""

    host: str
    port: int
    base_path: str
    base_url: str


@dataclass(frozen=True, slots=True)
class LocalRuntimeConfig:
    """Owner-selected local inference runtime configuration."""

    kind: LocalRuntimeKind = LocalRuntimeKind.BUNDLED
    base_url: str | None = None
    model_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value, "base_url": self.base_url, "model_name": self.model_name,
            "loopback_only": True, "supports_streaming": True,
            "supports_live_steering": self.kind != LocalRuntimeKind.BUNDLED,
        }


@dataclass(frozen=True, slots=True)
class LocalRuntimeProbe:
    """Result of probing a validated loopback OpenAI-compatible server."""

    kind: LocalRuntimeKind
    base_url: str
    available: bool
    models: tuple[str, ...]
    selected_model: str | None
    supports_streaming: bool = True
    supports_live_steering: bool = True
    loopback_only: bool = True
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "runtime": self.kind.value, "base_url": self.base_url, "available": self.available,
            "models": list(self.models), "selected_model": self.selected_model,
            "supports_streaming": self.supports_streaming, "supports_live_steering": self.supports_live_steering,
            "loopback_only": self.loopback_only, "network": False, "error": self.error_code,
        }


def _refuse_non_loopback(detail: str) -> None:
    raise LocalRuntimeError(LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED, detail)


def _extract_authority_host(netloc: str) -> str:
    if "@" in netloc:
        _refuse_non_loopback("credentials in URL authority refused")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            _refuse_non_loopback("malformed IPv6 host refused")
        return netloc[1:end].lower()
    return netloc.partition(":")[0].lower()


def validate_loopback_url(raw_url: str) -> ValidatedLoopbackEndpoint:
    """Validate that ``raw_url`` targets ONLY a strict loopback HTTP endpoint.

    Refuses any non-loopback IP/hostname, credentials, backslash tricks, DNS aliases,
    encoded IPv4 representations, or non-loopback HTTPS hosts with
    ``local_runtime_non_loopback_refused``.
    """
    if (
        not isinstance(raw_url, str)
        or not raw_url
        or len(raw_url) > _MAX_URL_CHARS
        or any(ch in raw_url for ch in ("\x00", "\r", "\n", " ", "\t"))
    ):
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "malformed runtime URL")
    if "\\" in raw_url:
        _refuse_non_loopback("backslash authority escape in runtime URL refused")
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.username is not None or parsed.password is not None:
        _refuse_non_loopback("credentials in runtime URL refused")
    if not parsed.netloc:
        _refuse_non_loopback("missing host in runtime URL")
    authority_host = _extract_authority_host(parsed.netloc)
    parsed_host = (parsed.hostname or "").lower()
    if authority_host not in LOOPBACK_HOSTS or parsed_host not in LOOPBACK_HOSTS or authority_host != parsed_host:
        _refuse_non_loopback(f"non-loopback host {authority_host or parsed_host!r} refused")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        _refuse_non_loopback("external/TLS endpoints refused; only plaintext loopback http:// is allowed")
    if scheme != "http":
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, f"unsupported runtime URL scheme {scheme!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid port") from exc
    if port is None or not 1 <= port <= 65535:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "explicit port 1..65535 required")
    if parsed.query or parsed.fragment:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "runtime base URL must not carry query or fragment")
    raw_path = parsed.path or "/v1"
    lower_path = raw_path.lower()
    decoded_once = urllib.parse.unquote(raw_path)
    decoded_twice = urllib.parse.unquote(decoded_once)
    if any(tok in lower_path for tok in ("%2e", "%2f", "%5c", "%0d", "%0a", "%00")) or any(
        "//" in cand
        or "\\" in cand
        or ".." in cand.split("/")
        or any(ch in cand for ch in ("\x00", "\r", "\n"))
        for cand in (raw_path, decoded_once, decoded_twice)
    ):
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid runtime URL path")
    base_path = raw_path.rstrip("/") or "/v1"
    if not base_path.startswith("/"):
        base_path = "/" + base_path
    host_display = f"[{parsed_host}]" if ":" in parsed_host else parsed_host
    return ValidatedLoopbackEndpoint(
        host=parsed_host, port=port, base_path=base_path, base_url=f"http://{host_display}:{port}{base_path}"
    )


def validate_runtime_config(
    kind: str | LocalRuntimeKind,
    *,
    base_url: str | None = None,
    model_name: str | None = None,
) -> LocalRuntimeConfig:
    """Validate and normalize a local runtime selection without performing network I/O."""
    if isinstance(kind, LocalRuntimeKind):
        resolved_kind = kind
    elif isinstance(kind, str):
        try:
            resolved_kind = LocalRuntimeKind(kind.strip().lower())
        except ValueError as exc:
            raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, f"unknown local runtime {kind!r}") from exc
    else:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "runtime kind must be string")
    clean_model: str | None = None
    if model_name is not None and model_name != "":
        if not isinstance(model_name, str) or not model_name.strip() or len(model_name) > 256 or "\x00" in model_name:
            raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid model_name")
        clean_model = model_name.strip()
    if resolved_kind == LocalRuntimeKind.BUNDLED:
        if base_url is not None and base_url != "":
            raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "bundled runtime does not accept base_url")
        return LocalRuntimeConfig(LocalRuntimeKind.BUNDLED, None, clean_model)
    effective_url = base_url if (base_url is not None and base_url != "") else RUNTIME_PRESETS.get(resolved_kind.value)
    if not effective_url:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, f"runtime {resolved_kind.value!r} requires base_url")
    return LocalRuntimeConfig(resolved_kind, validate_loopback_url(effective_url).base_url, clean_model)


def config_from_env(env: Mapping[str, str] | None = None) -> LocalRuntimeConfig:
    """Parse ``SYNTH_NOTEBOOK_MODEL_RUNTIME`` / ``_URL`` / ``_NAME`` passively (zero I/O)."""
    active = os.environ if env is None else env
    raw_kind = active.get("SYNTH_NOTEBOOK_MODEL_RUNTIME", "").strip()
    raw_url = active.get("SYNTH_NOTEBOOK_MODEL_URL", "").strip() or None
    raw_name = active.get("SYNTH_NOTEBOOK_MODEL_NAME", "").strip() or None
    if not raw_kind:
        if raw_url is not None:
            return validate_runtime_config(
                LocalRuntimeKind.LOOPBACK_CUSTOM, base_url=raw_url, model_name=raw_name
            )
        return LocalRuntimeConfig(LocalRuntimeKind.BUNDLED, None, raw_name)
    return validate_runtime_config(raw_kind, base_url=raw_url, model_name=raw_name)


def validate_stored_fields(
    model_runtime: str | None, model_url: str | None, model_name: str | None
) -> tuple[str | None, str | None, str | None]:
    """Validate optional persisted runtime fields without performing network I/O."""
    if model_runtime is None and model_url is None and model_name is None:
        return None, None, None
    kind = model_runtime or (LocalRuntimeKind.LOOPBACK_CUSTOM.value if model_url else LocalRuntimeKind.BUNDLED.value)
    validated = validate_runtime_config(kind, base_url=model_url, model_name=model_name)
    return validated.kind.value, validated.base_url, validated.model_name


def resolve_stored_runtime(
    active_env: Mapping[str, str],
    stored: tuple[str | None, str | None, str | None] | None,
) -> LocalRuntimeConfig:
    """Resolve runtime passively: env vars -> owner toolchains.json -> bundled default."""
    if "SYNTH_NOTEBOOK_MODEL_RUNTIME" in active_env or "SYNTH_NOTEBOOK_MODEL_URL" in active_env:
        return config_from_env(active_env)
    if stored is not None and (stored[0] is not None or stored[1] is not None):
        return validate_runtime_config(stored[0] or LocalRuntimeKind.LOOPBACK_CUSTOM.value, base_url=stored[1], model_name=stored[2])
    return LocalRuntimeConfig(LocalRuntimeKind.BUNDLED)


def runtime_identity(config: LocalRuntimeConfig) -> str:
    """Deterministic identity digest pinned to runtime kind, loopback URL, and model name."""
    effective_name = config.model_name or config.kind.value
    canonical = json.dumps(
        {"kind": config.kind.value, "base_url": config.base_url, "model_name": effective_name},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _resolve_loopback_connect_addr(endpoint: ValidatedLoopbackEndpoint) -> tuple[int, str]:
    """Resolve and verify strictly loopback numeric connect address (defeats DNS rebinding)."""
    if endpoint.host == "127.0.0.1":
        return socket.AF_INET, "127.0.0.1"
    if endpoint.host == "::1":
        return socket.AF_INET6, "::1"
    try:
        infos = socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise LocalRuntimeError(LocalRuntimeErrorCode.UNAVAILABLE, "unable to resolve localhost loopback") from exc
    if not infos:
        _refuse_non_loopback("localhost resolved to no addresses")
    verified: list[tuple[int, str]] = []
    for family, _st, _pr, _cn, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            parsed_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise LocalRuntimeError(LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED, "localhost invalid IP") from exc
        if not parsed_ip.is_loopback:
            _refuse_non_loopback(f"localhost resolved to non-loopback IP {raw_ip!r}")
        verified.append((family, raw_ip))
    for fam, ip_str in verified:
        if fam == socket.AF_INET and ip_str == "127.0.0.1":
            return fam, ip_str
    return verified[0]


class _LoopbackHTTPConnection(http.client.HTTPConnection):
    """Direct loopback TCP HTTP client: zero proxy usage, peer-IP verified after connect."""

    def __init__(self, endpoint: ValidatedLoopbackEndpoint, *, timeout: float) -> None:
        self._endpoint = endpoint
        super().__init__(endpoint.host, endpoint.port, timeout=timeout)

    def connect(self) -> None:
        family, connect_ip = _resolve_loopback_connect_addr(self._endpoint)
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect((connect_ip, self._endpoint.port))
            peer_ip = str(sock.getpeername()[0]).split("%", 1)[0]
            if not ipaddress.ip_address(peer_ip).is_loopback:
                _refuse_non_loopback(f"connected socket peer {peer_ip!r} is not loopback")
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _close_connection_now(conn: http.client.HTTPConnection) -> None:
    if (sock := conn.sock) is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        conn.close()
    except OSError:
        pass


def _refuse_redirect(endpoint: ValidatedLoopbackEndpoint, response: http.client.HTTPResponse) -> None:
    location = (response.getheader("Location") or "").strip()
    if not location:
        _refuse_non_loopback(f"HTTP {response.status} redirect without Location refused")
    validate_loopback_url(urllib.parse.urljoin(endpoint.base_url + "/", location))
    raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, f"unexpected HTTP {response.status} redirect")


def _validate_timeout(value: float, *, minimum: float = 0.1, maximum: float = 600.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid timeout")
    val = float(value)
    if not minimum <= val <= maximum:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "timeout out of bounds")
    return val


def probe_local_runtime(
    config: LocalRuntimeConfig, *, timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS
) -> LocalRuntimeProbe:
    """Actively probe ``GET <base_url>/models`` on a validated loopback server."""
    if config.kind == LocalRuntimeKind.BUNDLED or config.base_url is None:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "loopback runtime required")
    timeout = _validate_timeout(timeout_seconds, minimum=0.05, maximum=10.0)
    endpoint = validate_loopback_url(config.base_url)
    from . import notebook_transport as transport

    if transport.is_offline_process():
        from . import notebook_provider_worker as provider_worker

        return provider_worker.probe_loopback_subprocess(config, timeout_seconds=timeout)
    conn = _LoopbackHTTPConnection(endpoint, timeout=timeout)
    try:
        conn.request("GET", f"{endpoint.base_path}/models", headers={"Accept": "application/json", "Connection": "close"})
        resp = conn.getresponse()
        if resp.status in (301, 302, 303, 307, 308):
            _refuse_redirect(endpoint, resp)
        raw = resp.read(_MAX_PROBE_BYTES + 1)
        if len(raw) > _MAX_PROBE_BYTES:
            raise LocalRuntimeError(LocalRuntimeErrorCode.LIMIT_EXCEEDED, "/models response too large")
        if resp.status != 200:
            raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, f"/models HTTP {resp.status}")
    except LocalRuntimeError:
        raise
    except TimeoutError:
        return LocalRuntimeProbe(config.kind, endpoint.base_url, False, (), config.model_name, error_code=LocalRuntimeErrorCode.TIMEOUT.value)
    except (OSError, http.client.HTTPException):
        return LocalRuntimeProbe(config.kind, endpoint.base_url, False, (), config.model_name, error_code=LocalRuntimeErrorCode.UNAVAILABLE.value)
    finally:
        _close_connection_now(conn)

    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "invalid JSON from /models") from exc
    if not isinstance(body, dict) or not isinstance(body.get("data"), list):
        raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "expected OpenAI-compatible /models list")
    models = tuple(
        entry["id"].strip() for entry in body["data"]
        if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].strip()
    )
    selected = config.model_name or (models[0] if models else None)
    return LocalRuntimeProbe(config.kind, endpoint.base_url, True, models, selected)


def describe_runtime(config: LocalRuntimeConfig) -> dict[str, Any]:
    """Passive capability description for a loopback runtime (ZERO socket I/O)."""
    if config.kind == LocalRuntimeKind.BUNDLED or config.base_url is None:
        return {
            "runtime": LocalRuntimeKind.BUNDLED.value, "available": False, "network": False,
            "loopback_only": True, "streaming": True, "supports_streaming": True, "supports_live_steering": False,
        }
    endpoint = validate_loopback_url(config.base_url)
    return {
        "runtime": config.kind.value, "available": True, "base_url": endpoint.base_url,
        "name": config.model_name or config.kind.value, "identity": runtime_identity(config),
        "device": config.kind.value.upper(), "network": False, "loopback_only": True,
        "streaming": True, "supports_streaming": True, "supports_live_steering": True,
    }


def resolve_active_runtime(
    config: LocalRuntimeConfig,
    *,
    bundled_describe: Callable[[], dict[str, Any]],
    probe: bool = False,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    fallback_to_bundled: bool = True,
) -> dict[str, Any]:
    """Resolve active runtime capabilities with explicit fallback to bundled model when closed.

    When ``config.kind == BUNDLED`` or ``probe=False``, performs zero socket calls.
    Non-loopback URLs ALWAYS raise ``local_runtime_non_loopback_refused`` (never fall back).
    """
    if config.kind == LocalRuntimeKind.BUNDLED:
        bundled = dict(bundled_describe())
        return {
            **bundled, "requested_runtime": "bundled", "active_runtime": "bundled", "runtime": "bundled",
            "fallback_used": False, "fallback_reason": None, "loopback_only": True,
            "supports_streaming": bool(bundled.get("streaming", True)), "supports_live_steering": False,
        }
    assert config.base_url is not None
    validate_loopback_url(config.base_url)
    if not probe:
        return {
            **describe_runtime(config), "requested_runtime": config.kind.value,
            "active_runtime": config.kind.value, "fallback_used": False, "fallback_reason": None, "probed": False,
        }
    result = probe_local_runtime(config, timeout_seconds=probe_timeout)
    if result.available:
        effective = LocalRuntimeConfig(config.kind, result.base_url, result.selected_model)
        return {
            **result.to_dict(), "name": result.selected_model or config.kind.value,
            "identity": runtime_identity(effective), "device": config.kind.value.upper(), "streaming": True,
            "requested_runtime": config.kind.value, "active_runtime": config.kind.value,
            "fallback_used": False, "fallback_reason": None, "probed": True,
        }
    if not fallback_to_bundled:
        code = LocalRuntimeErrorCode.TIMEOUT if result.error_code == LocalRuntimeErrorCode.TIMEOUT.value else LocalRuntimeErrorCode.UNAVAILABLE
        raise LocalRuntimeError(code, f"loopback runtime {config.base_url} unavailable")
    bundled = dict(bundled_describe())
    return {
        **bundled, "requested_runtime": config.kind.value, "active_runtime": "bundled", "runtime": "bundled",
        "fallback_used": True, "fallback_reason": result.error_code or LocalRuntimeErrorCode.UNAVAILABLE.value,
        "probed": True, "loopback_only": True, "supports_streaming": bool(bundled.get("streaming", True)),
        "supports_live_steering": False, "unavailable_endpoint": result.base_url,
    }


def _extract_steer(item: Any) -> str:
    if isinstance(item, Mapping):
        text = item.get("instruction")
    else:
        text = item
    if not isinstance(text, str) or not text.strip() or len(text) > STEER_CHARS_MAX or "\x00" in text:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid steer instruction")
    return text.strip()


def next_steer(steer_queue: queue.Queue[Any] | None) -> str | None:
    if steer_queue is None:
        return None
    try:
        item = steer_queue.get_nowait()
    except queue.Empty:
        return None
    return _extract_steer(item)


def _start_sse_reader(
    response: http.client.HTTPResponse, stop_event: threading.Event
) -> tuple[queue.Queue[tuple[str, Any]], threading.Thread]:
    line_q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=256)

    def _enqueue(item: tuple[str, Any]) -> bool:
        while not stop_event.is_set():
            try:
                line_q.put(item, timeout=_POLL_INTERVAL_SECONDS)
                return True
            except queue.Full:
                continue
        return False

    def _reader() -> None:
        try:
            while not stop_event.is_set():
                line = response.readline(_MAX_SSE_LINE_BYTES + 1)
                if len(line) > _MAX_SSE_LINE_BYTES:
                    _enqueue(("err", LocalRuntimeError(LocalRuntimeErrorCode.LIMIT_EXCEEDED, "SSE line limit")))
                    return
                if not _enqueue(("line", line)) or not line:
                    return
        except BaseException as exc:  # noqa: BLE001 - forwarded faithfully to caller thread
            if not stop_event.is_set():
                _enqueue(("err", exc))

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    return line_q, thread


def _parse_sse_chunk(data_str: str) -> tuple[str, str | None, dict[str, Any] | None]:
    try:
        payload = json.loads(data_str)
    except ValueError as exc:
        raise LocalRuntimeError(
            LocalRuntimeErrorCode.PROTOCOL_ERROR, "invalid JSON in SSE data frame"
        ) from exc
    if not isinstance(payload, dict):
        raise LocalRuntimeError(
            LocalRuntimeErrorCode.PROTOCOL_ERROR, "expected JSON object in SSE data frame"
        )
    if "error" in payload and payload["error"] is not None:
        raise LocalRuntimeError(
            LocalRuntimeErrorCode.PROTOCOL_ERROR, f"runtime stream error: {payload['error']}"
        )
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return "", None, usage
    first = choices[0]
    if not isinstance(first, dict):
        raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "invalid SSE choice entry")
    delta = first.get("delta")
    content = ""
    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
        content = delta["content"]
    finish_reason = first.get("finish_reason")
    return content, (str(finish_reason) if finish_reason is not None else None), usage


def _terminal_receipt(
    *, event: str, request_id: str, answer: str, interrupted: bool, interrupt_reason: str | None,
    input_tokens: int | None, output_tokens: int, token_source: str, started: float,
    limit_reached: bool, model_name: str, config: LocalRuntimeConfig,
    endpoint: ValidatedLoopbackEndpoint, ident: str, steer_count: int, partial_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "event": event, "request_id": request_id, "answer": answer, "interrupted": interrupted,
        "input_tokens": input_tokens, "output_tokens": output_tokens, "token_count_source": token_source,
        "elapsed_seconds": round(time.monotonic() - started, 3), "limit_reached": limit_reached,
        "model": model_name, "runtime": config.kind.value, "base_url": endpoint.base_url,
        "identity": ident, "device": config.kind.value.upper(), "warm_hit": True,
        "steered": steer_count > 0, "steer_count": steer_count, "partial_segments": partial_segments,
        "supports_streaming": True, "supports_live_steering": True, "loopback_only": True,
    }
    if interrupted:
        receipt["partial_text"] = answer
        receipt["interrupt_reason"] = interrupt_reason
    return receipt


def stream_chat_completions(
    config: LocalRuntimeConfig,
    messages: Sequence[Mapping[str, Any]],
    *,
    limit: int = 256,
    check: Callable[[], None] | None = None,
    cancel_event: threading.Event | None = None,
    steer_queue: queue.Queue[Any] | None = None,
    timeout_seconds: float = DEFAULT_STREAM_TIMEOUT_SECONDS,
    max_steers: int = _MAX_STEERS,
) -> Iterator[dict[str, Any]]:
    """Stream OpenAI-compatible SSE completions over a strictly loopback socket.

    Supports immediate mid-turn cancellation (``cancel_event``) and live steering
    (``steer_queue``): aborts the in-flight stream cleanly, preserves partial tokens
    with explicit ``interrupted: True`` provenance, and starts steered continuation.
    """
    if config.kind == LocalRuntimeKind.BUNDLED or config.base_url is None:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "loopback config required")
    timeout = _validate_timeout(timeout_seconds, minimum=0.1, maximum=600.0)
    if isinstance(limit, bool) or type(limit) is not int or not 1 <= limit <= OUTPUT_TOKENS_MAX:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, f"limit must be 1..{OUTPUT_TOKENS_MAX}")
    if isinstance(max_steers, bool) or type(max_steers) is not int or not 0 <= max_steers <= 32:
        raise LocalRuntimeError(LocalRuntimeErrorCode.INVALID_CONFIG, "invalid max_steers")
    endpoint = validate_loopback_url(config.base_url)
    model_name = config.model_name or config.kind.value
    ident = runtime_identity(LocalRuntimeConfig(config.kind, endpoint.base_url, model_name))
    request_id = uuid4().hex
    started = time.monotonic()
    deadline = started + timeout

    active_messages = [dict(m) for m in messages]
    partial_segments: list[dict[str, Any]] = []
    turn_index = 0
    steer_count = 0

    while True:
        if check is not None:
            check()
        req_bytes = json.dumps(
            {"model": model_name, "messages": active_messages, "max_tokens": limit, "temperature": 0, "stream": True},
            ensure_ascii=False,
        ).encode("utf-8")
        if len(req_bytes) > _MAX_REQUEST_BYTES:
            raise LocalRuntimeError(LocalRuntimeErrorCode.LIMIT_EXCEEDED, "request exceeds byte limit")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LocalRuntimeError(LocalRuntimeErrorCode.TIMEOUT, "local runtime timeout")

        conn = _LoopbackHTTPConnection(endpoint, timeout=min(remaining, timeout))
        reader_thread: threading.Thread | None = None
        stop_reader = threading.Event()
        chunks: list[str] = []
        streamed_bytes = chunk_count = 0
        input_tokens = reported_out_tokens = None
        finish_reason = steered_instruction = None
        cancelled = False

        try:
            try:
                conn.request(
                    "POST",
                    f"{endpoint.base_path}/chat/completions",
                    body=req_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                        "Connection": "close",
                    },
                )
                resp = conn.getresponse()
            except LocalRuntimeError:
                raise
            except TimeoutError as exc:
                raise LocalRuntimeError(LocalRuntimeErrorCode.TIMEOUT, "runtime header timeout") from exc
            except (OSError, http.client.HTTPException) as exc:
                raise LocalRuntimeError(LocalRuntimeErrorCode.UNAVAILABLE, f"loopback server unavailable: {exc}") from exc

            if resp.status in (301, 302, 303, 307, 308):
                _refuse_redirect(endpoint, resp)
            if resp.status != 200:
                detail = resp.read(2048).decode("utf-8", errors="replace").strip()
                raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, f"HTTP {resp.status}: {cut_text(detail, LIMITS.notebook_local_error_chars)}")

            line_q, reader_thread = _start_sse_reader(resp, stop_reader)
            while True:
                if check is not None:
                    check()
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if (steer_text := next_steer(steer_queue)) is not None:
                    steered_instruction = steer_text
                    break
                if time.monotonic() >= deadline:
                    raise LocalRuntimeError(LocalRuntimeErrorCode.TIMEOUT, "local runtime timeout")
                try:
                    tag, payload = line_q.get(
                        timeout=min(_POLL_INTERVAL_SECONDS, max(0.01, deadline - time.monotonic()))
                    )
                except queue.Empty:
                    continue
                if tag == "err":
                    if isinstance(payload, LocalRuntimeError):
                        raise payload
                    if isinstance(payload, TimeoutError):
                        raise LocalRuntimeError(LocalRuntimeErrorCode.TIMEOUT, "stream timeout") from payload
                    raise LocalRuntimeError(LocalRuntimeErrorCode.UNAVAILABLE, f"stream read failed: {payload}") from payload
                raw_line: bytes = payload
                if not raw_line:
                    break
                try:
                    line = raw_line.decode("utf-8", errors="strict").rstrip("\r\n")
                except UnicodeDecodeError as exc:
                    raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "invalid UTF-8 in SSE") from exc
                if not line or line.startswith(":") or not line.startswith("data:"):
                    continue
                data_str = line[5:].lstrip(" ")
                if data_str == "[DONE]":
                    break
                delta_text, frame_finish, usage = _parse_sse_chunk(data_str)
                if usage is not None:
                    if type(usage.get("prompt_tokens")) is int and usage["prompt_tokens"] >= 0:
                        input_tokens = usage["prompt_tokens"]
                    if type(usage.get("completion_tokens")) is int and usage["completion_tokens"] >= 0:
                        reported_out_tokens = usage["completion_tokens"]
                if frame_finish is not None:
                    finish_reason = frame_finish
                if delta_text:
                    streamed_bytes += len(delta_text.encode("utf-8"))
                    if streamed_bytes > _MAX_OUTPUT_BYTES:
                        raise LocalRuntimeError(LocalRuntimeErrorCode.LIMIT_EXCEEDED, "stream output limit")
                    chunks.append(delta_text)
                    chunk_count += 1
                    yield {
                        "event": "delta",
                        "request_id": request_id,
                        "turn_index": turn_index,
                        "delta": delta_text,
                        "output_tokens": reported_out_tokens if reported_out_tokens is not None else chunk_count,
                        "runtime": config.kind.value,
                        "model": model_name,
                    }
        finally:
            stop_reader.set()
            _close_connection_now(conn)
            if reader_thread is not None:
                reader_thread.join(timeout=LIMITS.notebook_local_reader_stop_seconds)

        partial_text = "".join(chunks)
        out_tokens = reported_out_tokens if reported_out_tokens is not None else chunk_count
        token_source = "usage" if reported_out_tokens is not None else "stream_chunks"

        if cancelled:
            yield _terminal_receipt(
                event="cancelled", request_id=request_id, answer=partial_text, interrupted=True,
                interrupt_reason="cancelled", input_tokens=input_tokens, output_tokens=out_tokens,
                token_source=token_source, started=started, limit_reached=False,
                model_name=model_name, config=config, endpoint=endpoint, ident=ident,
                steer_count=steer_count, partial_segments=partial_segments,
            )
            return

        if steered_instruction is not None:
            if steer_count >= max_steers:
                raise LocalRuntimeError(LocalRuntimeErrorCode.LIMIT_EXCEEDED, "maximum live steers exceeded")
            segment = {
                "turn_index": turn_index, "partial_text": partial_text, "output_tokens": out_tokens,
                "interrupted": True, "interrupt_reason": "steered", "steer_instruction": steered_instruction,
            }
            partial_segments.append(segment)
            yield {"event": "steered", "request_id": request_id, **segment}
            if partial_text:
                active_messages.append({"role": "assistant", "content": partial_text})
            active_messages.append({"role": "user", "content": steered_instruction})
            turn_index += 1
            steer_count += 1
            continue

        if check is not None:
            check()
        if not partial_text.strip():
            raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "empty completion from local runtime")
        yield _terminal_receipt(
            event="done", request_id=request_id, answer=partial_text, interrupted=False,
            interrupt_reason=None, input_tokens=input_tokens, output_tokens=out_tokens,
            token_source=token_source, started=started,
            limit_reached=finish_reason == "length" or out_tokens >= limit,
            model_name=model_name, config=config, endpoint=endpoint, ident=ident,
            steer_count=steer_count, partial_segments=partial_segments,
        )
        return


def generate_chat_completion(
    config: LocalRuntimeConfig, messages: Sequence[Mapping[str, Any]], *, limit: int = 256,
    check: Callable[[], None] | None = None, on_delta: Callable[[dict[str, Any]], None] | None = None,
    on_steered: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None, steer_queue: queue.Queue[Any] | None = None,
    timeout_seconds: float = DEFAULT_STREAM_TIMEOUT_SECONDS, max_steers: int = _MAX_STEERS,
) -> dict[str, Any]:
    """Run streaming loopback completion and return the terminal done/cancelled receipt."""
    terminal: dict[str, Any] | None = None
    for event in stream_chat_completions(
        config, messages, limit=limit, check=check, cancel_event=cancel_event,
        steer_queue=steer_queue, timeout_seconds=timeout_seconds, max_steers=max_steers,
    ):
        kind = event["event"]
        if kind == "delta" and on_delta is not None:
            on_delta(event)
        elif kind == "steered" and on_steered is not None:
            on_steered(event)
        elif kind in ("done", "cancelled"):
            terminal = {k: v for k, v in event.items() if k != "event"}
    if terminal is None:
        raise LocalRuntimeError(LocalRuntimeErrorCode.PROTOCOL_ERROR, "stream ended without terminal event")
    return terminal
