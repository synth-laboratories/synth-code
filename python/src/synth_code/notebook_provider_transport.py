"""Generic wire-pattern transport and Studio RPC for configured Notebook providers.

Executes OpenAI Chat Completions, OpenAI Responses, and Anthropic Messages
providers using only Python's standard library (zero external dependencies)
with strict secret redaction and offline enforcement.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlsplit
from uuid import uuid4

from . import notebook_outbound_gate as outbound_gate
from . import notebook_provider_registry as registry
from . import notebook_transport as nb_transport
from .agent_labels import SIGN_IN_REQUIRED
from .limits import LIMITS
from .notebook_key_folders import key_places, shown
from .notebook_project import NotebookProject
from .notebook_provider_registry import (
    AuthPattern,
    ProviderProfile,
    ProviderRegistryError,
    SecretSourceKind,
    WirePattern,
)
from .outgoing import SECRETS_REMOVED, StripFailed, strip
from .secret_fields import field_secrets
from .shoal import tls_context
from .versioning import HOST_RELEASE

__all__ = (
    "handle",
    "hidden_anyway",
    "stream_custom_provider",
    "test_for_the_person",
    "test_provider_connection",
)

_MAX_RESPONSE_BYTES = LIMITS.notebook_provider_response_bytes_max
_OFFLINE_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _leaves(owner: Path | None, profile: registry.ProviderProfile, model: str) -> bool:
    """Whether a request to MODEL may leave this Mac, also through a program on it."""
    from .notebook_local_answer import needs_account

    return not registry.is_loopback_url(profile.base_url) or needs_account(owner, profile.id, model)


def hidden_anyway(
    owner: Path, provider: str, model: str, messages: Sequence[Mapping[str, Any]], keep: frozenset[str],
) -> list[dict[str, str]]:
    """The words in MESSAGES that the person keeps by the ids in KEEP and that still stay out of the request."""
    if not _leaves(owner, registry.get_provider(owner, provider), model):
        return []
    hidden = {}
    for message in messages:
        kept = {item.id: item for item in field_secrets(message["content"]) if item.id in keep}
        if not kept:
            continue
        try:
            sent = json.loads(strip(json.dumps(message["content"]).encode()).body)
        except StripFailed as failed:
            raise ProviderRegistryError(failed.code, str(failed)) from failed
        hidden |= {key: {"name": item.name, "text": item.text} for key, item in kept.items() if item.text not in sent}
    return list(hidden.values())


def _is_offline(env: Mapping[str, str], offline: bool) -> bool:
    return offline or (env.get("SYNTH_CODE_OFFLINE") or "").strip().lower() in _OFFLINE_TRUTHY


class _NoRedirect(url_request.HTTPRedirectHandler):
    """The key and the words go to the address that the owner entered, and to no other."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _direct_opener(profile: ProviderProfile) -> url_request.OpenerDirector:
    # A proxy would read the key of a server on this Mac.
    proxies = (url_request.ProxyHandler({}),) if registry.is_loopback_url(profile.base_url) else ()
    return url_request.build_opener(*proxies, _NoRedirect(), url_request.HTTPSHandler(context=tls_context()))


def _refuse_link_local(profile: ProviderProfile) -> None:
    """A name can lead to an address that the owner could not enter."""
    parts = urlsplit(profile.base_url)
    try:
        found = socket.getaddrinfo(parts.hostname, parts.port or parts.scheme, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProviderRegistryError("provider_unavailable", f"{parts.hostname}: {exc}") from exc
    if any(registry.is_link_local(str(place[4][0])) for place in found):
        raise ProviderRegistryError("invalid_base_url", f"{parts.hostname} leads to a link-local address")


def _enabled_provider(owner: Path, provider_id: str) -> ProviderProfile:
    profile = registry.get_provider(owner, provider_id)
    if not profile.enabled:
        raise ProviderRegistryError("provider_disabled", profile.id)
    return profile


def _redact(text: str, secret: str | None) -> str:
    if secret and len(secret) >= 6:
        return text.replace(secret, "[redacted]")
    return text


def _build_headers(profile: ProviderProfile, secret: str | None) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"synth-code/{HOST_RELEASE}",
        **dict(profile.extra_headers),
    }
    if profile.auth_pattern in (AuthPattern.BEARER_API_KEY, AuthPattern.OAUTH_TOKEN_FILE) and secret:
        headers[profile.auth_header] = f"Bearer {secret}"
    elif profile.auth_pattern is AuthPattern.HEADER_API_KEY and secret:
        headers[profile.auth_header] = secret
    return headers


