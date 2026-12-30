"""General-purpose declarative provider, API-key, and subscription registry for Synth Code.

Supports shared wire patterns (OpenAI Chat Completions, OpenAI Responses, Anthropic Messages) and shared auth/credential patterns (Bearer API key, header API key, OAuth
token JSON file, loopback none) stored privately in the owner `0700` directory.

Passive probes perform zero network calls and never expose or echo secret values.
"""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import notebook_key_folders as key_folders
from .edition import provider_environment
from .notebook_local_runtime import LocalRuntimeKind
from .notebook_lock import let_go
from .notebook_project import ProjectError, ProjectErrorCode, _read, _write
from .notebook_provider_presets import PROVIDER_PRESETS, AuthPattern, WirePattern

__all__ = (
    "PROVIDER_PRESETS", "REGISTRY_FILE", "REGISTRY_SCHEMA", "AuthPattern", "CredentialSource",
    "ProviderProfile", "ProviderRegistryError", "SecretSourceKind", "WirePattern",
    "configure_provider", "confirm_key_place", "delete_provider_secret", "get_provider",
    "has_stored_key", "is_configured", "is_loopback_url", "list_presets", "list_providers", "private_owner",
    "probe_provider_passive", "provider_rows", "remove_provider", "resolve_provider_secret",
    "set_provider_secret",
)

REGISTRY_FILE, REGISTRY_SCHEMA = "providers.json", "synth.notebook-providers.v1"
SECRETS_DIR = "provider-secrets"
UNREADABLE_RECORD, KEY_NOT_CONFIRMED = "provider_record_unreadable", "provider_key_not_confirmed"
KEY_ELSEWHERE, KEY_ADDRESS_UNKNOWN = "provider_key_for_another_address", "provider_key_address_unknown"
_KEY_FOR_OTHER = {KEY_ELSEWHERE: "Key for another address", KEY_ADDRESS_UNKNOWN: "Key for an unknown address"}
_MAX_REGISTRY_BYTES, _MAX_SECRET_BYTES, _MAX_PROVIDERS = 512 * 1024, 16 * 1024, 64
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}\Z")
_HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}\Z")
_RESERVED_IDS = frozenset({"codex", "inkling", "local_loopback", *LocalRuntimeKind})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_OFFLINE_TRUTHY = frozenset({"1", "true", "yes", "on"})


class SecretSourceKind(StrEnum):
    ENV = "env"
    DOTENV_FILE = "dotenv_file"
    JSON_FILE = "json_file"
    OWNER_SECRET = "owner_secret"


_DEFAULT_PATHS: dict[WirePattern, tuple[str, str]] = {
    WirePattern.OPENAI_CHAT: ("/chat/completions", "/models"),
    WirePattern.OPENAI_RESPONSES: ("/responses", "/models"),
    WirePattern.ANTHROPIC_MESSAGES: ("/v1/messages", "/v1/models"),
}


