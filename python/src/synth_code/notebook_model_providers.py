"""First-class Notebook model providers: Codex/GPT, Inkling (Shoal/Synth), and local loopback.

Passive readiness checks are strictly read-only over local credential files with
zero network calls and never expose or persist OAuth tokens, API keys, or headers.
Remote providers fail closed when ``SYNTH_CODE_OFFLINE`` is truthy or ``offline=True``.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import queue
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib import error as url_error
from uuid import uuid4

from . import notebook_local_runtime as local_runtime
from . import notebook_transport as transport
from .limits import LIMITS

if TYPE_CHECKING:
    from .notebook_steering import RunningMessages

__all__ = (
    "CODEX_DEFAULT_MODEL", "CODEX_MODELS", "DEFAULT_PROVIDER_ORDER",
    "INKLING_DEFAULT_MODEL", "INKLING_MODELS", "PROVIDER_DESTINATIONS",
    "PROVIDER_LABELS", "STATUS_LABELS", "TURN_TIMEOUT_SECONDS", "ModelProviderError", "ProviderErrorCode",
    "ProviderKind", "ProviderReadiness", "ProviderStatus", "codex_models",
    "describe_active_provider", "describe_catalog", "generate_with_provider",
    "inkling_models", "is_offline", "messages_byte_count", "output_limit", "probe_codex_passive",
    "probe_inkling_passive", "probe_local_loopback_passive", "resolve_agent_preview_model",
    "run_agent_model_generate", "stream_provider_generate", "validate_provider_fields",
)

CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
CODEX_MODELS: tuple[str, ...] = (
    "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna",
    "gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "gpt-5-mini",
)
INKLING_DEFAULT_MODEL = "inkling-2-mini"
INKLING_MODELS: tuple[str, ...] = ("inkling-2-mini",)
_SHOAL_ORIGIN, _SYNTH_API_ORIGIN = "https://shoal.usesynth.ai", "https://api.usesynth.ai"
_SHOAL_MARKER = "synth-code-shoal-v1/"
_OFFLINE_TRUTHY = frozenset({"1", "true", "yes", "on"})
_LOOPBACK_ALIASES = frozenset({"ollama", "mlx", "llamacpp", "loopback_custom"})
_MAX_CRED_BYTES, _MAX_OUTPUT_BYTES, _POLL_SECONDS = 64 * 1024, 256 * 1024, 0.05
TURN_TIMEOUT_SECONDS = LIMITS.notebook_model_providers_turn_timeout_seconds


class ProviderKind(StrEnum):
    CODEX = "codex"
    INKLING = "inkling"
    LOCAL_LOOPBACK = "local_loopback"


# Loopback servers vary in tool support, so they keep the single completion.
_TOOL_PROVIDERS = frozenset({ProviderKind.CODEX, ProviderKind.INKLING})
DEFAULT_PROVIDER_ORDER: tuple[ProviderKind, ...] = (ProviderKind.CODEX, ProviderKind.INKLING, ProviderKind.LOCAL_LOOPBACK)
PROVIDER_LABELS: dict[str, str] = {"codex": "Codex / GPT", "inkling": "Inkling (Shoal · Synth)", "local_loopback": "Local (Ollama / MLX / llama.cpp)"}
PROVIDER_DESTINATIONS: dict[str, str] = {"codex": "ChatGPT Codex", "inkling": "Shoal · Synth", "local_loopback": "Localhost", "bundled": "Localhost"}


class ProviderReadiness(StrEnum):
    READY = "ready"
    SIGN_IN = "sign_in"
    OFFLINE = "offline"
    NOT_CONFIGURED = "not_configured"
    INVALID = "invalid"


STATUS_LABELS: dict[str, str] = {"ready": "Ready", "sign_in": "Sign in", "offline": "Offline", "not_configured": "Not configured", "invalid": "Invalid"}


class ProviderErrorCode(StrEnum):
    REMOTE_OFFLINE_REFUSED = "remote_provider_offline_refused"
    CODEX_UNAUTHENTICATED = "codex_unauthenticated"
    CODEX_EXPIRED = "codex_auth_expired"
    CODEX_THROTTLED = "codex_throttled"
    CODEX_USAGE_LIMIT = "codex_usage_limit_reached"
    INKLING_UNAUTHENTICATED = "inkling_unauthenticated"
    INKLING_EXPIRED = "inkling_session_expired"
    INKLING_THROTTLED = "inkling_throttled"
    INKLING_BUDGET_EXHAUSTED = "inkling_budget_exhausted"
    INVALID_PROVIDER = "invalid_model_provider"
    INVALID_MODEL = "invalid_provider_model"
    PROVIDER_FAILED = "provider_inference_failed"
    CANCELLED = "cancelled"
    EMPTY_OUTPUT = "empty_model_output"
    INPUT_LIMIT = "model_input_limit"
    TIMEOUT = "provider_timeout"
    MALFORMED_STEP = "provider_step_malformed"
    UNAVAILABLE = "provider_unavailable"


class ModelProviderError(ValueError):
    """Typed fail-closed error for Notebook model providers (never embeds credentials)."""

    def __init__(self, code: ProviderErrorCode | str, detail: str = "") -> None:
        self.code = code.value if isinstance(code, ProviderErrorCode) else str(code)
        self.detail = detail
        super().__init__(self.code if not detail else f"{self.code}: {detail}")


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    provider: ProviderKind
    readiness: ProviderReadiness
    models: tuple[str, ...]
    default_model: str | None
    plan: str | None = None
    base_url: str | None = None
    runtime_kind: str | None = None
    supports_live_steering: bool = False
    error_code: str | None = None

    @property
    def available(self) -> bool: return self.readiness is ProviderReadiness.READY
    @property
    def destination(self) -> str: return PROVIDER_DESTINATIONS[self.provider.value]
    @property
    def network(self) -> bool: return self.provider is not ProviderKind.LOCAL_LOOPBACK
    @property
    def label(self) -> str: return PROVIDER_LABELS[self.provider.value]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider.value, "label": self.label, "destination": self.destination,
            "readiness": self.readiness.value, "status_label": STATUS_LABELS[self.readiness.value],
            "available": self.available, "network": self.network, "models": list(self.models),
            "default_model": self.default_model, "plan": self.plan, "base_url": self.base_url,
            "runtime_kind": self.runtime_kind, "supports_streaming": True,
            "supports_live_steering": self.supports_live_steering, "supports_tools": supports_tools(self.provider),
            "error": self.error_code,
        }


def codex_models() -> tuple[str, ...]:
    try:
        from . import codex_sub

        return tuple(codex_sub.MODELS)
    except ImportError:
        return CODEX_MODELS


def inkling_models(extra: Sequence[str] = ()) -> tuple[str, ...]:
    return tuple(dict.fromkeys([*INKLING_MODELS, *(m.strip() for m in extra if isinstance(m, str) and m.strip())]))


def is_offline(env: Mapping[str, str] | None = None, *, offline: bool = False) -> bool:
    return offline or ((os.environ if env is None else env).get("SYNTH_CODE_OFFLINE") or "").strip().lower() in _OFFLINE_TRUTHY


def messages_byte_count(messages: Sequence[Mapping[str, Any]]) -> int:
    return sum(
        len(c.encode("utf-8")) if isinstance((c := m.get("content", "")), str)
        else len(json.dumps(c, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        for m in messages
    )


def _effective_home(env: Mapping[str, str], home: Path | None) -> Path:
    if home is not None:
        return home.expanduser().resolve()
    for key in ("SYNTH_NOTEBOOK_HOST_HOME", "HOME"):
        if (raw := env.get(key)) and raw.startswith("/") and "\x00" not in raw and Path(raw).is_dir():
            return Path(raw).resolve()
    return Path.home().resolve()


def _read_private_json(path: Path, *, max_bytes: int = _MAX_CRED_BYTES) -> tuple[dict[str, Any] | None, str | None]:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "invalid"
    try:
        with os.fdopen(fd, encoding="utf-8") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077) or st.st_size > max_bytes:
                return None, "invalid"
            raw = stream.read(max_bytes + 1)
            if len(raw.encode("utf-8")) > max_bytes:
                return None, "invalid"
            doc = json.loads(raw)
    except (OSError, ValueError):
        return None, "invalid"
    return (doc, None) if isinstance(doc, dict) else (None, "invalid")


def _nonempty(v: object) -> bool:
    return isinstance(v, str) and bool(v.strip()) and "\n" not in v and "\r" not in v


def _jwt_plan_label(token: object) -> str | None:
    if not isinstance(token, str) or len(parts := token.strip().split(".")) != 3 or not parts[1]:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode((parts[1] + "=" * (-len(parts[1]) % 4)).encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, Mapping):
        return None
    ac = claims.get("https://api.openai.com/auth")
    raw = (ac.get("chatgpt_plan_type") or ac.get("plan_type") if isinstance(ac, Mapping) else None) or claims.get("chatgpt_plan_type") or claims.get("plan_type") or claims.get("plan")
    cleaned = raw.strip().lower().removeprefix("chatgpt_").removeprefix("chatgpt-") if isinstance(raw, str) and 0 < len(raw.strip()) <= LIMITS.notebook_plan_name_chars_max else ""
    return cleaned.title() if cleaned else None


def _exp_ok(rec: Mapping[str, Any], now: float) -> bool:
    if (exp := rec.get("expires_at")) is None:
        return True
    if type(exp) in (int, float):
        return float(exp) > now
    if isinstance(exp, str) and exp.strip():
        try:
            dt = datetime.fromisoformat(exp.strip())
            return dt.tzinfo is not None and dt.timestamp() > now
        except ValueError:
            return False
    return False


def _codex_auth_candidates(active: Mapping[str, str], home: Path | None, auth_file: Path | None = None) -> tuple[Path, ...]:
    if auth_file is not None:
        return (auth_file,)
    if (codex_home := active.get("CODEX_HOME")) and codex_home.startswith("/") and "\x00" not in codex_home:
        return (Path(codex_home) / "auth.json",)
    base_home, xdg = _effective_home(active, home), active.get("XDG_CONFIG_HOME")
    cfg_root = Path(xdg) / "synth-code" if xdg and xdg.startswith("/") and "\x00" not in xdg else base_home / ".config/synth-code"
    return (cfg_root / "chatgpt/auth.json", base_home / ".codex/auth.json")


def probe_codex_passive(*, env: Mapping[str, str] | None = None, home: Path | None = None, auth_file: Path | None = None, offline: bool = False) -> ProviderStatus:
    """Read-only check of local Codex auth file (ZERO network calls, ZERO token leakage)."""
    active, models = (os.environ if env is None else env), codex_models()
    if is_offline(active, offline=offline):
        return ProviderStatus(ProviderKind.CODEX, ProviderReadiness.OFFLINE, models, CODEX_DEFAULT_MODEL, error_code=ProviderErrorCode.REMOTE_OFFLINE_REFUSED.value)
    saw_invalid = False
    for candidate in _codex_auth_candidates(active, home, auth_file):
        doc, err = _read_private_json(candidate)
        if err == "missing":
            continue
        if err is not None or doc is None:
            saw_invalid = True
            continue
        tokens = doc.get("tokens") if isinstance(doc.get("tokens"), Mapping) else {}
        oauth = doc.get("oauth") if isinstance(doc.get("oauth"), Mapping) else {}
        if not any(_nonempty(c) for c in (tokens.get("access_token"), doc.get("access_token"), oauth.get("access_token"))):
            continue
        plan = next((str(p).strip().title() for p in (doc.get("chatgpt_plan_type"), doc.get("plan_type"), doc.get("plan"), tokens.get("plan_type")) if isinstance(p, str) and 0 < len(p.strip()) <= LIMITS.notebook_plan_name_chars_max), None)
        plan = plan or next((p for t in (tokens.get("id_token"), doc.get("id_token"), tokens.get("access_token"), doc.get("access_token")) if (p := _jwt_plan_label(t))), "ChatGPT subscription")
        return ProviderStatus(ProviderKind.CODEX, ProviderReadiness.READY, models, CODEX_DEFAULT_MODEL, plan=plan)
    return ProviderStatus(ProviderKind.CODEX, ProviderReadiness.INVALID if saw_invalid else ProviderReadiness.SIGN_IN, models, CODEX_DEFAULT_MODEL, error_code="codex_auth_invalid" if saw_invalid else ProviderErrorCode.CODEX_UNAUTHENTICATED.value)


def probe_inkling_passive(*, env: Mapping[str, str] | None = None, home: Path | None = None, credentials_file: Path | None = None, offline: bool = False, now: float | None = None) -> ProviderStatus:
    """Read-only check of local Synth/Shoal session state (ZERO network calls, ZERO token leakage)."""
    active, current_now, base_models = (os.environ if env is None else env), (time.time() if now is None else now), inkling_models()
    if is_offline(active, offline=offline):
        return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.OFFLINE, base_models, INKLING_DEFAULT_MODEL, error_code=ProviderErrorCode.REMOTE_OFFLINE_REFUSED.value)
    if (grant_file := (active.get("SYNTH_CODE_INFERENCE_GRANT_FILE") or "").strip()):
        if not grant_file.startswith("/") or "\x00" in grant_file:
            return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.INVALID, base_models, INKLING_DEFAULT_MODEL, error_code=ProviderErrorCode.INKLING_UNAUTHENTICATED.value)
        doc, err = _read_private_json(Path(grant_file), max_bytes=16384)
        ok = err is None and doc is not None and str(doc.get("origin", "")).rstrip("/") == _SHOAL_ORIGIN and _nonempty(doc.get("token")) and _nonempty(doc.get("organization")) and doc.get("expires_at") is not None and _exp_ok(doc, current_now)
        return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.READY if ok else ProviderReadiness.SIGN_IN, base_models, INKLING_DEFAULT_MODEL, plan="Shoal grant" if ok else None, error_code=None if ok else (ProviderErrorCode.INKLING_EXPIRED.value if err is None else ProviderErrorCode.INKLING_UNAUTHENTICATED.value))
    if _nonempty(active.get("SYNTH_CODE_INFERENCE_SESSION")):
        return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.READY, base_models, INKLING_DEFAULT_MODEL, plan="Shoal session")
    explicit_auth = active.get("SYNTH_AUTH_FILE")
    cred_path = credentials_file or (Path(explicit_auth) if explicit_auth and explicit_auth.startswith("/") and "\x00" not in explicit_auth else _effective_home(active, home) / ".config/synth/credentials.json")
    doc, err = _read_private_json(cred_path)
    if err is not None or doc is None:
        return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.INVALID if err == "invalid" else ProviderReadiness.SIGN_IN, base_models, INKLING_DEFAULT_MODEL, error_code=ProviderErrorCode.INKLING_UNAUTHENTICATED.value)
    shoal_rec, api_rec, extra, shoal_valid, shoal_expired = doc.get(_SHOAL_ORIGIN), doc.get(_SYNTH_API_ORIGIN), [], False, False
    if isinstance(shoal_rec, Mapping) and _nonempty(shoal_rec.get("access_token")):
        if isinstance((cid := shoal_rec.get("client_id")), str) and cid.startswith(_SHOAL_MARKER):
            try:
                if isinstance((meta := json.loads(cid[len(_SHOAL_MARKER) :])), Mapping) and isinstance(meta.get("eligible_model_ids"), list):
                    extra.extend(m for m in meta["eligible_model_ids"] if isinstance(m, str))
            except ValueError:
                pass
        shoal_valid, shoal_expired = _exp_ok(shoal_rec, current_now), not _exp_ok(shoal_rec, current_now)
    oauth_valid = isinstance(api_rec, Mapping) and _nonempty(api_rec.get("access_token")) and _exp_ok(api_rec, current_now)
    models = inkling_models(extra)
    if shoal_valid or oauth_valid:
        return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.READY, models, INKLING_DEFAULT_MODEL, plan="Synth Shoal" if shoal_valid else "Synth OAuth")
    return ProviderStatus(ProviderKind.INKLING, ProviderReadiness.SIGN_IN, models, INKLING_DEFAULT_MODEL, error_code=ProviderErrorCode.INKLING_EXPIRED.value if shoal_expired else ProviderErrorCode.INKLING_UNAUTHENTICATED.value)


def probe_local_loopback_passive(*, runtime_config: local_runtime.LocalRuntimeConfig | None = None, env: Mapping[str, str] | None = None, probe_socket: bool = False) -> ProviderStatus:
    """Inspect configured loopback runtime (Ollama / MLX / llama.cpp); remains allowed offline."""
    cfg = runtime_config if runtime_config is not None else local_runtime.config_from_env(os.environ if env is None else env)
    if cfg.kind == local_runtime.LocalRuntimeKind.BUNDLED or cfg.base_url is None:
        return ProviderStatus(ProviderKind.LOCAL_LOOPBACK, ProviderReadiness.NOT_CONFIGURED, (), None)
    if probe_socket:
        p = local_runtime.probe_local_runtime(cfg)
        return ProviderStatus(ProviderKind.LOCAL_LOOPBACK, ProviderReadiness.READY if p.available else ProviderReadiness.NOT_CONFIGURED, p.models, p.selected_model, base_url=p.base_url, runtime_kind=cfg.kind.value, supports_live_steering=True, error_code=p.error_code)
    return ProviderStatus(ProviderKind.LOCAL_LOOPBACK, ProviderReadiness.READY, (cfg.model_name,) if cfg.model_name else (), cfg.model_name or cfg.kind.value, base_url=cfg.base_url, runtime_kind=cfg.kind.value, supports_live_steering=True)


def validate_provider_fields(model_provider: str | None, model_runtime: str | None, model_url: str | None, model_name: str | None) -> tuple[str | None, str | None, str | None, str | None]:
    """Strictly validate persisted provider + loopback fields for ``toolchains.json``."""
    if model_provider is None:
        return (None, *local_runtime.validate_stored_fields(model_runtime, model_url, model_name))
    if not isinstance(model_provider, str) or not model_provider.strip():
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, "provider must be non-empty string")
    raw = model_provider.strip().lower()
    if raw in _LOOPBACK_ALIASES:
        return (ProviderKind.LOCAL_LOOPBACK.value, *local_runtime.validate_stored_fields(raw, model_url, model_name))
    try:
        kind = ProviderKind(raw)
    except ValueError as exc:
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {model_provider!r}") from exc
    clean_model: str | None = None
    if model_name not in (None, ""):
        if not isinstance(model_name, str) or not model_name.strip() or len(model_name) > 256 or "\x00" in model_name:
            raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, "invalid model name")
        clean_model = model_name.strip()
    if kind in (ProviderKind.CODEX, ProviderKind.INKLING):
        if model_url not in (None, ""):
            raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"{kind.value} does not accept custom url")
        if kind is ProviderKind.CODEX and clean_model is not None and clean_model not in codex_models():
            raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, f"unsupported Codex model {clean_model!r}")
        return kind.value, None, None, clean_model or (CODEX_DEFAULT_MODEL if kind is ProviderKind.CODEX else INKLING_DEFAULT_MODEL)
    rt_kind = model_runtime or (local_runtime.LocalRuntimeKind.LOOPBACK_CUSTOM.value if model_url else local_runtime.LocalRuntimeKind.OLLAMA.value)
    return (kind.value, *local_runtime.validate_stored_fields(rt_kind, model_url, clean_model))


def _provider_identity(provider: str, model_id: str, destination: str, base_url: str | None = None) -> str:
    body = json.dumps({"provider": provider, "model": model_id, "destination": destination, "base_url": base_url}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def describe_catalog(*, owner: Path | None = None, owner_config: Any = None, env: Mapping[str, str] | None = None, home: Path | None = None, provider: str | None = None, model_name: str | None = None, runtime_config: local_runtime.LocalRuntimeConfig | None = None, probe_loopback: bool = False, offline: bool = False, auth_file: Path | None = None, credentials_file: Path | None = None) -> dict[str, Any]:
    """Return full passive provider catalog and active selection (ZERO network calls)."""
    active, off = (os.environ if env is None else env), is_offline(env, offline=offline)
    cfg = owner_config
    if cfg is None and owner is not None:
        from . import notebook_runtime as rt

        cfg = rt.load_toolchain_config(owner)
    s_prov, s_rt, s_url, s_name = (getattr(cfg, k, None) for k in ("model_provider", "model_runtime", "model_url", "model_name")) if cfg is not None else (None, None, None, None)
    eff_rt = runtime_config if runtime_config is not None else local_runtime.resolve_stored_runtime(active, (s_rt, s_url, s_name))
    statuses = {"codex": probe_codex_passive(env=active, home=home, auth_file=auth_file, offline=off), "inkling": probe_inkling_passive(env=active, home=home, credentials_file=credentials_file, offline=off), "local_loopback": probe_local_loopback_passive(runtime_config=eff_rt, env=active, probe_socket=probe_loopback)}
    chosen_p, chosen_m, source = None, (model_name or (active.get("SYNTH_NOTEBOOK_MODEL_NAME") or "").strip() or None), "auto"
    if provider is not None:
        raw_p = provider.strip().lower()
        chosen_p = "local_loopback" if raw_p in _LOOPBACK_ALIASES else raw_p
        if chosen_p not in statuses:
            raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {provider!r}")
        source = "request"
    elif (env_p := (active.get("SYNTH_NOTEBOOK_PROVIDER") or "").strip().lower()):
        if env_p not in statuses:
            raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {env_p!r}")
        chosen_p, source = env_p, "env"
    elif ("SYNTH_NOTEBOOK_MODEL_RUNTIME" in active or "SYNTH_NOTEBOOK_MODEL_URL" in active) and eff_rt.kind != local_runtime.LocalRuntimeKind.BUNDLED:
        chosen_p, source = "local_loopback", "env"
    elif s_prov in statuses:
        chosen_p, chosen_m, source = s_prov, (chosen_m or s_name), "owner_config"
    elif eff_rt.kind != local_runtime.LocalRuntimeKind.BUNDLED:
        chosen_p, chosen_m, source = "local_loopback", (chosen_m or eff_rt.model_name), "owner_config"
    chosen_p = chosen_p or next((k.value for k in DEFAULT_PROVIDER_ORDER if statuses[k.value].available), "codex")
    st = statuses[chosen_p]
    eff_m = chosen_m or (CODEX_DEFAULT_MODEL if chosen_p == "codex" else INKLING_DEFAULT_MODEL if chosen_p == "inkling" else st.default_model or "local")
    if chosen_p == "codex" and eff_m not in st.models:
        raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, f"unsupported Codex model {eff_m!r}")
    return {
        "available": st.available, "provider": chosen_p, "selected_provider": chosen_p,
        "model": eff_m, "selected_model": eff_m, "name": eff_m, "destination": st.destination,
        "identity": _provider_identity(chosen_p, eff_m, st.destination, st.base_url),
        "network": st.network, "offline": off, "status": "Available" if st.available else STATUS_LABELS[st.readiness.value],
        "readiness": st.readiness.value, "source": source, "runtime": st.runtime_kind or chosen_p,
        "base_url": st.base_url, "supports_streaming": True, "supports_live_steering": st.supports_live_steering,
        "supports_tools": supports_tools(st.provider), "loopback_only": not st.network, "error": st.error_code,
        "providers": {k: v.to_dict() for k, v in statuses.items()}, "provider_order": [k.value for k in DEFAULT_PROVIDER_ORDER],
    }


def describe_active_provider(*, owner: Path | None = None, owner_config: Any = None, env: Mapping[str, str] | None = None, home: Path | None = None, provider: str | None = None, model_name: str | None = None, runtime_config: local_runtime.LocalRuntimeConfig | None = None, probe_loopback: bool = False, offline: bool = False, bundled_describe: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Describe active notebook model: explicit local weights if pinned, else first-class providers."""
    active = os.environ if env is None else env
    if provider is None and "SYNTH_NOTEBOOK_PROVIDER" not in active:
        if (raw_env := active.get("SYNTH_NOTEBOOK_MODEL")) == "":
            return {"available": False, "network": False, "status": "Not configured", "source": "disabled"}
        if raw_env is not None and bundled_describe is not None:
            return bundled_describe()
    return describe_catalog(owner=owner, owner_config=owner_config, env=active, home=home, provider=provider, model_name=model_name, runtime_config=runtime_config, probe_loopback=probe_loopback, offline=offline)


