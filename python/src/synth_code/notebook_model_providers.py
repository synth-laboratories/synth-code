"""First-class Notebook model providers: Codex/GPT, Inkling (Shoal/Synth), and local loopback.

Passive readiness checks are strictly read-only over local credential files with
zero network calls and never expose or persist OAuth tokens, API keys, or headers.
Remote providers fail closed when ``SYNTH_CODE_OFFLINE`` is truthy or ``offline=True``.
"""

from __future__ import annotations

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
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib import error as url_error
from uuid import uuid4

from . import notebook_local_runtime as local_runtime
from . import notebook_transport as transport
from .edition import provider_environment
from .limits import LIMITS
from .model_routes import CHATGPT, provider_routes
from .outgoing import SECRETS_REMOVED, SECRETS_UNCHECKED, keep_here
from .project_file import ProjectFileRefused
from .security_preferences import private_lines

if TYPE_CHECKING:
    from .codex_sub import CodexAuth
    from .notebook_steering import RunningMessages

__all__ = (
    "CODEX_DEFAULT_MODEL", "CODEX_MODELS", "DEFAULT_PROVIDER_ORDER",
    "INKLING_DEFAULT_MODEL", "INKLING_MODELS", "PROVIDER_DESTINATIONS",
    "PROVIDER_LABELS", "STATUS_LABELS", "TURN_TIMEOUT_SECONDS", "ModelProviderError", "ProviderErrorCode",
    "ProviderKind", "ProviderReadiness", "ProviderStatus", "codex_binding", "codex_models",
    "describe_active_provider", "describe_catalog", "generate_with_provider",
    "inkling_models", "is_offline", "messages_byte_count", "output_limit", "probe_codex_passive",
    "probe_inkling_passive", "probe_local_loopback_passive", "resolve_agent_preview_model",
    "run_agent_model_generate", "stream_admitted", "stream_provider_generate", "validate_provider_fields",
)

CODEX_DEFAULT_MODEL = provider_routes(CHATGPT).default_model
CODEX_MODELS: tuple[str, ...] = tuple(provider_routes(CHATGPT).models)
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
    package = __package__ or "synth_code"
    if find_spec(f"{package}.codex_sub") is None:
        return CODEX_MODELS
    from . import codex_sub

    return tuple(codex_sub.MODELS)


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


def _notebook_codex_auth(
    active: Mapping[str, str], home: Path | None = None, auth_file: Path | None = None,
) -> CodexAuth:
    """Use one private profile for readiness and every attempt, including in the bundled worker."""
    from . import codex_sub, shoal

    if auth_file is not None:
        return codex_sub.read_auth(auth_file)
    explicit_home = active.get("SYNTH_NOTEBOOK_HOST_HOME") or active.get("HOME")
    if home is None and explicit_home and (
        not explicit_home.startswith("/") or "\x00" in explicit_home or not Path(explicit_home).is_dir()
    ):
        raise shoal.ShoalError("codex_auth_invalid")
    base_home = _effective_home(active, home)
    xdg = active.get("XDG_CONFIG_HOME")
    if xdg and (not xdg.startswith("/") or "\x00" in xdg):
        raise shoal.ShoalError("codex_auth_invalid")
    root = (Path(xdg) if xdg else base_home / ".config") / "synth-code"
    managed = root / "chatgpt/auth.json"
    external = base_home / ".codex/auth.json"
    # The bundled notebook does not ship auth_session. Read its private choice contract.
    choice, error = _read_private_json(root / "chatgpt-profile.json")
    if choice is not None and "disconnected" in choice:
        if choice.get("disconnected") is True:
            raise shoal.ShoalError("codex_auth_missing")
        raise shoal.ShoalError("codex_auth_invalid")
    if error == "invalid":
        raise shoal.ShoalError("codex_auth_invalid")
    if codex_home := active.get("CODEX_HOME"):
        if not codex_home.startswith("/") or "\x00" in codex_home:
            raise shoal.ShoalError("codex_auth_invalid")
        return codex_sub.read_auth(Path(codex_home) / "auth.json")
    if error == "missing":
        target = managed if os.path.lexists(managed) else external
    elif choice is not None and choice.get("choice") == "sign_in_synth_profile":
        target = managed
    elif choice is not None and choice.get("choice") == "use_external_codex":
        target = external
    else:
        raise shoal.ShoalError("codex_auth_invalid")
    return codex_sub.read_auth(target)