class ProviderRegistryError(ValueError):
    """Fail-closed typed error for provider configuration and secret loading."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True, slots=True)
class CredentialSource:
    kind: SecretSourceKind
    env_var: str | None = None
    path: str | None = None
    json_path: str | None = None
    expires_json_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "env_var": self.env_var,
            "path": self.path,
            "json_path": self.json_path,
            "expires_json_path": self.expires_json_path,
        }


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    id: str
    label: str
    wire_pattern: WirePattern
    auth_pattern: AuthPattern
    base_url: str
    chat_path: str
    models_path: str
    auth_header: str
    extra_headers: Mapping[str, str]
    models: tuple[str, ...]
    default_model: str | None
    effort_levels: tuple[str, ...]
    credential_sources: tuple[CredentialSource, ...]
    enabled: bool = True
    preset: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "wire_pattern": self.wire_pattern.value,
            "auth_pattern": self.auth_pattern.value,
            "base_url": self.base_url,
            "chat_path": self.chat_path,
            "models_path": self.models_path,
            "auth_header": self.auth_header,
            "extra_headers": dict(self.extra_headers),
            "models": list(self.models),
            "default_model": self.default_model,
            "effort_levels": list(self.effort_levels),
            "credential_sources": [src.to_dict() for src in self.credential_sources],
            "enabled": self.enabled,
            "preset": self.preset,
        }


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def private_owner(owner: Path) -> Path:
    if not owner.is_absolute() or owner.resolve() != owner:
        raise ProviderRegistryError("unsafe_owner", "canonical absolute owner path required")
    try:
        info = owner.lstat()
    except OSError as exc:
        raise ProviderRegistryError("unsafe_owner", "owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise ProviderRegistryError("unsafe_owner", "owner directory must be private 0700")
    return owner


@contextmanager
def _owner_lock(owner: Path, *, exclusive: bool) -> Iterator[int]:
    private_owner(owner)
    fd = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        let_go(fd)


_AZURE_WIRESERVER = ipaddress.IPv4Address("168.63.129.16")
_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_SIIT_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
_IPV6_UNSPECIFIED = ipaddress.IPv6Address("::")
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")


def _normalize_host(host: str) -> str:
    raw = host.strip().lower()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return raw.partition("%")[0].rstrip(".")


def _parse_ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = _normalize_host(host)
    if not cleaned:
        return None
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        try:
            # A resolver also takes 0xa9fea9fe, 2852039166, and shorthand forms for an IPv4 address.
            return ipaddress.ip_address(socket.inet_aton(cleaned))
        except OSError:
            return None


def _embedded_ipv4s(address: ipaddress.IPv6Address) -> tuple[ipaddress.IPv4Address, ...]:
    found: list[ipaddress.IPv4Address] = []
    if address.ipv4_mapped is not None:
        found.append(address.ipv4_mapped)
    if address.sixtofour is not None:
        found.append(address.sixtofour)
    if address.teredo is not None:
        found.extend(address.teredo)
    if address in _NAT64_WELL_KNOWN or address in _NAT64_LOCAL or address in _SIIT_TRANSLATED:
        found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    if address in _IPV4_COMPATIBLE and address not in (_IPV6_UNSPECIFIED, _IPV6_LOOPBACK):
        found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return tuple(found)


def _is_blocked_metadata_ipv4(address: ipaddress.IPv4Address) -> bool:
    return address.is_link_local or address == _AZURE_WIRESERVER


def _is_loopback_host(host: str) -> bool:
    cleaned = _normalize_host(host)
    if cleaned in _LOOPBACK_HOSTS:
        return True
    address = _parse_ip_address(cleaned)
    if address is None:
        return False
    if address.is_loopback:
        return True
    if isinstance(address, ipaddress.IPv6Address):
        return any(embedded.is_loopback for embedded in _embedded_ipv4s(address))
    return False


def is_loopback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return _is_loopback_host(parsed.hostname or "")


def is_link_local(host: str) -> bool:
    """Whether HOST is a link-local or cloud metadata address (including IPv6 transition forms)."""
    address = _parse_ip_address(host)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return _is_blocked_metadata_ipv4(address)
    if address.is_link_local:
        return True
    return any(_is_blocked_metadata_ipv4(embedded) for embedded in _embedded_ipv4s(address))


def _validate_base_url(raw: Any, *, auth: AuthPattern) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 512 or "\x00" in raw:
        raise ProviderRegistryError("invalid_base_url", "base_url must be a valid https or loopback URL")
    cleaned = raw.strip().rstrip("/")
    try:
        parsed = urlparse(cleaned)
        host, _port = _normalize_host(parsed.hostname or ""), parsed.port
        link_local = is_link_local(host)
    except ValueError as exc:  # half an IPv6 address, a port that is none, or text that no resolver takes
        raise ProviderRegistryError("invalid_base_url", "base_url is not an address") from exc
    if not host or parsed.username or parsed.password:
        raise ProviderRegistryError("invalid_base_url", "base_url must not contain credentials or empty host")
    if link_local:
        raise ProviderRegistryError("invalid_base_url", "link-local addresses are refused")
    is_loopback = _is_loopback_host(host)
    if parsed.scheme == "https":
        if auth is AuthPattern.NONE and not is_loopback:
            raise ProviderRegistryError("invalid_auth", "unauthenticated remote endpoints are refused")
        return cleaned
    if parsed.scheme == "http" and is_loopback:
        return cleaned
    raise ProviderRegistryError("invalid_base_url", "remote endpoints must use https (http allowed on loopback only)")


def _validate_path_suffix(raw: Any, default: str) -> str:
    if raw is None or raw == "":
        return default
    if not isinstance(raw, str) or not raw.startswith("/") or "\x00" in raw or ".." in raw or len(raw) > 256:
        raise ProviderRegistryError("invalid_path", f"invalid endpoint path {raw!r}")
    return raw.strip()


def _parse_credential_source(raw: Mapping[str, Any]) -> CredentialSource:
    if not isinstance(raw, Mapping):
        raise ProviderRegistryError("invalid_credential_source", "credential source must be a mapping")
    try:
        kind = SecretSourceKind(str(raw.get("kind", "")).strip().lower())
    except ValueError as exc:
        raise ProviderRegistryError("invalid_credential_source", f"unknown source kind {raw.get('kind')!r}") from exc
    env_var = raw.get("env_var")
    path = raw.get("path")
    json_path = raw.get("json_path")
    expires_json_path = raw.get("expires_json_path")
    if kind in (SecretSourceKind.ENV, SecretSourceKind.DOTENV_FILE):
        if not isinstance(env_var, str) or not _ENV_RE.fullmatch(env_var.strip()):
            raise ProviderRegistryError("invalid_credential_source", f"invalid env_var {env_var!r}")
        env_var = env_var.strip()
    if kind in (SecretSourceKind.DOTENV_FILE, SecretSourceKind.JSON_FILE):
        if not isinstance(path, str) or not path.strip() or "\x00" in path or len(path) > 512:
            raise ProviderRegistryError("invalid_credential_source", "file source requires path")
        path = path.strip()
    if kind is SecretSourceKind.JSON_FILE:
        if not isinstance(json_path, str) or not json_path.strip() or len(json_path) > 256:
            raise ProviderRegistryError("invalid_credential_source", "json_file source requires json_path")
        json_path = json_path.strip()
    if expires_json_path is not None:
        if not isinstance(expires_json_path, str) or not expires_json_path.strip() or len(expires_json_path) > 256:
            raise ProviderRegistryError("invalid_credential_source", "invalid expires_json_path")
        expires_json_path = expires_json_path.strip()
    return CredentialSource(kind=kind, env_var=env_var, path=path, json_path=json_path, expires_json_path=expires_json_path)


def _validate_profile(raw: object, *, preset_name: str | None = None) -> ProviderProfile:
    """The profile that RAW describes. RAW comes from a file too, so every wrong shape is a `ProviderRegistryError`."""
    if not isinstance(raw, Mapping):
        raise ProviderRegistryError("invalid_provider", "provider record must be a mapping")
    pid = str(raw.get("id", "")).strip().lower()
    if not _ID_RE.fullmatch(pid) or pid in _RESERVED_IDS:
        raise ProviderRegistryError("invalid_provider_id", f"invalid or reserved provider id {pid!r}")
    label = str(raw.get("label", "")).strip() or pid
    if len(label) > 120 or "\x00" in label:
        raise ProviderRegistryError("invalid_label", "provider label too long or invalid")
    try:
        wire = WirePattern(str(raw.get("wire_pattern", "")).strip().lower())
    except ValueError as exc:
        raise ProviderRegistryError("invalid_wire_pattern", f"unknown wire_pattern {raw.get('wire_pattern')!r}") from exc
    try:
        auth = AuthPattern(str(raw.get("auth_pattern", "")).strip().lower())
    except ValueError as exc:
        raise ProviderRegistryError("invalid_auth_pattern", f"unknown auth_pattern {raw.get('auth_pattern')!r}") from exc

    base_url = _validate_base_url(raw.get("base_url"), auth=auth)
    def_chat, def_models = _DEFAULT_PATHS[wire]
    chat_path = _validate_path_suffix(raw.get("chat_path"), def_chat)
    models_path = _validate_path_suffix(raw.get("models_path"), def_models)
    auth_header = str(raw.get("auth_header") or ("x-api-key" if auth is AuthPattern.HEADER_API_KEY else "Authorization")).strip()
    if auth is not AuthPattern.NONE and not _HEADER_RE.fullmatch(auth_header):
        raise ProviderRegistryError("invalid_auth_header", f"invalid auth_header {auth_header!r}")

    extra_raw = raw.get("extra_headers") or {}
    if not isinstance(extra_raw, Mapping):
        raise ProviderRegistryError("invalid_headers", "extra_headers must be a mapping")
    extra_headers: dict[str, str] = {}
    for hk, hv in extra_raw.items():
        if not isinstance(hk, str) or not _HEADER_RE.fullmatch(hk) or not isinstance(hv, str) or "\n" in hv or "\r" in hv:
            raise ProviderRegistryError("invalid_headers", f"invalid extra header {hk!r}")
        if hk.lower() in {"authorization", "x-api-key", "api-key", "cookie"}:
            raise ProviderRegistryError("invalid_headers", "secrets belong in credential_sources, not extra_headers")
        extra_headers[hk] = hv.strip()

    models_raw = raw.get("models") or ()
    if not isinstance(models_raw, (list, tuple)):
        raise ProviderRegistryError("invalid_models", "models must be a list")
    models = tuple(dict.fromkeys(m.strip() for m in models_raw if isinstance(m, str) and m.strip() and "\x00" not in m))
    default_model = raw.get("default_model")
    if default_model is not None:
        if not isinstance(default_model, str) or not default_model.strip() or "\x00" in default_model:
            raise ProviderRegistryError("invalid_models", "invalid default_model")
        default_model = default_model.strip()
        if default_model not in models:
            models = (default_model, *models)
    elif models:
        default_model = models[0]

    efforts_raw = raw.get("effort_levels") or ()
    if not isinstance(efforts_raw, (list, tuple)):
        raise ProviderRegistryError("invalid_effort_levels", "effort_levels must be a list")
    efforts = tuple(dict.fromkeys(e.strip().lower() for e in efforts_raw if isinstance(e, str) and e.strip()))
    sources_raw = raw.get("credential_sources") or ()
    if not isinstance(sources_raw, (list, tuple)):
        raise ProviderRegistryError("invalid_credential_source", "credential_sources must be a list")
    sources = tuple(_parse_credential_source(item) for item in sources_raw)
    if auth is not AuthPattern.NONE and not sources:
        sources = (CredentialSource(kind=SecretSourceKind.OWNER_SECRET),)

    return ProviderProfile(
        id=pid, label=label, wire_pattern=wire, auth_pattern=auth, base_url=base_url,
        chat_path=chat_path, models_path=models_path, auth_header=auth_header,
        extra_headers=extra_headers, models=models, default_model=default_model,
        effort_levels=efforts, credential_sources=sources,
        enabled=bool(raw.get("enabled", True)), preset=preset_name or (str(raw["preset"]) if raw.get("preset") else None),
    )


def _read_store(dir_fd: int) -> dict[str, Any]:
    try:
        raw = _read(dir_fd, REGISTRY_FILE)
    except ProjectError as exc:
        if exc.code == ProjectErrorCode.MISSING:
            return {"schema": REGISTRY_SCHEMA, "providers": {}, "updated_at": None}
        raise ProviderRegistryError("corrupt_registry", str(exc)) from exc
    if raw is None:
        return {"schema": REGISTRY_SCHEMA, "providers": {}, "updated_at": None}
    if len(raw) > _MAX_REGISTRY_BYTES:
        raise ProviderRegistryError("corrupt_registry", "providers.json exceeds size cap")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ProviderRegistryError("corrupt_registry", "providers.json is unreadable") from exc
    if not isinstance(doc, dict) or doc.get("schema") != REGISTRY_SCHEMA or not isinstance(doc.get("providers"), dict):
        raise ProviderRegistryError("corrupt_registry", "invalid providers.json schema")
    return doc


def _write_store_verified(dir_fd: int, store: dict[str, Any]) -> None:
    store["updated_at"] = _now_iso()
    encoded = json.dumps(store, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(encoded) > _MAX_REGISTRY_BYTES:
        raise ProviderRegistryError("registry_too_large", "providers.json exceeds size cap")
    _write(dir_fd, REGISTRY_FILE, encoded)
    if _read(dir_fd, REGISTRY_FILE) != encoded:
        raise ProviderRegistryError("write_verification_failed", "providers.json readback mismatch")


def _expand_user_path(raw: str, *, home: Path | None = None) -> Path:
    if raw.startswith("~/"):
        base = home if home is not None else Path.home()
        return (base / raw[2:]).expanduser()
    return Path(raw).expanduser()


def _read_private_file(path: Path, most: int = _MAX_SECRET_BYTES) -> tuple[str | None, str | None]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "invalid"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
            return None, "insecure_permissions"
        if info.st_size > most:
            return None, "invalid"
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(most + 1)
        if len(data) > most:
            return None, "invalid"
        return data.decode("utf-8"), None
    except (OSError, UnicodeDecodeError):
        return None, "invalid"
    finally:
        os.close(fd)


def _extract_dotenv_value(text: str, variable: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, sep, value = stripped.removeprefix("export ").partition("=")
        if sep and name.strip() == variable:
            cleaned = value.strip().strip("\"'")
            if cleaned:
                return cleaned
    return None


def _extract_json_value(doc: Mapping[str, Any], dotted_path: str) -> Any:
    current: Any = doc
    for segment in dotted_path.split("."):
        if not isinstance(current, Mapping):
            return None
        key = segment
        if key.startswith("{") and key.endswith("}"):
            ref_key = key[1:-1]
            resolved = doc.get(ref_key)
            if not isinstance(resolved, str) or not resolved:
                return None
            key = resolved
        current = current.get(key)
    return current


def _is_expired(value: Any, now: float) -> bool:
    if value is None:
        return False
    if isinstance(value, (int, float)):
        ts = float(value) / 1000.0 if float(value) > 1e12 else float(value)
        return ts <= now
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
            return dt.timestamp() <= now
        except ValueError:
            return True
    return True


def _secret_file_path(owner: Path, provider_id: str) -> Path:
    return owner / SECRETS_DIR / f"{provider_id}.key"


def has_stored_key(owner: Path, provider_id: str) -> bool:
    """Whether a key lies in the owner's folder. Reads nothing of it."""
    return os.path.lexists(_secret_file_path(owner, provider_id))