def supports_tools(provider: str) -> bool:
    """Whether a step on this provider may be offered tools. The bundled model and loopback may not."""
    return provider in _TOOL_PROVIDERS


def output_limit(provider: str, model_id: str) -> int:
    """The most output tokens one step can return: the model's own maximum, not a preference."""
    from . import codex_sub, notebook_model, shoal

    if provider == ProviderKind.CODEX and model_id in codex_models():
        # ChatGPT accepts no cap on the wire, so the catalog maximum is what applies.
        return codex_sub.resolve_output_token_cap(model_id)[0]
    if provider in _TOOL_PROVIDERS:
        return shoal.StepRole.SIDE.output_limit
    return local_runtime.OUTPUT_TOKENS_MAX if provider == ProviderKind.LOCAL_LOOPBACK else notebook_model.OUTPUT_TOKENS_MAX


def _adapt_step_messages(messages: Sequence[Mapping[str, Any]]) -> tuple[str, list[dict[str, str]]]:
    sys_parts, input_items = [], []
    for msg in messages:
        if msg.get("type") in ("function_call", "function_call_output"):
            input_items.append(dict(msg))
            continue
        content = msg.get("content", "")
        if not isinstance(content, str) or "\x00" in content:
            raise ModelProviderError(ProviderErrorCode.INPUT_LIMIT, "invalid message content")
        if str(msg.get("role") or "user") == "system":
            sys_parts.append(content)
        else:
            input_items.append({"type": "message", "role": "assistant" if msg.get("role") == "assistant" else "user", "content": content})
    if not input_items:
        raise ModelProviderError(ProviderErrorCode.INPUT_LIMIT, "at least one user message is required")
    return "\n\n".join(sys_parts), input_items