def codex_binding(project_id: str) -> str:
    """Return an owner-local commitment without recording account IDs, paths or bearer tokens."""
    from . import codex_sub, shoal

    try:
        auth = _notebook_codex_auth(os.environ)
    except shoal.ShoalError as exc:
        raise _map_remote_error(ProviderKind.CODEX, exc) from exc
    return codex_sub.account_fingerprint(hashlib.sha256(project_id.encode()).hexdigest(), auth)


def probe_codex_passive(*, env: Mapping[str, str] | None = None, home: Path | None = None, auth_file: Path | None = None, offline: bool = False) -> ProviderStatus:
    """Read-only check of local Codex auth file (ZERO network calls, ZERO token leakage)."""
    active, models = (os.environ if env is None else env), codex_models()
    if is_offline(active, offline=offline):
        return ProviderStatus(ProviderKind.CODEX, ProviderReadiness.OFFLINE, models, CODEX_DEFAULT_MODEL, error_code=ProviderErrorCode.REMOTE_OFFLINE_REFUSED.value)
    from . import shoal

    try:
        auth = _notebook_codex_auth(active, home, auth_file)
    except shoal.ShoalError as exc:
        state = ProviderReadiness.INVALID if exc.code == "codex_auth_invalid" else ProviderReadiness.SIGN_IN
        code = ProviderErrorCode.CODEX_UNAUTHENTICATED.value if exc.code == "codex_auth_missing" else exc.code
        return ProviderStatus(ProviderKind.CODEX, state, models, CODEX_DEFAULT_MODEL, error_code=code)
    return ProviderStatus(ProviderKind.CODEX, ProviderReadiness.READY, models, CODEX_DEFAULT_MODEL,
                          plan=auth.plan or "ChatGPT subscription")


def probe_inkling_passive(*, env: Mapping[str, str] | None = None, home: Path | None = None, credentials_file: Path | None = None, offline: bool = False, now: float | None = None) -> ProviderStatus:
    """Read-only check of local Synth/Shoal session state (ZERO network calls, ZERO token leakage)."""
    active = provider_environment(os.environ if env is None else env)
    current_now = time.time() if now is None else now
    base_models = inkling_models()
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
                meta = json.loads(cid[len(_SHOAL_MARKER) :])
            except ValueError:
                return ProviderStatus(
                    ProviderKind.INKLING,
                    ProviderReadiness.INVALID,
                    base_models,
                    INKLING_DEFAULT_MODEL,
                    error_code=ProviderErrorCode.INKLING_UNAUTHENTICATED.value,
                )
            if not isinstance(meta, Mapping):
                return ProviderStatus(
                    ProviderKind.INKLING,
                    ProviderReadiness.INVALID,
                    base_models,
                    INKLING_DEFAULT_MODEL,
                    error_code=ProviderErrorCode.INKLING_UNAUTHENTICATED.value,
                )
            if isinstance(meta.get("eligible_model_ids"), list):
                extra.extend(m for m in meta["eligible_model_ids"] if isinstance(m, str))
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


