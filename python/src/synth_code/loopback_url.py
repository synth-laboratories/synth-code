"""Whether an address is a model server on this Mac, and nothing else (moved out of the notebook for `/auto-approve`)."""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from enum import StrEnum
from typing import NoReturn

from .limits import LIMITS
from .outgoing import SECRETS_UNCHECKED

__all__ = ("LOOPBACK_HOSTS", "LocalRuntimeError", "LocalRuntimeErrorCode", "ValidatedLoopbackEndpoint", "refuse_non_loopback",
           "runs_at_ollama", "validate_loopback_url")

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_MAX_URL_CHARS = LIMITS.notebook_local_runtime_max_url_chars


class LocalRuntimeErrorCode(StrEnum):
    NON_LOOPBACK_REFUSED = "local_runtime_non_loopback_refused"
    INVALID_CONFIG = "local_runtime_invalid_config"
    UNAVAILABLE = "local_runtime_unavailable"
    TIMEOUT = "local_runtime_timeout"
    PROTOCOL_ERROR = "local_runtime_protocol_error"
    CANCELLED = "local_runtime_cancelled"
    LIMIT_EXCEEDED = "local_runtime_limit_exceeded"
    SECRETS_UNCHECKED = SECRETS_UNCHECKED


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


def refuse_non_loopback(detail: str) -> NoReturn:
    raise LocalRuntimeError(LocalRuntimeErrorCode.NON_LOOPBACK_REFUSED, detail)


def _extract_authority_host(netloc: str) -> str:
    if "@" in netloc:
        refuse_non_loopback("credentials in URL authority refused")
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            refuse_non_loopback("malformed IPv6 host refused")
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
        refuse_non_loopback("backslash authority escape in runtime URL refused")
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.username is not None or parsed.password is not None:
        refuse_non_loopback("credentials in runtime URL refused")
    if not parsed.netloc:
        refuse_non_loopback("missing host in runtime URL")
    authority_host = _extract_authority_host(parsed.netloc)
    parsed_host = (parsed.hostname or "").lower()
    if authority_host not in LOOPBACK_HOSTS or parsed_host not in LOOPBACK_HOSTS or authority_host != parsed_host:
        refuse_non_loopback(f"non-loopback host {authority_host or parsed_host!r} refused")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        refuse_non_loopback("external/TLS endpoints refused; only plaintext loopback http:// is allowed")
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


def runs_at_ollama(model: str) -> bool:
    """Whether this Ollama name is a model that the program on this Mac passes on to ollama.com."""
    _, _, tag = model.rpartition(":")
    return ":" in model and (tag == "cloud" or tag.endswith("-cloud"))