_ERROR_RULES: dict[ProviderKind, tuple[tuple[tuple[str, ...], ProviderErrorCode, str], ...]] = {
    ProviderKind.CODEX: (
        (("codex_auth_missing", "signed_out"), ProviderErrorCode.CODEX_UNAUTHENTICATED, "Codex sign-in required"),
        (("codex_auth_expired", "codex_auth_invalid", "expired"), ProviderErrorCode.CODEX_EXPIRED, "Codex session expired"),
        (("usage_limit", "allowance_exhausted"), ProviderErrorCode.CODEX_USAGE_LIMIT, "Codex usage limit reached"),
        (("rate_limit", "too_many_requests", "429"), ProviderErrorCode.CODEX_THROTTLED, "Codex rate limited"),
    ),
    ProviderKind.INKLING: (
        (("grant_required", "signed_out", "credential_unavailable", "credential_missing"), ProviderErrorCode.INKLING_UNAUTHENTICATED, "Synth sign-in required"),
        (("expired",), ProviderErrorCode.INKLING_EXPIRED, "Synth session expired"),
        (("budget", "allowance"), ProviderErrorCode.INKLING_BUDGET_EXHAUSTED, "Synth allowance exhausted"),
        (("rate_limit", "throttle", "overloaded"), ProviderErrorCode.INKLING_THROTTLED, "Shoal rate limited"),
    ),
}