def validate_provider_fields(model_provider: str | None, model_runtime: str | None, model_url: str | None, model_name: str | None, *, owner: Path | None = None) -> tuple[str | None, str | None, str | None, str | None]:
    """Strictly validate persisted provider + loopback fields for ``toolchains.json``."""
    if model_provider is None:
        return (None, *local_runtime.validate_stored_fields(model_runtime, model_url, model_name))
    if not isinstance(model_provider, str) or not model_provider.strip():
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, "provider must be non-empty string")
    raw = model_provider.strip().lower()
    if raw in _LOOPBACK_ALIASES:
        return (ProviderKind.LOCAL_LOOPBACK.value, *local_runtime.validate_stored_fields(raw, model_url, model_name))
    clean_model: str | None = None
    if model_name not in (None, ""):
        if not isinstance(model_name, str) or not model_name.strip() or len(model_name) > 256 or "\x00" in model_name:
            raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, "invalid model name")
        clean_model = model_name.strip()
    try:
        kind = ProviderKind(raw)
    except ValueError as exc:
        if owner is not None:
            from . import notebook_provider_registry as preg
            try:
                prof = preg.get_provider(owner, raw)
                return prof.id, None, None, clean_model or prof.default_model
            except preg.ProviderRegistryError as reg_exc:
                if reg_exc.code != "provider_not_found":
                    raise ModelProviderError(
                        ProviderErrorCode.INVALID_PROVIDER,
                        f"provider registry error ({reg_exc.code}): {reg_exc.detail or raw}",
                    ) from reg_exc
        raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {model_provider!r}") from exc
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
    custom_dicts: dict[str, dict[str, Any]] = {}
    if owner is not None:
        from . import notebook_provider_registry as preg
        try:
            custom_dicts = {row["provider"]: row for row in preg.provider_rows(owner, env=active, home=home, offline=off)}
        except preg.ProviderRegistryError as exc:
            raise ModelProviderError(
                ProviderErrorCode.UNAVAILABLE,
                f"provider registry error ({exc.code}): {exc.detail}",
            ) from exc
    chosen_p, chosen_m, source = None, (model_name or (active.get("SYNTH_NOTEBOOK_MODEL_NAME") or "").strip() or None), "auto"
    if provider is not None:
        raw_p = provider.strip().lower()
        chosen_p = "local_loopback" if raw_p in _LOOPBACK_ALIASES else raw_p
        if chosen_p not in statuses and chosen_p not in custom_dicts:
            raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {provider!r}")
        source = "request"
    elif (env_p := (active.get("SYNTH_NOTEBOOK_PROVIDER") or "").strip().lower()):
        if env_p not in statuses and env_p not in custom_dicts:
            raise ModelProviderError(ProviderErrorCode.INVALID_PROVIDER, f"unknown provider {env_p!r}")
        chosen_p, source = env_p, "env"
    elif ("SYNTH_NOTEBOOK_MODEL_RUNTIME" in active or "SYNTH_NOTEBOOK_MODEL_URL" in active) and eff_rt.kind != local_runtime.LocalRuntimeKind.BUNDLED:
        chosen_p, source = "local_loopback", "env"
    elif s_prov in statuses or s_prov in custom_dicts:
        chosen_p, chosen_m, source = s_prov, (chosen_m or s_name), "owner_config"
    elif eff_rt.kind != local_runtime.LocalRuntimeKind.BUNDLED:
        chosen_p, chosen_m, source = "local_loopback", (chosen_m or eff_rt.model_name), "owner_config"
    chosen_p = chosen_p or next((k.value for k in DEFAULT_PROVIDER_ORDER if statuses[k.value].available), "codex")
    all_providers = {**{k: v.to_dict() for k, v in statuses.items()}, **custom_dicts}
    order = [k.value for k in DEFAULT_PROVIDER_ORDER] + sorted(custom_dicts)
    if chosen_p in custom_dicts:
        cst = custom_dicts[chosen_p]
        eff_m = chosen_m or cst.get("default_model") or chosen_p
        return {
            "available": bool(cst["available"]), "provider": chosen_p, "selected_provider": chosen_p,
            "model": eff_m, "selected_model": eff_m, "name": eff_m, "destination": cst["destination"],
            "identity": _provider_identity(chosen_p, eff_m, cst["destination"], cst.get("base_url")),
            "network": bool(cst["network"]), "offline": off, "status": "Available" if cst["available"] else cst["status_label"],
            "readiness": cst["readiness"], "source": source, "runtime": cst["wire_pattern"],
            "base_url": cst.get("base_url"), "supports_streaming": bool(cst["supports_streaming"]),
            "supports_live_steering": False, "supports_tools": bool(cst["supports_tools"]),
            "loopback_only": not cst["network"], "error": cst.get("error"),
            "providers": all_providers, "provider_order": order,
        }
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
        "providers": all_providers, "provider_order": order,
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