def _holds_key(owner: Path, provider_id: str) -> bool:
    """Whether a key may lie in OWNER. One that cannot be looked at counts."""
    try:
        return _secret_file_path(owner, provider_id).lstat().st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _effective_home(env: Mapping[str, str], home: Path | None) -> Path:
    if home is not None:
        return home
    host_home = (env.get("SYNTH_NOTEBOOK_HOST_HOME") or "").strip()
    if host_home.startswith("/") and "\x00" not in host_home and Path(host_home).is_dir():
        return Path(host_home)
    return Path.home()


def resolve_provider_secret(
    owner: Path,
    profile: ProviderProfile,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    now: float | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Return ``(secret_value, matched_source_label, error_code)`` without logging secrets."""
    if profile.auth_pattern is AuthPattern.NONE:
        return "", "none", None
    if not _key_confirmed(owner, profile):
        kept = tuple(source for source in profile.credential_sources if source.kind is SecretSourceKind.OWNER_SECRET)
        found = _find_secret(owner, kept, profile, env=env, home=home, now=now)
        return found if found[0] is not None or found[2] in _KEY_FOR_OTHER else (None, None, KEY_NOT_CONFIRMED)
    return _find_secret(owner, profile.credential_sources, profile, env=env, home=home, now=now)


def _find_secret(
    owner: Path, sources: tuple[CredentialSource, ...], profile: ProviderProfile, *,
    env: Mapping[str, str] | None, home: Path | None, now: float | None,
) -> tuple[str | None, str | None, str | None]:
    active = provider_environment(os.environ if env is None else env)
    eff_home = _effective_home(active, home)
    current_now = time.time() if now is None else now
    saw_error: str | None = None

    for source in sources:
        if source.kind is SecretSourceKind.ENV and source.env_var:
            val = (active.get(source.env_var) or "").strip()
            if val:
                return val, f"env:{source.env_var}", None
        elif source.kind is SecretSourceKind.OWNER_SECRET:
            text, err = _read_private_file(_secret_file_path(owner, profile.id))
            if err is None and text and (secret := text.strip()):
                place = _key_address(owner, profile.id, _stored_records(owner).get(profile.id), secret)
                if place == _key_place(profile.to_dict()):
                    return secret, "owner_secret", None
                err = KEY_ADDRESS_UNKNOWN if place is None else KEY_ELSEWHERE
            if err not in (None, "missing"):
                saw_error = err
        elif source.kind is SecretSourceKind.DOTENV_FILE and source.path and source.env_var:
            text, err = _read_private_file(_expand_user_path(source.path, home=eff_home))
            if err is None and text is not None:
                found = _extract_dotenv_value(text, source.env_var)
                if found:
                    return found, f"dotenv:{Path(source.path).name}", None
            elif err not in (None, "missing"):
                saw_error = err
        elif source.kind is SecretSourceKind.JSON_FILE and source.path and source.json_path:
            text, err = _read_private_file(_expand_user_path(source.path, home=eff_home))
            if err is None and text is not None:
                try:
                    doc = json.loads(text)
                except ValueError:
                    saw_error = "invalid_json"
                    continue
                if isinstance(doc, Mapping):
                    if source.expires_json_path and _is_expired(_extract_json_value(doc, source.expires_json_path), current_now):
                        saw_error = "token_expired"
                        continue
                    found = _extract_json_value(doc, source.json_path)
                    if isinstance(found, str) and found.strip():
                        return found.strip(), f"json:{Path(source.path).name}", None
            elif err not in (None, "missing"):
                saw_error = err
    return None, None, saw_error or "missing_credential"


def list_presets() -> list[dict[str, Any]]:
    """Return built-in provider/subscription preset templates."""
    return [dict(PROVIDER_PRESETS[name], preset=name) for name in sorted(PROVIDER_PRESETS)]


def configure_provider(owner: Path, params: Mapping[str, Any]) -> ProviderProfile:
    """Create or update a declarative provider profile in private owner ``providers.json``.

    A stored key is never sent to another address than its own. Another address is refused while one is stored, unless
    PARAMS say with ``delete_stored_key`` that the person deletes it.
    """
    if not isinstance(params, Mapping):
        raise ProviderRegistryError("invalid_params", "params must be a mapping")
    preset_name = params.get("preset")
    merged: dict[str, Any] = {}
    resolved_preset: str | None = None
    if preset_name is not None and str(preset_name).strip():
        key = str(preset_name).strip().lower()
        if key not in PROVIDER_PRESETS:
            raise ProviderRegistryError("unknown_preset", f"unknown provider preset {key!r}")
        merged.update(PROVIDER_PRESETS[key])
        resolved_preset = key
    for k, v in params.items():
        if k not in ("preset", "delete_stored_key") and v is not None:
            merged[k] = v
    profile = _validate_profile(merged, preset_name=resolved_preset)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        if profile.id not in store["providers"] and len(store["providers"]) >= _MAX_PROVIDERS:
            raise ProviderRegistryError("provider_limit_reached", "maximum configured providers reached")
        stored = store["providers"].get(profile.id)
        if profile.id in store["providers"] and isinstance(_read_record(profile.id, stored), ProviderRegistryError):
            raise ProviderRegistryError(UNREADABLE_RECORD, f"{profile.id}: remove the provider or choose another ID")
        _make_room(owner, profile, stored, delete=params.get("delete_stored_key") is True)
        if _key_place(profile.to_dict()) != _key_place(stored) or not profile.enabled:
            key_folders.end_use(owner, profile.id)
        store["providers"][profile.id] = profile.to_dict()
        _write_store_verified(dir_fd, store)
    return profile


def _make_room(owner: Path, profile: ProviderProfile, stored: object, *, delete: bool = False) -> None:
    """Every way of saving asks here first. A key in OWNER that was given for another address than PROFILE's, or for one
    that nobody knows, stops it, unless the person said that this key is deleted. STORED is the present record."""
    text, _ = _read_private_file(_secret_file_path(owner, profile.id))
    place = _key_address(owner, profile.id, stored, (text or "").strip())
    if place == _key_place(profile.to_dict()) or not _holds_key(owner, profile.id):
        return
    where = key_folders.shown(owner)
    if not delete:
        code = KEY_ADDRESS_UNKNOWN if place is None else KEY_ELSEWHERE
        raise ProviderRegistryError(code, f"{profile.id}: delete its stored key in {where} first")
    key_folders.delete_here(owner, profile.id)
    if _holds_key(owner, profile.id):
        raise ProviderRegistryError("key_not_deleted", f"{profile.id}: the key remains in {where}")


def _key_address(owner: Path, provider_id: str, stored: object, secret: str) -> list[Any] | None:
    """The place that SECRET was given for. For the key of an earlier version the record says it, if it is whole."""
    record = _read_record(provider_id, stored)
    whole = isinstance(record, ProviderProfile) and _key_place(stored) == _key_place(record.to_dict())
    return key_folders.place_of_key(owner, provider_id, secret, _key_place(stored) if whole else None)


def _key_place(record: Mapping[str, Any] | None) -> list[Any] | None:
    """Where a provider's key is sent, and how."""
    return None if record is None else [record.get(name) for name in ("base_url", "auth_pattern", "auth_header")]


def _confirmed_as(profile: ProviderProfile) -> list[Any]:
    """What a person agrees to: these keys go to this address in this way."""
    record = profile.to_dict()
    return [*(_key_place(record) or ()), record["credential_sources"]]


def _key_confirmed(owner: Path, profile: ProviderProfile) -> bool:
    """Whether a key that the owner keeps elsewhere may go to this address. A key typed in for it needs no more."""
    if all(source.kind is SecretSourceKind.OWNER_SECRET for source in profile.credential_sources):
        return True
    preset = PROVIDER_PRESETS.get(profile.preset or "")
    if preset is not None and _confirmed_as(_validate_profile(preset)) == _confirmed_as(profile):
        return True
    with _owner_lock(owner, exclusive=False) as dir_fd:
        confirmed = _read_store(dir_fd).get("confirmed_keys")
    return isinstance(confirmed, Mapping) and confirmed.get(profile.id) == _confirmed_as(profile)


def confirm_key_place(owner: Path, provider_id: str, base_url: str) -> ProviderProfile:
    """Record that a person sends this provider's key to BASE_URL. Any change of address or key asks again."""
    profile = get_provider(owner, provider_id)
    if base_url != profile.base_url:
        raise ProviderRegistryError(KEY_NOT_CONFIRMED, f"{profile.id} now has another address")
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        if store["providers"].get(profile.id) != profile.to_dict():
            raise ProviderRegistryError(KEY_NOT_CONFIRMED, f"{profile.id} changed meanwhile")
        confirmed = store.get("confirmed_keys")
        store["confirmed_keys"] = {**(confirmed if isinstance(confirmed, dict) else {}), profile.id: _confirmed_as(profile)}
        _write_store_verified(dir_fd, store)
    return profile


def checked_secret(secret: object) -> bytes:
    """SECRET as it is stored. Raises for one that no provider could take, before anything is written."""
    if not isinstance(secret, str) or not secret.strip() or any(sign in secret for sign in "\x00\n\r"):
        raise ProviderRegistryError("invalid_secret", "secret must be a non-empty single-line string")
    cleaned = secret.strip().encode("utf-8")
    if len(cleaned) > _MAX_SECRET_BYTES:
        raise ProviderRegistryError("invalid_secret", "secret exceeds size cap")
    return cleaned


def set_provider_secret(owner: Path, provider_id: str, secret: str) -> dict[str, Any]:
    """Persist an API key or bearer token into owner-only ``0600`` storage (never echoed)."""
    pid = _checked_id(provider_id)
    cleaned = checked_secret(secret)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        profile = _configured(store, pid)
        _make_room(owner, profile, store["providers"][pid])
        key_folders.put_key(owner, pid, cleaned + b"\n", _key_place(profile.to_dict()) or ())
    return {"provider": pid, "stored": True, "sha256_prefix": hashlib.sha256(cleaned).hexdigest()[:12]}


def _checked_id(provider_id: str) -> str:
    pid = provider_id.strip().lower()
    if not _ID_RE.fullmatch(pid):
        raise ProviderRegistryError("invalid_provider_id", f"invalid provider id {provider_id!r}")
    return pid


def delete_provider_secret(owner: Path, provider_id: str, places: Iterable[str] | None = None) -> dict[str, Any]:
    """The person's "Delete key": in OWNER, or in the PLACES they were shown. ``remains`` names where a key still lies."""
    pid = _checked_id(provider_id)
    removed, remains = key_folders.delete_key(owner, pid, places)
    return {"provider": pid, "secret_removed": removed, "remains": remains}


def remove_provider(owner: Path, provider_id: str) -> dict[str, Any]:
    """Remove a configured provider from ``providers.json``. Its key stays, unused, and ``remains`` names the place."""
    pid = _checked_id(provider_id)
    with _owner_lock(owner, exclusive=True) as dir_fd:
        store = _read_store(dir_fd)
        if pid not in store["providers"]:
            raise ProviderRegistryError("provider_not_found", pid)
        key_folders.end_use(owner, pid)
        stored = store["providers"].pop(pid)
        secret = (_read_private_file(_secret_file_path(owner, pid))[0] or "").strip()
        if secret and (place := _key_address(owner, pid, stored, secret)) is not None:
            key_folders.keep_place(owner, pid, secret, place)  # The key stays, so its address stays with it.
        if isinstance(store.get("confirmed_keys"), dict):
            store["confirmed_keys"].pop(pid, None)
        _write_store_verified(dir_fd, store)
    return {"provider": pid, "removed": True, "remains": [key_folders.shown(owner)] if _holds_key(owner, pid) else []}


def _stored_records(owner: Path) -> dict[str, Any]:
    with _owner_lock(owner, exclusive=False) as dir_fd:
        return _read_store(dir_fd)["providers"]


def _read_record(pid: str, raw: object) -> ProviderProfile | ProviderRegistryError:
    """The record as this build reads it, or why it cannot. Another build of the owner can write other kinds."""
    try:
        profile = _validate_profile(raw)
    except ProviderRegistryError as error:
        return error
    if profile.id != pid:
        return ProviderRegistryError("invalid_provider_id", f"the record names {profile.id!r}")
    return profile


def is_configured(owner: Path, provider_id: str) -> bool:
    """Whether the owner's file has this provider, readable or not."""
    return provider_id in _stored_records(owner)


def list_providers(owner: Path) -> list[ProviderProfile]:
    """The providers that this build can read, by ID. ``provider_rows`` also names the others."""
    return [found for pid, raw in sorted(_stored_records(owner).items())
            if isinstance(found := _read_record(pid, raw), ProviderProfile)]


def provider_rows(
    owner: Path, *, env: Mapping[str, str] | None = None, home: Path | None = None, offline: bool = False
) -> list[dict[str, Any]]:
    """The state of every configured provider. A record that this build cannot read is shown as unavailable."""
    return [
        _unreadable_row(pid, raw, profile) if isinstance(profile := _read_record(pid, raw), ProviderRegistryError)
        else probe_provider_passive(owner, profile, env=env, home=home, offline=offline)
        for pid, raw in sorted(_stored_records(owner).items())
    ]


def _unreadable_row(pid: str, raw: object, why: ProviderRegistryError) -> dict[str, Any]:
    label = raw.get("label") if isinstance(raw, Mapping) else None
    field = why.code.removeprefix("invalid_").replace("_", " ")
    return {
        "provider": pid, "label": label if isinstance(label, str) and label else pid, "destination": pid, "custom": True,
        "preset": None, "wire_pattern": "", "auth_pattern": "", "readiness": "invalid", "status_label": f"Unreadable · {field}",
        "available": False, "network": False, "base_url": None, "models": [], "default_model": None,
        "effort_levels": [], "credential_sources": [], "matched_source": None, "supports_streaming": False,
        "supports_tools": False, "error": UNREADABLE_RECORD, "reason": why.code,
    }


def get_provider(owner: Path, provider_id: str) -> ProviderProfile:
    """Return one configured custom provider profile by ID."""
    pid = provider_id.strip().lower()
    with _owner_lock(owner, exclusive=False) as dir_fd:
        return _configured(_read_store(dir_fd), pid)


def _configured(store: Mapping[str, Any], pid: str) -> ProviderProfile:
    raw = store["providers"].get(pid)
    if raw is None:
        raise ProviderRegistryError("provider_not_found", pid)
    profile = _read_record(pid, raw)
    if isinstance(profile, ProviderRegistryError):
        raise ProviderRegistryError(UNREADABLE_RECORD, f"{pid}: {profile.code}") from profile
    return profile


def probe_provider_passive(
    owner: Path,
    profile: ProviderProfile,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    offline: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Passive zero-network readiness check for a custom provider profile (never returns secrets)."""
    active = os.environ if env is None else env
    is_off = offline or (active.get("SYNTH_CODE_OFFLINE") or "").strip().lower() in _OFFLINE_TRUTHY
    network = not is_loopback_url(profile.base_url)
    host = urlparse(profile.base_url).hostname
    destination = str(host or profile.label)

    if not profile.enabled:
        readiness, status_label, matched, err = "not_configured", "Disabled", None, "provider_disabled"
    elif is_off and network:
        readiness, status_label, matched, err = "offline", "Offline", None, "remote_provider_offline_refused"
    else:
        secret, matched, err = resolve_provider_secret(owner, profile, env=active, home=home, now=now)
        if secret is not None:
            readiness, status_label, err = "ready", "Ready", None
        elif err in {"insecure_permissions", "invalid_json", "token_expired"}:
            readiness, status_label = "invalid", "Expired" if err == "token_expired" else "Invalid"
        elif err in _KEY_FOR_OTHER:
            readiness, status_label = "invalid", _KEY_FOR_OTHER[err]
        elif err == KEY_NOT_CONFIRMED:
            readiness, status_label = "sign_in", "Confirm key"
        else:
            readiness, status_label = "sign_in", "Missing key"

    return {
        "provider": profile.id,
        "label": profile.label,
        "destination": destination,
        "custom": True,
        "preset": profile.preset,
        "wire_pattern": profile.wire_pattern.value,
        "auth_pattern": profile.auth_pattern.value,
        "readiness": readiness,
        "status_label": status_label,
        "available": readiness == "ready",
        "network": network,
        "base_url": profile.base_url,
        "models": list(profile.models),
        "default_model": profile.default_model,
        "effort_levels": list(profile.effort_levels),
        "credential_sources": [s.to_dict() for s in profile.credential_sources],
        "matched_source": matched,
        "supports_streaming": True,
        "supports_tools": False,
        "error": err,
    }