def _map_remote_error(provider: ProviderKind, exc: BaseException) -> ModelProviderError:
    if isinstance(exc, ModelProviderError):
        return exc
    if isinstance(exc, PermissionError) and "offline_notebook" in str(exc):
        return ModelProviderError(ProviderErrorCode.REMOTE_OFFLINE_REFUSED, "offline notebook transport refused remote call")
    if isinstance(exc, TimeoutError):
        return ModelProviderError(ProviderErrorCode.TIMEOUT, f"{provider.value} request timed out")
    fault = getattr(exc, "fault", None)
    raw = " ".join(str(p) for p in (getattr(fault, "cause", None), getattr(fault, "code", None), getattr(exc, "code", None)) if p)
    status = getattr(exc, "status", None) or getattr(fault, "http_status", None)
    for tokens, code, msg in _ERROR_RULES[provider]:
        if any(t in raw.lower() for t in tokens):
            return ModelProviderError(code, msg)
    status_map = {
        401: (ProviderErrorCode.CODEX_EXPIRED if provider is ProviderKind.CODEX else ProviderErrorCode.INKLING_EXPIRED, "session expired"),
        429: (ProviderErrorCode.CODEX_THROTTLED if provider is ProviderKind.CODEX else ProviderErrorCode.INKLING_THROTTLED, "rate limited"),
    }
    if status == 402 and provider is ProviderKind.INKLING:
        return ModelProviderError(ProviderErrorCode.INKLING_BUDGET_EXHAUSTED, "Synth allowance exhausted")
    if status in status_map:
        return ModelProviderError(*status_map[status])
    if isinstance(exc, url_error.URLError):
        return ModelProviderError(ProviderErrorCode.UNAVAILABLE, f"{provider.value} endpoint unreachable")
    return ModelProviderError(ProviderErrorCode.PROVIDER_FAILED, raw or type(exc).__name__)