def has_account(owner: Path | None = None) -> bool:
    """Whether an account is signed in or connected here, offline too. Reads files only.

    The app's own Python has no `core_accounts`, whose rule this is.
    """
    from .notebook_agent_keys import any_connected

    env = {name: value for name, value in os.environ.items() if name != "SYNTH_CODE_OFFLINE"}
    probes = (probe_codex_passive(env=env), probe_inkling_passive(env=env))
    return any_connected(owner) or any(found.readiness is ProviderReadiness.READY for found in probes)


def is_custom(owner: Path, provider: str) -> bool:
    """Whether the owner added this provider. Words go to it only under the outbound gate."""
    from . import notebook_provider_registry as registry

    return provider not in {*ProviderKind, *local_runtime.LocalRuntimeKind} and registry.is_configured(owner, provider)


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
        (("codex_auth_changed",), ProviderErrorCode.CODEX_UNAUTHENTICATED, "Codex session changed"),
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
    if getattr(exc, "code", None) == SECRETS_UNCHECKED:
        return ModelProviderError(SECRETS_UNCHECKED, exc.detail)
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
        "input_tokens": usage["input_tokens"] if type(usage.get("input_tokens")) is int and usage["input_tokens"] >= 0 else None,
        "output_tokens": usage["output_tokens"] if type(usage.get("output_tokens")) is int and usage["output_tokens"] >= 0 else None,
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


def _run_remote_step(*, provider: ProviderKind, model_id: str, messages: Sequence[Mapping[str, Any]], check: Callable[[], None] | None, cancel_event: threading.Event | None, timeout_seconds: float, env: Mapping[str, str], offline: bool, step_executor: Callable[[dict[str, Any], Callable[[object], None], Callable[[], bool]], Mapping[str, Any]], tools: Sequence[Mapping[str, Any]] = (), conversation: str | None = None, step_index: int = 0, reasoning_effort: str | None = None) -> Iterator[dict[str, Any]]:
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
    if provider is ProviderKind.CODEX:
        from . import codex_sub

        step["service_tier"] = "default"
        if reasoning_effort is not None:
            if reasoning_effort not in codex_sub.model_spec(model_id).efforts:
                raise ModelProviderError(ProviderErrorCode.INVALID_MODEL, "unsupported Codex reasoning effort")
            step["effort"] = reasoning_effort
        elif model_id == CODEX_DEFAULT_MODEL:
            step["effort"] = codex_sub.model_spec(model_id).default_effort
    ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()
    aborted, started, deadline = threading.Event(), time.monotonic(), time.monotonic() + float(timeout_seconds)

    def on_event(ev: object) -> None:
        if aborted.is_set() or (cancel_event is not None and cancel_event.is_set()):
            aborted.set()
            raise _AbortStream()
        if isinstance(ev, Mapping) and ev.get("type") == "response.output_text.delta" and isinstance((d := ev.get("delta")), str) and d:
            ev_q.put(("delta", d))
        elif isinstance(ev, Mapping) and ev.get("type") == shoal.SECRETS_REMOVED_EVENT:
            ev_q.put(("removed", ev["count"]))

    def has_custody() -> bool:
        cancelled = cancel_event is not None and cancel_event.is_set()
        return not aborted.is_set() and not cancelled and time.monotonic() < deadline

    def worker() -> None:
        try:
            ev_q.put(("done", step_executor(step, on_event, has_custody)))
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
            yield {"event": "delta", "request_id": req_id, "delta": payload, "output_tokens": None, "provider": provider.value, "model": model_id}
        elif tag == "removed":
            yield {"event": SECRETS_REMOVED, "count": payload}
        elif tag == "cancelled":
            if time.monotonic() >= deadline and not (cancel_event and cancel_event.is_set()):
                raise ModelProviderError(ProviderErrorCode.TIMEOUT, f"{provider.value} timed out")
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
    active = provider_environment(active)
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
        except ValueError as exc:
            raise ModelProviderError(
                ProviderErrorCode.INKLING_UNAUTHENTICATED, "corrupt Shoal client metadata"
            ) from exc
        if not isinstance(meta, Mapping):
            raise ModelProviderError(
                ProviderErrorCode.INKLING_UNAUTHENTICATED, "corrupt Shoal client metadata"
            )
        if isinstance(meta.get("binding"), Mapping) and _nonempty(meta["binding"].get("org_id")):
            org = str(meta["binding"]["org_id"]).strip()
    return _SHOAL_ORIGIN, str(shoal_rec["access_token"]).strip(), org