def _extract_models(payload: Any) -> list[str]:
    if not isinstance(payload, Mapping):
        return []
    rows = payload.get("data") if isinstance(payload.get("data"), list) else payload.get("models")
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for item in rows:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, Mapping):
            mid = item.get("id") or item.get("name")
            if isinstance(mid, str) and mid.strip():
                out.append(mid.strip())
    return list(dict.fromkeys(out))[:LIMITS.notebook_provider_models_listed_max]


def test_provider_connection(
    owner: Path,
    provider_id: str,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    project: Path | None = None,
    offline: bool = False,
    timeout_seconds: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Live `/models` auth & reachability check for a configured provider (explicit opt-in only)."""
    active = os.environ if env is None else env
    profile = _enabled_provider(owner, provider_id)
    probe = registry.probe_provider_passive(owner, profile, env=active, home=home, offline=offline)
    if _is_offline(active, offline) and probe["network"]:
        raise ProviderRegistryError("remote_provider_offline_refused", "offline mode blocks remote test")
    if probe["network"]:
        from . import company_blocks, project_rules

        effective_home = home or (Path(active["HOME"]).expanduser() if "HOME" in active else None)
        companies = company_blocks.companies_at(profile.base_url)
        try:
            blocked_reason = company_blocks.reason(companies, home=effective_home, environ=active)
        except company_blocks.BlocksUnreadable as exc:
            raise ProviderRegistryError("company_blocked", str(exc)) from exc
        if blocked_reason is not None:
            raise ProviderRegistryError("company_blocked", blocked_reason)
        if project is not None:
            try:
                rules = project_rules.rules_of(project, home=effective_home, environ=active)
            except project_rules.RulesUnreadable as exc:
                raise ProviderRegistryError("company_stopped", str(exc)) from exc
            if rules.label is project_rules.Label.SECRET:
                raise ProviderRegistryError("company_stopped", "This project is set to local only")
            for company_id, company_name in companies:
                if company_id in rules.stopped:
                    raise ProviderRegistryError(
                        "company_stopped", f"You stopped {company_name} in this project with /security"
                    )
    secret, matched, err = registry.resolve_provider_secret(owner, profile, env=active, home=home)
    if err == registry.KEY_NOT_CONFIRMED:
        return {"ok": False, "provider": profile.id, "matched_source": None, "status_code": 0, "discovered_models": [],
                "latency_ms": 0, "error": f"Key not confirmed for {urlsplit(profile.base_url).hostname}"}
    if secret is None:
        raise ProviderRegistryError(err or "missing_credential", f"credential unavailable for {profile.id}")
    if opener is None and nb_transport.is_offline_process() and probe["network"]:
        from . import notebook_provider_worker as provider_worker

        return provider_worker.test_custom_provider_subprocess(owner, profile.id, timeout_seconds=timeout_seconds, env=active)
    if opener is None:
        _refuse_link_local(profile)
    url = profile.base_url + profile.models_path
    req = url_request.Request(url, headers=_build_headers(profile, secret), method="GET")
    started = time.monotonic()
    do_open = opener or _direct_opener(profile).open
    try:
        with do_open(req, timeout=timeout_seconds) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            status_code = int(getattr(resp, "status", 200))
    except url_error.HTTPError as exc:
        body = ""
        with contextlib.suppress(OSError, ValueError):
            body = exc.read(4096).decode("utf-8", errors="replace")
        return {
            "ok": False, "provider": profile.id, "matched_source": matched,
            "status_code": int(exc.code), "discovered_models": [],
            "latency_ms": round((time.monotonic() - started) * 1000),
            "error": _redact(f"http_{exc.code}: {body}".strip(), secret)[:LIMITS.notebook_provider_error_chars_max],
        }
    except OSError as exc:
        return {
            "ok": False, "provider": profile.id, "matched_source": matched,
            "status_code": 0, "discovered_models": [],
            "latency_ms": round((time.monotonic() - started) * 1000),
            "error": _redact(str(exc), secret),
        }
    discovered: list[str] = []
    try:
        discovered = _extract_models(json.loads(raw.decode("utf-8", errors="replace")))
    except ValueError:
        pass
    return {
        "ok": 200 <= status_code < 300,
        "provider": profile.id,
        "matched_source": matched,
        "status_code": status_code,
        "discovered_models": discovered,
        "latency_ms": round((time.monotonic() - started) * 1000),
        "error": None,
    }


def test_for_the_person(
    owner: Path, provider_id: str, *, offline: bool = False, project: Path | None = None
) -> dict[str, Any]:
    """The Test button and command. They send a key, so they need the account that a turn needs."""
    from . import notebook_model_providers as model_providers

    if not model_providers.has_account():
        raise ProviderRegistryError(SIGN_IN_REQUIRED, "sign in first")
    return test_provider_connection(owner, provider_id, offline=offline, project=project)


def _normalize_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip()
        content = str(msg.get("content") or "")
        out.append({"role": role, "content": content})
    return out


def _build_request_body(
    profile: ProviderProfile,
    model_id: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    limit: int,
    reasoning_effort: str | None,
) -> dict[str, Any]:
    norm = _normalize_messages(messages)
    if profile.wire_pattern is WirePattern.OPENAI_CHAT:
        body: dict[str, Any] = {"model": model_id, "messages": norm, "max_tokens": max(1, int(limit)), "stream": False}
        if reasoning_effort and (not profile.effort_levels or reasoning_effort in profile.effort_levels):
            body["reasoning_effort"] = reasoning_effort
        return body
    if profile.wire_pattern is WirePattern.OPENAI_RESPONSES:
        body = {"model": model_id, "input": norm, "max_output_tokens": max(1, int(limit)), "stream": False}
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        return body
    system_parts = [m["content"] for m in norm if m["role"] == "system" and m["content"]]
    chat_msgs = [m for m in norm if m["role"] != "system"]
    body = {"model": model_id, "max_tokens": max(1, int(limit)), "messages": chat_msgs or [{"role": "user", "content": ""}]}
    if system_parts:
        body["system"] = "\n\n".join(system_parts)
    return body


def _extract_completion_text(wire: WirePattern, payload: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    usage = dict(payload.get("usage")) if isinstance(payload.get("usage"), Mapping) else {}
    if wire is WirePattern.OPENAI_CHAT:
        choices = payload.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
            msg = choices[0].get("message")
            if isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                return msg["content"], usage
    elif wire is WirePattern.OPENAI_RESPONSES:
        if isinstance(payload.get("output_text"), str):
            return payload["output_text"], usage
        parts: list[str] = []
        for item in payload.get("output") or ():
            if isinstance(item, Mapping):
                for content in item.get("content") or ():
                    if isinstance(content, Mapping) and isinstance(content.get("text"), str):
                        parts.append(content["text"])
        return "".join(parts), usage
    elif wire is WirePattern.ANTHROPIC_MESSAGES:
        parts = [
            str(block.get("text") or "")
            for block in (payload.get("content") or ())
            if isinstance(block, Mapping) and block.get("type") == "text"
        ]
        return "".join(parts), usage
    return "", usage


def stream_custom_provider(
    owner: Path,
    provider_id: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    approval_id: str | None,
    model_id: str | None = None,
    limit: int = 256,
    reasoning_effort: str | None = None,
    check: Callable[[], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout_seconds: float = 180.0,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    offline: bool = False,
    opener: Callable[..., Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Execute one model turn on a configured custom provider, yielding standard stream events.

    The words leave only under APPROVAL_ID, the owner's approval of exactly these messages, used once.
    """
    active = os.environ if env is None else env
    profile = _enabled_provider(owner, provider_id)
    probe = registry.probe_provider_passive(owner, profile, env=active, home=home, offline=offline)
    if _is_offline(active, offline) and probe["network"]:
        raise ProviderRegistryError("remote_provider_offline_refused", "remote provider blocked offline")
    secret, _, err = registry.resolve_provider_secret(owner, profile, env=active, home=home)
    if secret is None:
        raise ProviderRegistryError(err or "missing_credential", f"credential unavailable for {profile.id}")
    chosen_model = (model_id or profile.default_model or (profile.models[0] if profile.models else "")).strip()
    if not chosen_model:
        raise ProviderRegistryError("invalid_provider_model", f"no model configured for {profile.id}")

    req_id = uuid4().hex[:16]
    started = time.monotonic()
    if cancel_event is not None and cancel_event.is_set():
        yield {"event": "cancelled", "request_id": req_id, "provider": profile.id, "model": chosen_model, "answer": ""}
        return
    if check is not None:
        check()
    if opener is None:
        _refuse_link_local(profile)
    outbound_gate.enforce_outbound_approval(
        owner, outbound_gate.turn_payload(profile.id, chosen_model, messages), approval_id)

    body_bytes = json.dumps(
        _build_request_body(profile, chosen_model, messages, limit=limit, reasoning_effort=reasoning_effort),
        ensure_ascii=False,
    ).encode("utf-8")
    if _leaves(owner, profile, chosen_model):
        try:
            clean = strip(body_bytes)
        except StripFailed as failed:
            raise ProviderRegistryError(failed.code, str(failed)) from failed
        body_bytes = clean.body
        if clean.count:
            yield {"event": SECRETS_REMOVED, "count": clean.count}
    req = url_request.Request(
        profile.base_url + profile.chat_path,
        data=body_bytes,
        headers=_build_headers(profile, secret),
        method="POST",
    )
    do_open = opener or _direct_opener(profile).open
    try:
        with do_open(req, timeout=timeout_seconds) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    except url_error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(OSError, ValueError):
            detail = exc.read(4096).decode("utf-8", errors="replace")
        raise ProviderRegistryError("provider_inference_failed", _redact(f"http_{exc.code}: {detail}", secret)[:LIMITS.notebook_provider_error_chars_max]) from exc
    except OSError as exc:
        raise ProviderRegistryError("provider_unavailable", _redact(str(exc), secret)) from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderRegistryError("provider_step_malformed", "provider returned non-JSON body") from exc
    if not isinstance(payload, Mapping):
        raise ProviderRegistryError("provider_step_malformed", "provider returned non-object JSON")
    text, usage = _extract_completion_text(profile.wire_pattern, payload)
    reported_input = usage.get("prompt_tokens", usage.get("input_tokens"))
    reported_output = usage.get("completion_tokens", usage.get("output_tokens"))
    output_tokens = reported_output if type(reported_output) is int and reported_output >= 0 else None
    if text:
        yield {"event": "delta", "request_id": req_id, "delta": text, "output_tokens": output_tokens, "provider": profile.id, "model": chosen_model}
    yield {
        "event": "done",
        "request_id": req_id,
        "provider": profile.id,
        "model": chosen_model,
        "destination": probe["destination"],
        "network": probe["network"],
        "answer": text,
        "input_tokens": reported_input if type(reported_input) is int and reported_input >= 0 else None,
        "output_tokens": output_tokens,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }


def _key_state(owner: Path, provider_id: str) -> dict[str, object]:
    """What the key screen says about the key: its places, and whether agents may use it."""
    from . import notebook_agent_keys as agent_keys
    from .agent_accounts import Connection, by_key

    places = {"key_places": key_places(owner, provider_id)}
    account = by_key(provider_id)
    if account is None or account.connection is not Connection.API_KEY:
        return places
    use = agent_keys.agent_use(account, owner)
    found = {"key_found_in": agent_keys.found_in(account, owner)} if use is agent_keys.AgentUse.ELSEWHERE else {}
    return {**places, "agent_use": use.value, **found}


def _set_agent_use(owner: Path, provider_id: str, on: object) -> dict[str, object]:
    from . import notebook_agent_keys as agent_keys
    from .agent_accounts import Connection, by_key

    account = by_key(provider_id)
    if account is None or account.connection is not Connection.API_KEY:
        raise ProviderRegistryError("provider_not_for_agents", provider_id)
    ended = [] if on is True else agent_keys.granted_in(provider_id)
    try:
        use = agent_keys.connect(account, None, owner) if on is True else agent_keys.switch_off(account, owner)
    except agent_keys.AgentKeyRefused as refused:
        raise ProviderRegistryError(refused.code, account.label) from refused
    return {"agent_use": use.value, "ended": ended}


def handle(project: NotebookProject, owner: Path, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Studio RPC handler for ``providers/*``."""
    project_root = project.root if project is not None else None
    if not isinstance(params, dict):
        raise ProviderRegistryError("invalid_params", "params must be a dict")
    if action == "presets":
        return {
            "presets": registry.list_presets(),
            "wire_patterns": [w.value for w in WirePattern],
            "auth_patterns": [a.value for a in AuthPattern],
            "secret_sources": [s.value for s in SecretSourceKind],
        }
    if action == "list":
        offline = bool(params.get("offline", False))
        items = [row | _key_state(owner, row["provider"]) for row in registry.provider_rows(owner, offline=offline)]
        return {"providers": items, "count": len(items), "network": False, "key_folder": shown(owner)}
    if action == "configure":
        profile = registry.configure_provider(owner, params)
        if isinstance(params.get("api_key"), str) and params["api_key"].strip():
            registry.set_provider_secret(owner, profile.id, params["api_key"])
        # The person entered the address and the name of the key in one form of the app.
        registry.confirm_key_place(owner, profile.id, profile.base_url)
        return {"provider": registry.probe_provider_passive(owner, profile)}
    if action == "confirm_key":
        profile = registry.confirm_key_place(owner, str(params.get("id") or ""), str(params.get("base_url") or ""))
        return {"provider": registry.probe_provider_passive(owner, profile)}
    if action == "set_secret":
        return registry.set_provider_secret(owner, str(params.get("id") or params.get("provider") or ""), str(params.get("secret") or ""))
    if action == "agent_use":
        return _set_agent_use(owner, str(params.get("id") or ""), params.get("on"))
    if action == "delete_secret":
        places = params.get("places")
        if not isinstance(places, list) or not places:
            raise ProviderRegistryError("key_places_required", "name the places that the person was shown")
        return registry.delete_provider_secret(owner, str(params.get("id") or params.get("provider") or ""), places)
    if action == "remove":
        return registry.remove_provider(owner, str(params.get("id") or params.get("provider") or ""))
    if action == "probe":
        profile = registry.get_provider(owner, str(params.get("id") or params.get("provider") or ""))
        return {"provider": registry.probe_provider_passive(owner, profile, offline=bool(params.get("offline", False)))}
    if action == "test":
        return test_for_the_person(
            owner,
            str(params.get("id") or params.get("provider") or ""),
            offline=bool(params.get("offline", False)),
            project=project_root,
        )
    raise ProviderRegistryError("unsupported_providers_action", action)