class _AbortStream(BaseException):
    pass


def _requested_calls(receipt: object) -> list[dict[str, str]]:
    from . import shoal

    calls = receipt.get("function_calls") if isinstance(receipt, Mapping) else None
    if not isinstance(calls, (list, tuple)) or not all(isinstance(call, shoal.FunctionCall) for call in calls):
        raise ModelProviderError(ProviderErrorCode.MALFORMED_STEP, "step receipt has no typed tool requests")
    return [call.wire() for call in calls]


def _build_remote_receipt(provider: ProviderKind, model_id: str, receipt: object, chunks: list[str], started: float, *, offered: bool = False) -> dict[str, Any]:
    wire_msgs = receipt.get("messages") if isinstance(receipt, Mapping) else None
    answer = "".join(m["text"] for m in wire_msgs if isinstance(m, Mapping) and isinstance(m.get("text"), str)) if isinstance(wire_msgs, list) and wire_msgs else "".join(chunks)
    calls = _requested_calls(receipt) if offered else []
    if not answer.strip() and not calls:
        raise ModelProviderError(ProviderErrorCode.EMPTY_OUTPUT, "empty response from provider")
    usage = receipt.get("usage") if isinstance(receipt, Mapping) and isinstance(receipt.get("usage"), Mapping) else {}
    dest = PROVIDER_DESTINATIONS[provider.value]
    result: dict[str, Any] = {
        "event": "done", "answer": answer,
        # None when the provider did not report a count.
        "input_tokens": usage["input_tokens"] if type(usage.get("input_tokens")) is int else None,
        "output_tokens": usage["output_tokens"] if type(usage.get("output_tokens")) is int else None,
        "elapsed_seconds": round(time.monotonic() - started, 3), "limit_reached": False,
        "provider": provider.value, "model": str(receipt.get("model") or model_id) if isinstance(receipt, Mapping) else model_id,
        "destination": dest, "identity": _provider_identity(provider.value, model_id, dest),
        "network": True, "runtime": provider.value, "supports_streaming": True, "supports_live_steering": False,
    }
    if offered:
        result["function_calls"] = calls
    if usage:
        result["usage"] = {k: v for k, v in usage.items() if type(v) is int and v >= 0}
    if isinstance(receipt, Mapping) and isinstance(receipt.get("shoal_receipt_id"), str):
        result["shoal_receipt_id"] = receipt["shoal_receipt_id"]
    return result


