"""Shared offline, origin-allowlist, and host-path leak guards for Desktop Cloud bridges."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from .limits import LIMITS
from .notebook_path_scrub import machine_paths

__all__ = (
    "DEFAULT_CLOUD_ALLOWED_HOSTS",
    "INDEX_V2_AUDIENCE_MAP",
    "RESUMABLE_INVESTIGATION_STATUSES",
    "SWARMS_V2_AUDIENCE_MAP",
    "SWARMS_V2_STATUS_MAP",
    "VALID_INVESTIGATION_STATUSES",
    "contains_host_home_path",
    "is_env_offline",
    "map_index_audience_to_v2",
    "map_investigation_status_to_v2",
    "map_swarms_audience_to_v2",
    "validate_https_origin",
)

INDEX_V2_AUDIENCE_MAP: dict[str, str] = {
    "public": "public_reviewed",
    "private": "private_lab",
    "private_org": "customer_scoped",
    "public_reviewed": "public_reviewed",
    "private_lab": "private_lab",
    "customer_scoped": "customer_scoped",
    "internal_research": "internal_research",
}
SWARMS_V2_AUDIENCE_MAP: dict[str, str] = {
    "private": "private",
    "public": "public_reviewed",
    "public_reviewed": "public_reviewed",
    "internal": "internal",
}
VALID_INVESTIGATION_STATUSES: frozenset[str] = frozenset(
    {
        "draft",
        "preflight",
        "queued",
        "planning",
        "running",
        "paused",
        "completed",
        "failed",
        "cancelled",
    }
)
RESUMABLE_INVESTIGATION_STATUSES: frozenset[str] = frozenset(
    {"draft", "preflight", "queued", "planning", "running", "paused"}
)
SWARMS_V2_STATUS_MAP: dict[str, str] = {
    "draft": "draft",
    "preflight": "preflight",
    "queued": "draft",
    "planning": "preflight",
    "running": "running",
    "paused": "paused",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}


def map_index_audience_to_v2(scope: str) -> str:
    """Map v1 or v2 notebook Index audience strings onto Core Index v2 ``AudienceClass``."""
    cleaned = str(scope or "").strip().lower()
    mapped = INDEX_V2_AUDIENCE_MAP.get(cleaned)
    if mapped is None:
        raise ValueError(f"unsupported Index audience scope: {scope!r}")
    return mapped


def map_swarms_audience_to_v2(audience: str) -> str:
    """Map notebook Swarms audience strings onto Wave 3 ``OutputAudience``."""
    cleaned = str(audience or "").strip().lower()
    mapped = SWARMS_V2_AUDIENCE_MAP.get(cleaned)
    if mapped is None:
        raise ValueError(f"unsupported Swarms output audience: {audience!r}")
    return mapped


def map_investigation_status_to_v2(status: str) -> str:
    """Map legacy or Wave 3 investigation statuses onto Core ``InvestigationStatus``."""
    cleaned = str(status or "").strip().lower()
    mapped = SWARMS_V2_STATUS_MAP.get(cleaned)
    if mapped is None:
        raise ValueError(f"unsupported investigation status: {status!r}")
    return mapped

DEFAULT_CLOUD_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "api.usesynth.ai",
        "usesynth.ai",
        "www.usesynth.ai",
    }
)

_OFFLINE_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_MAX_ORIGIN_CHARS = LIMITS.notebook_bridge_security_max_origin_chars
_HOST_PATH_RE = re.compile(
    r"(?i)(?:/(?:users|home|volumes|private/var|var/folders)/|file:///)"
)


def is_env_offline(env: Mapping[str, str] | None = None) -> bool:
    """Return True when ``SYNTH_CODE_OFFLINE`` explicitly enforces offline zero-egress mode."""
    source = os.environ if env is None else env
    return str(source.get("SYNTH_CODE_OFFLINE", "")).strip().lower() in _OFFLINE_TRUTHY


def contains_host_home_path(value: str, *, env: Mapping[str, str] | None = None) -> bool:
    """Case-insensitive detector for local workstation/home path prefixes."""
    if not value:
        return False
    if _HOST_PATH_RE.search(value) or any(machine_paths(value)):
        return True
    source = os.environ if env is None else env
    home = str(source.get("HOME", "")).strip()
    return len(home) >= 4 and home.casefold() in value.casefold()


def _is_non_public_ip(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_reserved
        or addr.is_multicast
    )


def validate_https_origin(
    endpoint_url: str | None,
    *,
    allowed_hosts: Iterable[str] | None = None,
) -> str:
    """Validate an explicit HTTPS origin against a strict host allowlist before attaching tokens."""
    if not isinstance(endpoint_url, str):
        raise TypeError("endpoint_url must be a non-empty https:// URL")
    if any(ch in endpoint_url for ch in ("\r", "\n", "\x00", "\t", " ", "\\")):
        raise ValueError("endpoint_url contains disallowed whitespace, backslash, or control bytes")
    cleaned = endpoint_url.strip().rstrip("/")
    if not cleaned or len(cleaned) > _MAX_ORIGIN_CHARS:
        raise ValueError("endpoint_url must be a non-empty https:// URL")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("endpoint_url must use https://")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("endpoint_url must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("endpoint_url must not carry query or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint_url contains invalid port") from exc
    host = (parsed.hostname or "").lower()
    if not host or host.endswith("."):
        raise ValueError("endpoint_url must include a valid hostname")

    explicit_hosts: frozenset[str] | None = None
    if allowed_hosts is not None:
        normalized: set[str] = set()
        for raw_host in allowed_hosts:
            item = str(raw_host).strip().lower()
            if not item or item == "*" or any(ch in item for ch in ("/", "@", " ", "\r", "\n", "\x00")):
                raise ValueError(f"invalid allowed_hosts entry: {raw_host!r}")
            normalized.add(item)
        if not normalized:
            raise ValueError("allowed_hosts must not be empty")
        explicit_hosts = frozenset(normalized)

    effective_allow = DEFAULT_CLOUD_ALLOWED_HOSTS if explicit_hosts is None else explicit_hosts
    if _is_non_public_ip(host) and (explicit_hosts is None or host not in explicit_hosts):
        raise ValueError(f"endpoint host {host!r} is a non-public IP address")
    if host not in effective_allow:
        raise ValueError(f"endpoint host {host!r} is not in allowed HTTPS origins")
    return cleaned