def _default_remote_exec(kind: ProviderKind, override: Callable[..., Mapping[str, Any]] | None, active: Mapping[str, str], binding: str | None) -> Callable[[dict[str, Any], Callable[[object], None], Callable[[], bool]], Mapping[str, Any]]:
    def _run(step: dict[str, Any], on_ev: Callable[[object], None], custody: Callable[[], bool]) -> Mapping[str, Any]:
        if kind is ProviderKind.CODEX:
            if override is not None:
                return override(step, on_event=on_ev)
            from . import codex_sub

            def resolve_auth() -> codex_sub.CodexAuth:
                auth = _notebook_codex_auth(active)
                if binding is not None and codex_sub.account_fingerprint(binding.partition(".")[0], auth) != binding:
                    raise ModelProviderError(ProviderErrorCode.CODEX_UNAUTHENTICATED, "Codex account changed")
                if not custody():
                    raise _AbortStream()
                return auth

            return codex_sub.infer_step(step, on_event=on_ev, resolve_auth=resolve_auth)
        if override is not None:
            return override(step, on_event=on_ev, has_custody=custody)
        from . import shoal

        try:
            return shoal.infer_step(step, on_event=on_ev, has_custody=custody)
        except ModuleNotFoundError:
            origin, token, org = _resolve_inkling_stdlib_endpoint(active)
            return shoal.request_step(step, origin=origin, token=token, organization=org, fixture=None, opener=shoal.opener(), on_event=on_ev, has_custody=custody)
    return _run


def _owner_folder(owner: Path | None, active: Mapping[str, str]) -> Path | None:
    return owner or (Path(named).resolve() if (named := (active.get("SYNTH_NOTEBOOK_STATE") or "").strip()) else None)


def _keep_lines_here(project: Path) -> None:
    """Learn what stays on this Mac. A file that cannot be read may say so of any line, so nothing leaves then."""
    try:
        keep_here(private_lines(project))
    except ProjectFileRefused as refused:
        raise ModelProviderError(refused.code.value, f"{refused}, so nothing was sent") from refused


def stream_provider_generate(messages: Sequence[Mapping[str, Any]], *, project: Path, provider: str, model_id: str | None = None, env: Mapping[str, str] | None = None, offline: bool = False, owner: Path | None = None, runtime_config: local_runtime.LocalRuntimeConfig | None = None, steer_queue: Any = None, **options: Any) -> Iterator[dict[str, Any]]:
    """Execute one streaming model step with the text of PROJECT, if its rule lets this model get it."""
    from .notebook_model_access import admit_request, note_removed

    active = os.environ if env is None else env
    if provider.strip().lower() in _TOOL_PROVIDERS and is_offline(active, offline=offline):
        raise ModelProviderError(ProviderErrorCode.REMOTE_OFFLINE_REFUSED, f"{provider} blocked while offline")
    local = provider.strip().lower() == ProviderKind.LOCAL_LOOPBACK
    runtime = runtime_config or (local_runtime.config_from_env(active) if local else None)
    model = model_id or (runtime.model_name if runtime is not None else None)
    route = admit_request(project, _owner_folder(owner, active), provider, model)
    if route is not None:
        _keep_lines_here(project)
    if local and route is not None:
        steer_queue = None  # Each later message is another request to a company, and passes this check as its own turn.
    for event in stream_admitted(messages, provider=provider, model_id=model_id, env=env, offline=offline, owner=owner, runtime_config=runtime, steer_queue=steer_queue, **options):
        if event["event"] == SECRETS_REMOVED and route is not None:
            note_removed(project, route, event["count"])
        yield event


