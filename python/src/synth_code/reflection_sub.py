"""First-class Reflection AI OpenAI-compatible step provider for Agents Core and side agents.

Reads the owner's Reflection API key from Synth Code's private notebook provider registry
(`providers.json`), persistent `~/.synth-code/` registry/provider-secrets, or `$REFLECTION_API_KEY`.
Read-only; never scrapes ambient `.env` files, copies secrets, or prints credentials.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from . import morph_sub, shoal
from .model_routes import provider_routes

__all__ = [
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "EFFORTS",
    "MODELS",
    "MODEL_CATALOG",
    "PROVIDER_ID",
    "REFLECTION_ORIGIN",
    "ModelSpec",
    "ReflectionAuth",
    "infer_step",
    "is_connected",
    "read_auth",
    "request_step",
]

PROVIDER_ID = "reflection-subscription"
REFLECTION_ORIGIN = "https://api.reflection.ai/openai/v1"
DEFAULT_MODEL = "Beam-501B-A23B"
DEFAULT_EFFORT = "medium"
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_MIN_REASONING_TOKENS = 4096


@dataclass(frozen=True, slots=True)
class ModelSpec:
    model: str
    max_output_tokens: int = 131_072
    efforts: tuple[str, ...] = EFFORTS
    default_effort: str = DEFAULT_EFFORT


@dataclass(frozen=True, slots=True)
class ReflectionAuth:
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


def _read_global_auth(gdir: Path) -> ReflectionAuth | None:
    base_url = REFLECTION_ORIGIN
    if (gdir / "providers.json").is_file():
        try:
            from . import notebook_provider_registry as reg

            profile = reg.get_provider(gdir, "reflection")
            base_url = morph_sub._validate_base_url(
                profile.base_url, default=REFLECTION_ORIGIN, error_code="reflection_base_url_invalid"
            )
            secret, matched, _ = reg.resolve_provider_secret(gdir, profile, env={})
            if secret:
                return ReflectionAuth(
                    api_key=secret,
                    base_url=base_url,
                    source=matched or "global:providers.json",
                )
        except shoal.ShoalError:
            raise
        except (ImportError, OSError, ValueError, KeyError):
            pass
    for name in ("reflection.key", "reflection.secret"):
        if (secret := morph_sub._read_private_secret(gdir / "provider-secrets" / name)):
            return ReflectionAuth(api_key=secret, base_url=base_url, source=f"global:{name}")
    return None


def read_auth(*, owner: Path | None = None) -> ReflectionAuth:
    """Resolve the owner's Reflection API key and base URL from local private config (read-only)."""
    own = owner or morph_sub._default_owner_dir()
    gdir = morph_sub._global_dir()
    allow_global = morph_sub._global_allowed(own, gdir)

    # 1. Synth Code notebook provider registry (`providers.json`)
    if own.is_dir():
        try:
            from . import notebook_provider_registry as reg

            profile = reg.get_provider(own, "reflection")
            secret, matched, _ = reg.resolve_provider_secret(own, profile)
            if secret:
                base_url = morph_sub._validate_base_url(
                    profile.base_url, default=REFLECTION_ORIGIN, error_code="reflection_base_url_invalid"
                )
                return ReflectionAuth(
                    api_key=secret,
                    base_url=base_url,
                    source=matched or "providers.json",
                )
        except shoal.ShoalError:
            raise
        except (ImportError, OSError, ValueError, KeyError):
            pass

    # 2. Persistent ~/.synth-code/providers.json
    if allow_global:
        global_auth = _read_global_auth(gdir)
        if global_auth is not None:
            return global_auth

    # 3. Direct environment variable
    env_key = (os.environ.get("REFLECTION_API_KEY") or "").strip()
    if env_key:
        base = morph_sub._validate_base_url(
            os.environ.get("REFLECTION_BASE_URL"), default=REFLECTION_ORIGIN, error_code="reflection_base_url_invalid"
        )
        return ReflectionAuth(api_key=env_key, base_url=base, source="env:REFLECTION_API_KEY")

    raise shoal.ShoalError("reflection_auth_missing")


def is_connected(*, owner: Path | None = None) -> bool:
    """Return True when a Reflection API key is discoverable locally."""
    try:
        read_auth(owner=owner)
        return True
    except shoal.ShoalError:
        return False


def _chat_body(step: Mapping[str, object], *, stream: bool = True) -> dict[str, object]:
    if step.get("provider") != PROVIDER_ID:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, f"provider is not {PROVIDER_ID}")
    model = str(step.get("model") or DEFAULT_MODEL)
    if not model.isprintable():
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "model is not a model id")
    v3 = shoal.step_body({**step, "provider": shoal.STEP_MODEL}, stream=stream, effort=None, pictures=False)
    messages = morph_sub._translate_messages(str(v3.get("instructions") or ""), list(v3.get("input") or ()))
    requested_max = v3.get("max_output_tokens")
    max_tokens = int(requested_max) if type(requested_max) is int and requested_max > 0 else 32_768
    effort = step.get("effort")
    if isinstance(effort, str) and effort in EFFORTS:
        max_tokens = max(max_tokens, _MIN_REASONING_TOKENS)
    body: dict[str, object] = {
        "model": model,
        "messages": messages,
        "max_tokens": min(max_tokens, 131_072),
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    if isinstance(effort, str) and effort in EFFORTS:
        body["reasoning_effort"] = effort
    tools = morph_sub._translate_tools(v3.get("tools"))
    if tools:
        body["tools"] = tools
    return body


def request_step(
    step: Mapping[str, object],
    *,
    auth: ReflectionAuth,
    opener=None,
    on_event=None,
    fixture: bool = False,
    sleep=morph_sub._default_sleep,
) -> dict[str, object]:
    """Execute one stateless v3 step against Reflection's OpenAI-compatible Chat Completions API."""
    safe_base = morph_sub._validate_base_url(
        auth.base_url, default=REFLECTION_ORIGIN, error_code="reflection_base_url_invalid"
    )
    stream = (not fixture) and (step.get("stream") is not False)
    body = _chat_body(step, stream=stream)
    return morph_sub._execute_chat_step_with_recovery(
        provider_id=PROVIDER_ID,
        step=step,
        body=body,
        auth=morph_sub.MorphAuth(api_key=auth.api_key, base_url=safe_base, source=auth.source),
        allowed_efforts=EFFORTS,
        opener=opener,
        on_event=on_event,
        fixture=fixture,
        sleep=sleep,
    )


def infer_step(step: Mapping[str, object], *, on_event=None) -> dict[str, object]:
    """Resolve local Reflection credentials and execute one stateless step."""
    from .provider_fault import Code, ProviderFault, exception_fault

    try:
        auth = read_auth()
    except shoal.ShoalError as err:
        fault = exception_fault(err)
        if fault.code is Code.SIGNED_OUT:
            raise ProviderFault(fault) from err
        raise
    return request_step(step, auth=auth, on_event=on_event)