def _run_remote_step(*, provider: ProviderKind, model_id: str, messages: Sequence[Mapping[str, Any]], check: Callable[[], None] | None, cancel_event: threading.Event | None, timeout_seconds: float, env: Mapping[str, str], offline: bool, step_executor: Callable[[dict[str, Any], Callable[[object], None], Callable[[], bool]], Mapping[str, Any]], tools: Sequence[Mapping[str, Any]] = (), conversation: str | None = None, step_index: int = 0) -> Iterator[dict[str, Any]]:
    if is_offline(env, offline=offline):
        raise ModelProviderError(ProviderErrorCode.REMOTE_OFFLINE_REFUSED, f"{provider.value} blocked while offline")
    if check is not None:
        check()
    if cancel_event is not None and cancel_event.is_set():
        raise ModelProviderError(ProviderErrorCode.CANCELLED, "cancelled")
    from . import shoal

    instructions, input_items = _adapt_step_messages(messages)
    req_id = uuid4().hex
    step = {
        "version": 3, "kind": "step", "role": "side", "step": step_index, "model": model_id,
        "provider": "chatgpt-subscription" if provider is ProviderKind.CODEX else shoal.SHOAL_PROVIDER,
        "identity": f"notebook/{conversation or req_id}", "instructions": instructions, "input": input_items,
        "tools": [dict(tool) for tool in tools], "tool_choice": "auto" if tools else "none", "parallel_tool_calls": False,
        "max_output_tokens": shoal.StepRole.SIDE.output_limit,
    }
    ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()
    aborted, started, deadline = threading.Event(), time.monotonic(), time.monotonic() + float(timeout_seconds)

    def on_event(ev: object) -> None:
        if aborted.is_set() or (cancel_event is not None and cancel_event.is_set()):
            aborted.set()
            raise _AbortStream()
        if isinstance(ev, Mapping) and ev.get("type") == "response.output_text.delta" and isinstance((d := ev.get("delta")), str) and d:
            ev_q.put(("delta", d))

    def worker() -> None:
        try:
            ev_q.put(("done", step_executor(step, on_event, lambda: not aborted.is_set())))
        except _AbortStream:
            ev_q.put(("cancelled", None))
        except Exception as exc:  # noqa: BLE001 — cross-thread exception relay mapped on caller thread
            ev_q.put(("error", exc))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    chunks, streamed_bytes = [], 0
    while True:
        try:
            if check is not None:
                check()
        except BaseException:
            aborted.set()
            raise
        if cancel_event is not None and cancel_event.is_set():
            aborted.set()
            raise ModelProviderError(ProviderErrorCode.CANCELLED, "cancelled")
        if (rem := deadline - time.monotonic()) <= 0:
            aborted.set()
            raise ModelProviderError(ProviderErrorCode.TIMEOUT, f"{provider.value} timed out")
        try:
            tag, payload = ev_q.get(timeout=min(_POLL_SECONDS, rem))
        except queue.Empty:
            continue
        if tag == "delta":
            streamed_bytes += len(payload.encode("utf-8"))
            if streamed_bytes > _MAX_OUTPUT_BYTES:
                aborted.set()
                raise ModelProviderError(ProviderErrorCode.INPUT_LIMIT, "provider output limit exceeded")
            chunks.append(payload)
            yield {"event": "delta", "request_id": req_id, "delta": payload, "output_tokens": len(chunks), "provider": provider.value, "model": model_id}
        elif tag == "cancelled":
            raise ModelProviderError(ProviderErrorCode.CANCELLED, "cancelled")
        elif tag == "error":
            raise _map_remote_error(provider, payload) from payload
        else:
            thread.join(timeout=LIMITS.notebook_provider_reader_stop_seconds)
            if check is not None:
                check()
            yield _build_remote_receipt(provider, model_id, payload, chunks, started, offered=bool(tools))
            return