def stream_admitted(messages: Sequence[Mapping[str, Any]], *, provider: str, model_id: str | None = None, limit: int = 256, check: Callable[[], None] | None = None, cancel_event: threading.Event | None = None, steer_queue: Any = None, timeout_seconds: float = TURN_TIMEOUT_SECONDS, env: Mapping[str, str] | None = None, offline: bool = False, owner: Path | None = None, runtime_config: local_runtime.LocalRuntimeConfig | None = None, codex_executor: Callable[..., Mapping[str, Any]] | None = None, shoal_executor: Callable[..., Mapping[str, Any]] | None = None, tools: Sequence[Mapping[str, Any]] = (), conversation: str | None = None, step_index: int = 0, approval_id: str | None = None, reasoning_effort: str | None = None, expected_codex_binding: str | None = None) -> Iterator[dict[str, Any]]:
    """Send a step that `stream_provider_generate` let through. Only it and the worker that it starts may call this."""
    active = os.environ if env is None else env
    raw_provider = provider.strip().lower()
    if raw_provider not in {k.value for k in ProviderKind}:
        resolved_owner = _owner_folder(owner, active)
        if resolved_owner is not None:
            if transport.is_offline_process():
                from . import notebook_provider_worker as provider_worker

                yield from provider_worker.stream_provider_subprocess(provider=raw_provider, model_id=model_id, messages=messages, limit=limit, timeout_seconds=timeout_seconds, check=check, cancel_event=cancel_event, env=active, offline=offline, owner=resolved_owner, approval_id=approval_id)
                return
            from . import notebook_provider_transport as custom_transport

            yield from custom_transport.stream_custom_provider(resolved_owner, raw_provider, messages, approval_id=approval_id, model_id=model_id, limit=limit, check=check, cancel_event=cancel_event, timeout_seconds=timeout_seconds, env=active, offline=offline, reasoning_effort=reasoning_effort)
            return
    try:
        kind = ProviderKind(raw_provider)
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

            yield from provider_worker.stream_provider_subprocess(provider=kind.value, model_id=chosen, messages=messages, limit=limit, timeout_seconds=timeout_seconds, check=check, cancel_event=cancel_event, env=active, offline=offline, tools=tools, conversation=conversation, step_index=step_index, reasoning_effort=reasoning_effort, expected_codex_binding=expected_codex_binding)
            return
        yield from _run_remote_step(provider=kind, model_id=chosen, messages=messages, check=check, cancel_event=cancel_event, timeout_seconds=timeout_seconds, env=active, offline=offline, step_executor=_default_remote_exec(kind, override, active, expected_codex_binding), tools=tools, conversation=conversation, step_index=step_index, reasoning_effort=reasoning_effort)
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
    messages: RunningMessages | None = None, approval_id: str | None = None, timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Dispatch ``model.generate`` with provider/model/offline when supported by ``model_mod``."""
    sig = inspect.signature(model_mod.generate)
    kwargs: dict[str, Any] = {"identity": plan["model"]["identity"], "limit": plan["limit"], "check": check}
    if "provider" in sig.parameters and isinstance(plan.get("provider"), str) and plan["provider"] not in {"", *local_runtime.LocalRuntimeKind}:
        kwargs["provider"] = plan["provider"]
    if "model_name" in sig.parameters and isinstance(plan.get("model_id"), str):
        kwargs["model_name"] = plan["model_id"]
    if "offline" in sig.parameters:
        kwargs["offline"] = bool(plan.get("offline", False))
    if timeout_seconds is not None:
        kwargs["timeout_seconds"] = timeout_seconds
    if "expected_codex_binding" in plan:
        kwargs["expected_codex_binding"] = plan["expected_codex_binding"]
        kwargs["reasoning_effort"] = plan["effort"]
    if approval_id is not None:
        kwargs["approval_id"] = approval_id
    if messages is not None:
        kwargs |= {"steer_queue": messages, "on_steered": messages.joined}
    return model_mod.generate(owner, project_root, plan["messages"], **kwargs)