def _resolve_inkling_stdlib_endpoint(active: Mapping[str, str]) -> tuple[str, str, str | None]:
    now = time.time()
    if (grant_file := (active.get("SYNTH_CODE_INFERENCE_GRANT_FILE") or "").strip()):
        if not grant_file.startswith("/") or "\x00" in grant_file:
            raise ModelProviderError(ProviderErrorCode.INKLING_UNAUTHENTICATED, "invalid grant path")
        doc, err = _read_private_json(Path(grant_file), max_bytes=16384)
        if err is not None or doc is None or str(doc.get("origin", "")).rstrip("/") != _SHOAL_ORIGIN or not _nonempty(doc.get("token")) or not _nonempty(doc.get("organization")):
            raise ModelProviderError(ProviderErrorCode.INKLING_UNAUTHENTICATED, "Synth grant invalid")
        if doc.get("expires_at") is None or not _exp_ok(doc, now):
            raise ModelProviderError(ProviderErrorCode.INKLING_EXPIRED, "Synth grant expired")
        return _SHOAL_ORIGIN, str(doc["token"]).strip(), str(doc["organization"]).strip()
    if _nonempty(active.get("SYNTH_CODE_INFERENCE_SESSION")):
        return _SHOAL_ORIGIN, str(active["SYNTH_CODE_INFERENCE_SESSION"]).strip(), (active.get("SYNTH_CODE_ORG") or "").strip() or None
    explicit_auth = active.get("SYNTH_AUTH_FILE")
    cred_path = Path(explicit_auth) if explicit_auth and explicit_auth.startswith("/") and "\x00" not in explicit_auth else _effective_home(active, None) / ".config/synth/credentials.json"
    doc, err = _read_private_json(cred_path)
    shoal_rec = doc.get(_SHOAL_ORIGIN) if err is None and doc is not None else None
    if not isinstance(shoal_rec, Mapping) or not _nonempty(shoal_rec.get("access_token")):
        raise ModelProviderError(ProviderErrorCode.INKLING_UNAUTHENTICATED, "Synth Shoal sign-in required")
    if not _exp_ok(shoal_rec, now):
        raise ModelProviderError(ProviderErrorCode.INKLING_EXPIRED, "Synth Shoal session expired")
    org: str | None = None
    if isinstance((cid := shoal_rec.get("client_id")), str) and cid.startswith(_SHOAL_MARKER):
        try:
            meta = json.loads(cid[len(_SHOAL_MARKER) :])
            if isinstance(meta, Mapping) and isinstance(meta.get("binding"), Mapping) and _nonempty(meta["binding"].get("org_id")):
                org = str(meta["binding"]["org_id"]).strip()
        except ValueError:
            pass
    return _SHOAL_ORIGIN, str(shoal_rec["access_token"]).strip(), org


def _default_remote_exec(kind: ProviderKind, override: Callable[..., Mapping[str, Any]] | None, active: Mapping[str, str]) -> Callable[[dict[str, Any], Callable[[object], None], Callable[[], bool]], Mapping[str, Any]]:
    def _run(step: dict[str, Any], on_ev: Callable[[object], None], custody: Callable[[], bool]) -> Mapping[str, Any]:
        if kind is ProviderKind.CODEX:
            if override is not None:
                return override(step, on_event=on_ev)
            from . import codex_sub

            try:
                return codex_sub.infer_step(step, on_event=on_ev)
            except ModuleNotFoundError:
                cand = next((p for p in _codex_auth_candidates(active, None) if os.path.lexists(p)), None)
                if cand is None:
                    raise ModelProviderError(ProviderErrorCode.CODEX_UNAUTHENTICATED, "Codex sign-in required") from None
                return codex_sub.request_step(step, auth=codex_sub.read_auth(cand), on_event=on_ev)
        if override is not None:
            return override(step, on_event=on_ev, has_custody=custody)
        from . import shoal

        try:
            return shoal.infer_step(step, on_event=on_ev, has_custody=custody)
        except ModuleNotFoundError:
            origin, token, org = _resolve_inkling_stdlib_endpoint(active)
            return shoal.request_step(step, origin=origin, token=token, organization=org, fixture=None, opener=shoal.opener(), on_event=on_ev, has_custody=custody)
    return _run


def stream_provider_generate(messages: Sequence[Mapping[str, Any]], *, provider: str, model_id: str | None = None, limit: int = 256, check: Callable[[], None] | None = None, cancel_event: threading.Event | None = None, steer_queue: Any = None, timeout_seconds: float = TURN_TIMEOUT_SECONDS, env: Mapping[str, str] | None = None, offline: bool = False, runtime_config: local_runtime.LocalRuntimeConfig | None = None, codex_executor: Callable[..., Mapping[str, Any]] | None = None, shoal_executor: Callable[..., Mapping[str, Any]] | None = None, tools: Sequence[Mapping[str, Any]] = (), conversation: str | None = None, step_index: int = 0) -> Iterator[dict[str, Any]]:
    """Execute one streaming model step on ``codex``, ``inkling``, or ``local_loopback``.

    ``tools`` are definitions only. A requested call returns in the terminal event; nothing runs here.
    """
    active = os.environ if env is None else env
    try:
        kind = ProviderKind(provider.strip().lower())
    except ValueError as exc:
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {provider!r}") from exc
    if tools and kind not in _TOOL_PROVIDERS:
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"{kind.value} does not accept tools")
    if kind in (ProviderKind.CODEX, ProviderKind.INKLING):
        chosen = model_id or (CODEX_DEFAULT_MODEL if kind is ProviderKind.CODEX else INKLING_DEFAULT_MODEL)
        if kind is ProviderKind.CODEX and chosen not in codex_models():
            raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, f"unsupported Codex model {chosen!r}")
        override = codex_executor if kind is ProviderKind.CODEX else shoal_executor
        if override is None and transport.is_offline_process():
            from . import notebook_provider_worker as provider_worker

            yield from provider_worker.stream_provider_subprocess(provider=kind.value, model_id=chosen, messages=messages, limit=limit, timeout_seconds=timeout_seconds, check=check, cancel_event=cancel_event, env=active, offline=offline, tools=tools, conversation=conversation, step_index=step_index)
            return
        yield from _run_remote_step(provider=kind, model_id=chosen, messages=messages, check=check, cancel_event=cancel_event, timeout_seconds=timeout_seconds, env=active, offline=offline, step_executor=_default_remote_exec(kind, override, active), tools=tools, conversation=conversation, step_index=step_index)
        return
    cfg = runtime_config if runtime_config is not None else local_runtime.config_from_env(active)
    if model_id and cfg.model_name != model_id:
        cfg = local_runtime.LocalRuntimeConfig(cfg.kind, cfg.base_url, model_id)
    if transport.is_offline_process():
        from . import notebook_provider_worker as provider_worker

        yield from provider_worker.stream_provider_subprocess(provider="local_loopback", model_id=model_id, messages=messages, limit=limit, timeout_seconds=timeout_seconds, check=check, cancel_event=cancel_event, env=active, offline=offline, runtime_config=cfg, steer_queue=steer_queue)
        return
    for ev in local_runtime.stream_chat_completions(cfg, messages, limit=limit, check=check, cancel_event=cancel_event, steer_queue=steer_queue, timeout_seconds=timeout_seconds):
        extra = {"provider": "local_loopback", "destination": PROVIDER_DESTINATIONS["local_loopback"]} if ev["event"] in ("done", "cancelled") else {"provider": "local_loopback"}
        yield {**ev, **extra}


def generate_with_provider(messages: Sequence[Mapping[str, Any]], *, on_delta: Callable[[dict[str, Any]], None] | None = None, on_steered: Callable[[dict[str, Any]], None] | None = None, **kwargs: Any) -> dict[str, Any]:
    final: dict[str, Any] | None = None
    for ev in stream_provider_generate(messages, **kwargs):
        if ev["event"] == "delta" and on_delta is not None:
            on_delta(ev)
        elif ev["event"] == "steered" and on_steered is not None:
            on_steered(ev)
        elif ev["event"] in ("done", "cancelled"):
            final = {k: v for k, v in ev.items() if k != "event"}
    if final is None:
        raise ModelProviderError(ProviderErrorCode.PROVIDER_FAILED, "provider stream ended without terminal receipt")
    return final


def resolve_agent_preview_model(model_mod: Any, owner: Path, params: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve model metadata for ``agent/preview`` while preserving 0-arg test mocks."""
    raw_provider, raw_model, raw_offline = params.get("provider"), params.get("model"), params.get("offline", False)
    if raw_provider is not None and (not isinstance(raw_provider, str) or not raw_provider.strip()):
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, "invalid provider")
    if raw_model is not None and (not isinstance(raw_model, str) or not raw_model.strip()):
        raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, "invalid model")
    if type(raw_offline) is not bool:
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, "offline must be boolean")
    machine = (
        model_mod.describe(owner=owner, provider=raw_provider, model_name=raw_model, offline=raw_offline)
        if "owner" in inspect.signature(model_mod.describe).parameters
        else model_mod.describe()
    )
    provider_id = str(machine.get("provider") or machine.get("runtime") or "bundled")
    model_id = str(machine.get("selected_model") or machine.get("model") or machine.get("name") or provider_id)
    destination = str(machine.get("destination") or PROVIDER_DESTINATIONS.get(provider_id, "Localhost"))
    return machine, {"provider": provider_id, "model_id": model_id, "destination": destination, "offline": raw_offline}


def run_agent_model_generate(
    model_mod: Any, owner: Path, project_root: Path, plan: Mapping[str, Any], *, check: Callable[[], None],
    messages: RunningMessages | None = None,
) -> dict[str, Any]:
    """Dispatch ``model.generate`` with provider/model/offline when supported by ``model_mod``."""
    sig = inspect.signature(model_mod.generate)
    kwargs: dict[str, Any] = {"identity": plan["model"]["identity"], "limit": plan["limit"], "check": check}
    if "provider" in sig.parameters and plan.get("provider") in ("codex", "inkling", "local_loopback"):
        kwargs["provider"] = plan["provider"]
    if "model_name" in sig.parameters and isinstance(plan.get("model_id"), str):
        kwargs["model_name"] = plan["model_id"]
    if "offline" in sig.parameters:
        kwargs["offline"] = bool(plan.get("offline", False))
    if messages is not None:
        kwargs |= {"steer_queue": messages, "on_steered": messages.joined}
    return model_mod.generate(owner, project_root, plan["messages"], **kwargs)
