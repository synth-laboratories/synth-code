"""First-class ChatGPT / Codex subscription provider over the v3 stepped Responses wire.

Reads OAuth credentials exclusively from ``~/.codex/auth.json`` (or ``$CODEX_HOME/auth.json``)
written by ``codex login``. Never reads or accepts ``OPENAI_API_KEY`` or API-key credentials.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib import error, request

from . import dev_wire, shoal
from .chatgpt_usage import UsageReadFault, UsageReply, read_usage
from .limits import LIMITS
from .model_catalog_schema import SupportState
from .model_routes import provider_routes
from .omission import clip_chars
from .process_group import signal_group
from .provider_fault import Code, Fault, ProviderFault
from .provider_frames import AdapterBudgets, _redact
from .provider_problem import TRANSIENT, ProviderProblem, TransientCode
from .provider_resend import until_answered

__all__ = [
    "CHATGPT_CODEX_ORIGIN",
    "CHATGPT_WHAM_USAGE_URL",
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "EFFORTS",
    "MODELS",
    "MODEL_CATALOG",
    "PROVIDER_ID",
    "CodexAuth",
    "ModelSpec",
    "SchemaIncompatibility",
    "account_fingerprint",
    "account_usage_reply",
    "audit_tool_schema_strictness",
    "audit_tool_schemas",
    "auth_path",
    "classify_step_usage",
    "infer_step",
    "login",
    "logout",
    "read_auth",
    "request_step",
    "resolve_output_token_cap",
    "status",
    "step_body",
    "synth_profile_dir",
    "usage_session_current",
]

PROVIDER_ID = "chatgpt-subscription"
CHATGPT_CODEX_ORIGIN = "https://chatgpt.com/backend-api/codex"
CHATGPT_WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_ROUTES = provider_routes(PROVIDER_ID)
DEFAULT_MODEL = _ROUTES.default_model
DEFAULT_EFFORT = _ROUTES.efforts.default.value
EFFORTS: tuple[str, ...] = tuple(level.value for level in _ROUTES.efforts.levels)
_CODEX_WIRE_CAP_REASON = "chatgpt_codex_responses_rejects_max_output_tokens"
_OUTPUT_PROGRESS_EVENTS: frozenset[str] = frozenset(
    {
        "response.output_text.delta",
        "response.function_call_arguments.delta",
        "response.output_item.added",
    }
)


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """Explicit per-model capability and wire contract entry for ChatGPT Codex Responses."""

    model: str
    max_output_tokens: int
    efforts: tuple[str, ...] = EFFORTS
    default_effort: str = DEFAULT_EFFORT
    # ChatGPT's /backend-api/codex/responses rejects wire `max_output_tokens` and `max_tool_calls` (HTTP 400).
    wire_max_output_tokens: bool = False
    wire_max_output_tokens_reason: str | None = _CODEX_WIRE_CAP_REASON
    wire_max_tool_calls: bool = False


# The adapter's output ceiling. Only the mini model has its own.
_OUTPUT_CEILING = LIMITS.codex_output_tokens_max
_OUTPUT_CEILINGS: Mapping[str, int] = {"gpt-5-mini": 16_384}

MODEL_CATALOG: Mapping[str, ModelSpec] = {
    model: ModelSpec(model, max_output_tokens=_OUTPUT_CEILINGS.get(model, _OUTPUT_CEILING))
    for model in _ROUTES.models
}
MODELS: tuple[str, ...] = tuple(MODEL_CATALOG)


def model_spec(model: str) -> ModelSpec:
    """The wire contract for `model`. One this version has not seen gets the route's own limits.

    The runtime decides which models may be sent; this adapter only shapes the request.
    """
    return MODEL_CATALOG.get(model) or ModelSpec(model, max_output_tokens=_OUTPUT_CEILING)


@dataclass(frozen=True, slots=True)
class SchemaIncompatibility:
    """One reason a function tool schema cannot enable OpenAI Responses `strict: true`."""

    tool: str
    path: str
    code: str
    detail: str


def resolve_output_token_cap(model: str, requested: object = None) -> tuple[int, bool]:
    """Return `(effective_ceiling, send_on_wire)` from the model's `ModelSpec`."""
    spec = model_spec(model)
    if requested is None:
        return spec.max_output_tokens, spec.wire_max_output_tokens
    if type(requested) is not int or requested <= 0:
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"max_output_tokens must be a positive integer, got {requested!r}",
        )
    return min(requested, spec.max_output_tokens), spec.wire_max_output_tokens


def _audit_schema_node(
    tool_name: str,
    schema: object,
    path: str,
    issues: list[SchemaIncompatibility],
) -> None:
    if not isinstance(schema, Mapping):
        issues.append(SchemaIncompatibility(tool_name, path, "schema_not_object", "schema node must be a JSON object"))
        return
    if "oneOf" in schema:
        issues.append(SchemaIncompatibility(tool_name, f"{path}.oneOf", "unsupported_one_of", "strict mode disallows oneOf"))
    schema_type = schema.get("type")
    if schema_type is None and not any(key in schema for key in ("anyOf", "oneOf", "allOf", "$ref")):
        issues.append(SchemaIncompatibility(tool_name, path, "missing_type", "strict mode expects an explicit schema type"))
    is_object = schema_type == "object" or (isinstance(schema_type, list) and "object" in schema_type) or "properties" in schema
    if is_object:
        if schema.get("additionalProperties") is not False:
            issues.append(
                SchemaIncompatibility(
                    tool_name,
                    path,
                    "additional_properties_not_false",
                    "object schema must set additionalProperties to false",
                )
            )
        props = schema.get("properties")
        if props is not None:
            if not isinstance(props, Mapping):
                issues.append(SchemaIncompatibility(tool_name, f"{path}.properties", "invalid_properties", "properties must be a mapping"))
            else:
                required_raw = schema.get("required")
                required = set(required_raw) if isinstance(required_raw, list) and all(isinstance(item, str) for item in required_raw) else set()
                for prop_name, prop_schema in props.items():
                    if prop_name not in required:
                        issues.append(
                            SchemaIncompatibility(
                                tool_name,
                                f"{path}.properties.{prop_name}",
                                "optional_property_not_required",
                                "strict mode requires every property to appear in required",
                            )
                        )
                    _audit_schema_node(tool_name, prop_schema, f"{path}.properties.{prop_name}", issues)
                for req_name in sorted(required):
                    if req_name not in props:
                        issues.append(
                            SchemaIncompatibility(
                                tool_name,
                                f"{path}.required.{req_name}",
                                "unknown_required_property",
                                "required property is absent from properties",
                            )
                        )
    is_array = schema_type == "array" or (isinstance(schema_type, list) and "array" in schema_type)
    if is_array:
        if "items" not in schema or not isinstance(schema["items"], Mapping):
            issues.append(SchemaIncompatibility(tool_name, path, "missing_items", "array schema must define object items"))
        else:
            _audit_schema_node(tool_name, schema["items"], f"{path}.items", issues)
    for combiner in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(combiner)
        if isinstance(branches, list):
            for idx, branch in enumerate(branches):
                _audit_schema_node(tool_name, branch, f"{path}.{combiner}[{idx}]", issues)
    for defs_key in ("$defs", "definitions"):
        defs = schema.get(defs_key)
        if isinstance(defs, Mapping):
            for def_name, def_schema in defs.items():
                _audit_schema_node(tool_name, def_schema, f"{path}.{defs_key}.{def_name}", issues)


def audit_tool_schema_strictness(tool: Mapping[str, object]) -> tuple[SchemaIncompatibility, ...]:
    """Audit a single function tool definition against OpenAI Responses strict-schema rules."""
    if tool.get("type") != "function":
        return ()
    name = str(tool.get("name") or "<unnamed>")
    parameters = tool.get("parameters")
    if not isinstance(parameters, Mapping):
        return (SchemaIncompatibility(name, "parameters", "missing_parameters", "function tool lacks object parameters"),)
    issues: list[SchemaIncompatibility] = []
    if parameters.get("type") != "object":
        issues.append(SchemaIncompatibility(name, "parameters", "parameters_not_object", "root parameters type must be object"))
    _audit_schema_node(name, parameters, "parameters", issues)
    return tuple(issues)


def audit_tool_schemas(tools: object) -> tuple[SchemaIncompatibility, ...]:
    """Audit a sequence of tool definitions and return every strict-mode incompatibility found."""
    if not isinstance(tools, list):
        return ()
    issues: list[SchemaIncompatibility] = []
    for tool in tools:
        if isinstance(tool, Mapping):
            issues.extend(audit_tool_schema_strictness(tool))
    return tuple(issues)


def _prepare_tool(tool: object) -> object:
    if not isinstance(tool, Mapping) or tool.get("type") != "function":
        return tool
    parameters = tool.get("parameters")
    if not isinstance(parameters, Mapping) or parameters.get("type") != "object":
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"tool {tool.get('name')!r} parameters must be a JSON object schema",
        )
    issues = audit_tool_schema_strictness(tool)
    requested_strict = tool.get("strict") is not False
    return {**tool, "strict": requested_strict and not issues}
_KNOWN_PLANS: Mapping[str, str] = {
    "plus": "Plus",
    "pro": "Pro",
    "team": "Team",
    "enterprise": "Enterprise",
    "free": "Free",
    "edu": "Edu",
    "business": "Business",
    "go": "Go",
}


@dataclass(frozen=True, slots=True)
class CodexAuth:
    access_token: str = field(repr=False)
    account_id: str | None
    plan: str | None
    path: Path


def account_fingerprint(scope: str, auth: CodexAuth) -> str:
    """Detect a change of account. Never grant access based on a token's unverified claims."""
    claims = _jwt_claims(auth.access_token)
    subject = _clean_token(claims.get("sub")) if claims else None
    # Without stable identity a resumed step needs the very same credential.
    principal = [auth.account_id, subject] if auth.account_id or subject else [auth.access_token]
    material = json.dumps(["notebook.codex.v1", scope, principal], separators=(",", ":"))
    return scope + "." + hashlib.sha256(material.encode()).hexdigest()


def synth_profile_dir() -> Path:
    """Shared Synth Code-owned ChatGPT profile directory (`~/.config/synth-code/chatgpt`)."""
    from .auth_session.profiles import synth_chatgpt_dir

    return synth_chatgpt_dir()


def auth_path() -> Path | None:
    """Resolve the active ChatGPT `auth.json` without ever copying external Codex credentials."""
    from .auth_session.profiles import resolve_chatgpt_auth_path

    target, _ = resolve_chatgpt_auth_path()
    return target


def _format_plan(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 32 or "\n" in cleaned or "\r" in cleaned:
        return None
    low = cleaned.lower()
    for prefix in ("chatgpt_", "chatgpt-"):
        if low.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            low = cleaned.lower()
            break
    if not cleaned:
        return None
    return _KNOWN_PLANS.get(low, cleaned.title() if cleaned.islower() else cleaned)


def _jwt_claims(token: object) -> Mapping | None:
    """The claims a token carries, unverified. A token of another form has none."""
    if not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    padded = parts[1] + ("=" * (-len(parts[1]) % 4))
    try:
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return claims if isinstance(claims, Mapping) else None


def _ran_out(token: str) -> bool:
    """Whether the token names an end that has passed. The provider would refuse each request with it."""
    end = (_jwt_claims(token) or {}).get("exp")
    return type(end) in (int, float) and end <= time.time()


def _plan_from_jwt(token: object) -> str | None:
    claims = _jwt_claims(token)
    if claims is None:
        return None
    auth_claim = claims.get("https://api.openai.com/auth")
    if isinstance(auth_claim, Mapping):
        plan = _format_plan(auth_claim.get("chatgpt_plan_type") or auth_claim.get("plan_type"))
        if plan:
            return plan
    return _format_plan(
        claims.get("chatgpt_plan_type") or claims.get("plan_type") or claims.get("plan")
    )


def _clean_token(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and "\n" not in stripped and "\r" not in stripped:
            return stripped
    return None


def read_auth(path: Path | None = None) -> CodexAuth:
    """Read and validate Codex OAuth subscription credentials from ``auth.json``."""
    chosen = path or auth_path()
    if chosen is None:
        raise shoal.ShoalError("codex_auth_missing")
    target = chosen.expanduser()
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(target, flags)
    except FileNotFoundError as exc:
        raise shoal.ShoalError("codex_auth_missing") from exc
    except OSError as exc:
        raise shoal.ShoalError("codex_auth_invalid") from exc
    try:
        with os.fdopen(fd, encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or (info.st_mode & 0o077) != 0
                or info.st_size > LIMITS.account_http_response_bytes_max
            ):
                raise shoal.ShoalError("codex_auth_invalid")
            doc = json.loads(stream.read())
    except shoal.ShoalError:
        raise
    except (OSError, ValueError) as exc:
        raise shoal.ShoalError("codex_auth_invalid") from exc
    if not isinstance(doc, Mapping):
        raise shoal.ShoalError("codex_auth_invalid")
    tokens = doc.get("tokens") if isinstance(doc.get("tokens"), Mapping) else {}
    oauth = doc.get("oauth") if isinstance(doc.get("oauth"), Mapping) else {}

    def credential(field: str) -> str | None:
        # External profiles may mirror credentials in different layouts. Never
        # combine contradictory records into a new token and workspace pair.
        values = {_clean_token(source.get(field)) for source in (tokens, doc, oauth)}
        values.discard(None)
        if len(values) > 1:
            raise shoal.ShoalError("codex_auth_invalid")
        return next(iter(values), None)

    if doc.get("auth_mode") == "apikey":
        raise shoal.ShoalError("codex_auth_missing")
    access_token = credential("access_token")
    if access_token is None:
        raise shoal.ShoalError("codex_auth_missing")
    if _ran_out(access_token):
        raise shoal.ShoalError("codex_auth_expired")
    account_id = credential("account_id")
    plan = next(
        (
            parsed
            for candidate in (
                doc.get("chatgpt_plan_type"),
                doc.get("plan_type"),
                doc.get("plan"),
                tokens.get("chatgpt_plan_type"),
                tokens.get("plan_type"),
                oauth.get("plan_type"),
            )
            if (parsed := _format_plan(candidate)) is not None
        ),
        None,
    )
    if plan is None:
        plan = next(
            (
                parsed
                for candidate in (
                    tokens.get("id_token"),
                    doc.get("id_token"),
                    tokens.get("access_token"),
                    doc.get("access_token"),
                    oauth.get("access_token"),
                )
                if (parsed := _plan_from_jwt(candidate)) is not None
            ),
            None,
        )
    return CodexAuth(access_token=access_token, account_id=account_id, plan=plan, path=target)


def _format_window(window: object, default_label: str) -> str | None:
    if not isinstance(window, Mapping):
        return None
    rem = window.get("remaining_percent")
    if rem is None and isinstance(window.get("used_percent"), (int, float)):
        rem = 100.0 - float(window["used_percent"])
    if not isinstance(rem, (int, float)):
        return None
    rem_clamped = float(rem)
    if rem_clamped < 0.0:
        rem_clamped = 0.0
    elif rem_clamped > 100.0:
        rem_clamped = 100.0
    sec = window.get("limit_window_seconds")
    label = default_label
    if isinstance(sec, (int, float)) and sec > 0:
        sec_int = round(sec)
        if sec_int == 604800:
            label = "wk"
        elif sec_int % 86400 == 0:
            label = f"{sec_int // 86400}d"
        elif sec_int % 3600 == 0:
            label = f"{sec_int // 3600}h"
    pct = f"{round(rem_clamped):.0f}%" if abs(rem_clamped - round(rem_clamped)) < 0.05 else f"{rem_clamped:.1f}%"
    reset = window.get("reset_at")
    if isinstance(reset, (int, float)) and reset > 0:
        when = datetime.fromtimestamp(float(reset), tz=UTC).strftime("%m-%d %H:%MZ")
        return f"{pct} {label} (resets {when})"
    return f"{pct} {label}"


def _openai_blocked() -> str | None:
    from . import company_blocks

    try:
        return company_blocks.reason(company_blocks.companies_at(CHATGPT_WHAM_USAGE_URL))
    except company_blocks.BlocksUnreadable as exc:
        return str(exc)


def usage_session_current(auth: CodexAuth, path: Path | None = None) -> bool:
    """A profile can be replaced or disconnected while the usage GET is in flight."""
    try:
        return (read_auth() if path is None else read_auth(path)) == auth
    except shoal.ShoalError:
        return False


def account_usage_reply(auth: CodexAuth, *, opener=None) -> UsageReply:
    if _openai_blocked() is not None:
        return UsageReply(auth.plan, None, UsageReadFault.REFUSED)
    headers = {
        "Authorization": f"Bearer {auth.access_token}",
        "Accept": "application/json",
        "Originator": "synth-code",
    }
    if auth.account_id:
        headers["ChatGPT-Account-Id"] = auth.account_id
    req = request.Request(CHATGPT_WHAM_USAGE_URL, headers=headers, method="GET")
    reply = read_usage(req, (opener or shoal.opener()).open)
    return replace(reply, plan=_format_plan(reply.plan) or auth.plan)


def _usage_payload(auth: CodexAuth, *, opener=None):
    reply = account_usage_reply(auth, opener=opener)
    return reply.plan, reply.rate_limit


def _probe_usage(auth: CodexAuth, *, opener=None) -> tuple[str | None, str | None]:
    plan, rate_limit = _usage_payload(auth, opener=opener)
    if not rate_limit:
        return plan, None
    parts = [
        part
        for key, label in (("primary_window", "5h"), ("secondary_window", "wk"))
        if (part := _format_window(rate_limit.get(key), label)) is not None
    ]
    return plan, " · ".join(parts) if parts else None


def _parse_usage_request_epoch(raw: str | int | None) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    text = raw.strip()
    if not text or not text.isdigit():
        return None
    return int(text)


def _usage_error_reason(limits: object) -> str:
    if isinstance(limits, Mapping):
        for key in ("reason", "code", "error"):
            value = limits.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return "usage_unavailable"


def desktop_usage(*, account_epoch: int | None = None) -> dict:
    """Only expose window metrics from the TUI account probe to the desktop."""
    resolved_epoch = (
        _parse_usage_request_epoch(account_epoch)
        if account_epoch is not None
        else _parse_usage_request_epoch(os.environ.get("SYNTH_USAGE_REQUEST_EPOCH"))
    )
    try:
        auth = read_auth()
    except shoal.ShoalError:
        result: dict = {"connected": False, "windows": []}
        if resolved_epoch is not None:
            result["account_epoch"] = resolved_epoch
        return result
    if _openai_blocked() is not None:
        result = {"connected": True, "windows": []}
        if resolved_epoch is not None:
            result["account_epoch"] = resolved_epoch
            if auth.account_id:
                result["account_id"] = auth.account_id
            result["partial"] = True
            result["reason"] = "company_blocked"
            result["usage_label"] = "Usage unavailable"
        return result
    _, limits = _usage_payload(auth)
    if (limits or resolved_epoch is not None) and not usage_session_current(auth):
        changed = {"connected": False, "windows": []}
        if resolved_epoch is not None:
            changed["account_epoch"] = resolved_epoch
        return changed
    windows = _usage_windows(limits or {})
    result = {"connected": True, "windows": windows}
    if resolved_epoch is not None:
        result["account_epoch"] = resolved_epoch
        if auth.account_id:
            result["account_id"] = auth.account_id
        if not windows:
            result["partial"] = True
            result["reason"] = _usage_error_reason(limits)
            result["usage_label"] = "Usage unavailable"
        else:
            result["partial"] = False
    return result


_MIN_WINDOW_SECONDS = LIMITS.codex_usage_window_seconds_min
_MAX_WINDOW_SECONDS = LIMITS.codex_usage_window_seconds_max


def _usage_windows(limits: Mapping) -> list[dict]:
    windows = []
    seen_seconds: set[int] = set()
    for key, default in (("primary_window", 18000), ("secondary_window", 604800)):
        window = limits.get(key)
        if not isinstance(window, Mapping):
            continue
        seconds = window.get("limit_window_seconds", default)
        # Every reported window is kept and named by its length ("5-hour", "Weekly", "3-day").
        if type(seconds) is not int or not _MIN_WINDOW_SECONDS <= seconds <= _MAX_WINDOW_SECONDS \
                or seconds in seen_seconds:
            continue
        remaining = window.get("remaining_percent")
        used = window.get("used_percent")
        if remaining is None and type(used) in (int, float) and 0 <= used <= 100:
            remaining = 100 - used
        if type(remaining) not in (int, float) or not 0 <= remaining <= 100:
            continue
        seen_seconds.add(seconds)
        row = {"seconds": seconds, "remaining": remaining}
        reset = window.get("reset_at")
        after = window.get("reset_after_seconds")
        if type(reset) not in (int, float) and type(after) in (int, float) and 0 <= after <= seconds:
            reset = int(time.time() + after)
        if type(reset) in (int, float) and 0 < reset < 253402300800:
            row["reset"] = reset
        windows.append(row)
    return windows


def status(*, path: Path | None = None, probe_usage: bool = False):
    """Displayable subscription status for the ``/providers`` picker.

    Reads only the local ``auth.json`` unless ``probe_usage``: the allowance probe is a
    network call to ChatGPT, made only when the profile has selected this provider.
    """
    from .subscriptions import AccountStatus

    try:
        auth = read_auth(path)
    except shoal.ShoalError as exc:
        if exc.code == "codex_auth_missing":
            return AccountStatus("Signed out", (("Sign in", "Run /login codex (codex login)"),))
        if exc.code == "codex_auth_expired":
            return AccountStatus("Sign-in expired", (("Sign in", "Run /login codex (codex login)"),))
        return AccountStatus("Auth invalid", (("Cause", exc.code),))
    plan, windows = _probe_usage(auth) if probe_usage else (auth.plan, None)
    if probe_usage and not usage_session_current(auth, path):
        return status(path=path, probe_usage=False)
    details: list[tuple[str, str]] = [("Plan", plan or "ChatGPT subscription")]
    if windows:
        details.append(("Allowance", windows))
    details.append(("Model", DEFAULT_MODEL))
    return AccountStatus("Connected", tuple(details))


def _ensure_private_codex_dir(directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise shoal.ShoalError("codex_auth_invalid")
    return directory


CODEX_MISSING = "Codex not installed"
_CODEX_IN_APP = "Codex.app/Contents/Resources/codex"
_CODEX_IN_HOME = (".local/bin/codex", ".npm-global/bin/codex", ".volta/bin/codex", ".bun/bin/codex", "Library/pnpm/codex",
                  "Applications/" + _CODEX_IN_APP)
CODEX_FOR_ALL = (Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex"), Path("/Applications") / _CODEX_IN_APP)


def codex_binary(*, home: Path | None = None, for_all: tuple[Path, ...] = CODEX_FOR_ALL) -> str | None:
    """The Codex program on PATH, else in the places its installers use: an app opened from Finder has a short PATH."""
    if (found := shutil.which("codex")) is not None:
        return found
    home = home or Path.home()
    by_nvm = sorted(home.glob(".nvm/versions/node/*/bin/codex"), key=lambda path: path.stat().st_mtime, reverse=True)
    places = (*(home / place for place in _CODEX_IN_HOME), *by_nvm, *for_all)
    return next((str(path) for path in places if path.is_file() and os.access(path, os.X_OK)), None)


def _codex_environment(binary: str, codex_home: Path) -> dict[str, str]:
    """The Codex of npm is a script for the `node` that lies beside it."""
    from .rex_protocol import scrub_osc7577_env

    env = scrub_osc7577_env()
    return env | {"CODEX_HOME": str(codex_home),
                  "PATH": os.pathsep.join(filter(None, (env.get("PATH"), str(Path(binary).parent))))}


_ORIG_SUBPROCESS_RUN = subprocess.run


def _terminate_process_group(child: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    """Stop CHILD's entire process group cleanly: SIGTERM -> grace -> SIGKILL."""
    if child.poll() is not None:
        return
    grace = LIMITS.rex_lua_listener_stop_grace_seconds
    for stop in (signal.SIGTERM, signal.SIGKILL):
        signal_group(child.pid, stop)
        with suppress(subprocess.TimeoutExpired):
            child.wait(timeout=grace)
            return
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=LIMITS.transport_child_exit_seconds)


def _terminate_interactive_child(child: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    """Stop an interactive TTY child cleanly without assuming it owns a new session."""
    if child.poll() is not None:
        return
    grace = LIMITS.rex_lua_listener_stop_grace_seconds
    with suppress(ProcessLookupError, OSError):
        child.terminate()
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=grace)
        return
    with suppress(ProcessLookupError, OSError):
        child.kill()
    with suppress(subprocess.TimeoutExpired):
        child.wait(timeout=LIMITS.transport_child_exit_seconds)


def _run_bounded_group(argv: list[str], env: Mapping[str, str], cwd: Path, *, timeout: float) -> int:
    """Run ARGV in its own session with a bounded wall-clock timeout and group cleanup."""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return subprocess.run(
            argv,
            env=dict(env),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=timeout,
            start_new_session=True,
        ).returncode
    child = subprocess.Popen(
        argv,
        env=dict(env),
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return child.wait(timeout=timeout)
    except BaseException:
        _terminate_process_group(child)
        raise


def _run_unattended(
    argv: list[str],
    env: Mapping[str, str],
    cwd: Path,
    cancelled: Callable[[], bool],
    *,
    timeout_seconds: float | None = None,
) -> int | None:
    """Run a sign-in that has no terminal. Its output must not reach the caller's pipe. None when CANCELLED or timed out."""
    budget = timeout_seconds if timeout_seconds is not None else LIMITS.mcp_auth_timeout_seconds
    deadline = time.monotonic() + budget
    poll_interval = LIMITS.research_job_poll_seconds
    child = subprocess.Popen(
        argv,
        env=dict(env),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancelled():
                _terminate_process_group(child)
                return None
            try:
                return child.wait(timeout=min(poll_interval, remaining))
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        _terminate_process_group(child)
        raise


def login(
    *,
    codex_dir: Path | None = None,
    cancelled: Callable[[], bool] | None = None,
    timeout_seconds: float | None = None,
) -> str:
    """Run ``codex login`` against Synth Code's shared ChatGPT profile (or explicit target).

    CANCELLED is given by a caller without a terminal; the sign-in then happens in the browser alone.
    """
    binary = codex_binary()
    if binary is None:
        return CODEX_MISSING if cancelled is not None else (
            "Install the Codex CLI (`codex login`) to connect your ChatGPT subscription")
    from .auth_session.profiles import external_codex_dir, resolve_chatgpt_auth_path, select_owned_chatgpt_profile

    if codex_dir is None:
        target_auth, _ = resolve_chatgpt_auth_path(for_login=True)
        assert target_auth is not None
        target_dir = target_auth.parent
    else:
        target_dir = Path(codex_dir).expanduser()
    if target_dir.resolve() == external_codex_dir().resolve():
        return "Standalone Codex profile is read-only"
    _ensure_private_codex_dir(target_dir)

    from .lent_terminal import lent_terminal

    login_timeout = timeout_seconds if timeout_seconds is not None else LIMITS.mcp_auth_timeout_seconds
    try:
        env = _codex_environment(binary, target_dir)
        argv = [
            binary,
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            'forced_login_method="chatgpt"',
            "login",
        ]
        if cancelled is not None:
            if timeout_seconds is None:
                code = _run_unattended(argv, env, target_dir, cancelled)
            else:
                code = _run_unattended(argv, env, target_dir, cancelled, timeout_seconds=timeout_seconds)
        else:
            with lent_terminal():
                if subprocess.run is not _ORIG_SUBPROCESS_RUN:
                    try:
                        code = subprocess.run(
                            argv, env=env, cwd=str(target_dir), check=False, timeout=login_timeout
                        ).returncode
                    except subprocess.TimeoutExpired:
                        return "Codex sign-in timed out"
                else:
                    # Preserve controlling TTY for interactive login (no start_new_session).
                    child = subprocess.Popen(argv, env=env, cwd=str(target_dir))
                    try:
                        code = child.wait(timeout=login_timeout)
                    except subprocess.TimeoutExpired:
                        _terminate_interactive_child(child)
                        return "Codex sign-in timed out"
                    except BaseException:
                        _terminate_interactive_child(child)
                        raise
        if code is None:
            return "Codex sign-in canceled"
        if code != 0:
            return f"Codex sign-in failed (exit {code})"
        state = status(path=target_dir / "auth.json", probe_usage=False).state
        if codex_dir is None and state == "Connected":
            select_owned_chatgpt_profile()
        return state
    except KeyboardInterrupt:
        return "Codex sign-in canceled"


def logout(*, codex_dir: Path | None = None, timeout_seconds: float | None = None) -> bool:
    """Sign out only the Synth Code-owned ChatGPT profile; never touch standalone `~/.codex`."""
    from .auth_session.profiles import (
        external_codex_dir,
        read_chatgpt_profile_choice,
        resolve_chatgpt_auth_path,
        select_owned_chatgpt_profile,
    )

    target_dir = (Path(codex_dir).expanduser() if codex_dir is not None else synth_profile_dir())
    if target_dir.resolve() == external_codex_dir().resolve():
        return True
    if target_dir == synth_profile_dir():
        current, source = resolve_chatgpt_auth_path()
        if source == "synth_profile" and current == target_dir / "auth.json" and read_chatgpt_profile_choice() is None:
            select_owned_chatgpt_profile()
    binary = codex_binary()
    logout_timeout = timeout_seconds if timeout_seconds is not None else LIMITS.oauth_http_timeout_seconds
    if binary is not None and target_dir.is_dir() and not target_dir.is_symlink():
        env = _codex_environment(binary, target_dir)
        with suppress(subprocess.TimeoutExpired, OSError):
            _run_bounded_group(
                [
                    binary,
                    "-c",
                    'cli_auth_credentials_store="file"',
                    "-c",
                    'forced_login_method="chatgpt"',
                    "logout",
                ],
                env,
                target_dir,
                timeout=logout_timeout,
            )
    auth_file = target_dir / "auth.json"
    if auth_file.exists() and not auth_file.is_symlink():
        auth_file.unlink(missing_ok=True)
    return not auth_file.exists()


def _effort(step: Mapping[str, object], field: str) -> str | None:
    effort = step.get(field)
    if effort is not None and (not isinstance(effort, str) or effort not in EFFORTS):
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"{field} {effort!r} is not supported by {PROVIDER_ID}",
        )
    return effort


def _keeps_prefix(model: str) -> bool:
    route = _ROUTES.models.get(model)
    return route is not None and route.cache_preserving_effort_change.state is SupportState.SUPPORTED


def step_body(step: Mapping[str, object]) -> dict[str, object]:
    """Validate a v3 step frame and produce the ChatGPT Codex Responses API request body."""
    if step.get("provider") != PROVIDER_ID:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, f"provider is not {PROVIDER_ID}")
    if step.get("service_tier") not in (None, "default"):
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "unsupported Codex service tier")
    model = step.get("model", DEFAULT_MODEL)
    if not isinstance(model, str) or not model.isprintable():
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "model is not a model id")
    effort, effort_update = _effort(step, "effort"), _effort(step, "effort_update")
    if effort_update is not None and not _keeps_prefix(model):
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"effort_update is not verified for {model!r} on {PROVIDER_ID}",
        )
    spec = model_spec(model)
    if effort is None and model == DEFAULT_MODEL:
        effort = spec.default_effort
    if "advisor_ceiling_micros" in step or step.get("version") == 4:
        raise shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, "USD cap requires metered inference")
    body = shoal.step_body({**step, "provider": shoal.STEP_MODEL}, stream=True, effort=None, pictures=True)
    # The subscription endpoint leaves top-level instructions out of cached input (seen on Astra
    # and Sol). Keep the trusted text first, at developer authority.
    if _keeps_prefix(model) and body["instructions"]:
        directive = {"type": "message", "role": "developer", "content": body["instructions"]}
        body["input"] = [directive, *body["input"]]
        body["instructions"] = ""
    if effort_update is not None:
        # Request-level effort is part of the cached prefix, so a change travels as an input item
        # before the user message and `reasoning.effort` keeps its first value.
        update = {"type": "configuration_update", "reasoning": {"effort": effort_update}}
        lead = 1 if body["input"][0].get("role") == "developer" else 0
        body["input"] = [*body["input"][:lead], update, *body["input"][lead:]]
    body["model"] = model
    if step.get("service_tier") is not None:
        body["service_tier"] = "default"
    body["store"] = False
    body["stream"] = True
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    ceiling, send_cap = resolve_output_token_cap(model, body.get("max_output_tokens"))
    if send_cap:
        body["max_output_tokens"] = ceiling
    else:
        body.pop("max_output_tokens", None)
    if not spec.wire_max_tool_calls:
        body.pop("max_tool_calls", None)
    if isinstance(body.get("tools"), list):
        body["tools"] = [_prepare_tool(tool) for tool in body["tools"]]
    return body


def _parse_error_payload(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


_NO_ROUTE: frozenset[int] = frozenset({
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
})


def _never_connected(cause: object) -> bool:
    """Whether the network failed before a connection stood: no request bytes were sent."""
    return isinstance(cause, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(cause, OSError) and cause.errno in _NO_ROUTE
    )


def _url_error_reason(reason: object, *, credential: str | None) -> str:
    """Return a concise, single-line, secret-free description of a URLError reason."""
    if isinstance(reason, OSError):
        raw = reason.strerror.strip() if isinstance(reason.strerror, str) and reason.strerror.strip() else ""
        text = raw or str(reason).strip() or type(reason).__name__
    else:
        text = str(reason).strip() or type(reason).__name__
    scrubbed = shoal.without_credential(text.encode("utf-8", errors="replace"), credential).decode(
        "utf-8", errors="replace"
    )
    cleaned = " ".join(_redact(scrubbed).split())
    return clip_chars(cleaned or type(reason).__name__, LIMITS.provider_fault_cause_chars)


def _post_once(
    req: request.Request,
    *,
    opener,
    budgets: AdapterBudgets,
    on_event=None,
) -> Mapping[str, object]:
    stream_usage: list[Mapping[str, object]] = []
    credential = req.get_header("Authorization", "").removeprefix("Bearer ") or None

    def observe(event: object) -> None:
        if isinstance(event, Mapping):
            kind = event.get("type")
            if kind in ("response.completed", "token_count") and isinstance(event.get("usage"), Mapping):
                stream_usage.append(event["usage"])
        if on_event is not None:
            on_event(event)

    opened = False
    try:
        with opener.open(req, timeout=shoal.SOCKET_IDLE_TIMEOUT_SECONDS) as response:
            opened = True
            # ChatGPT's Codex Responses endpoint streams SSE for `stream: true` even when
            # it omits the `Content-Type` header (urllib otherwise defaults to `text/plain`).
            headers = getattr(response, "headers", None)
            if (
                headers is not None
                and hasattr(headers, "set_default_type")
                and hasattr(headers, "get")
                and not headers.get("Content-Type")
            ):
                headers.set_default_type("text/event-stream")
            result = shoal.response_body(
                response,
                None,
                observe,
                line_bytes=budgets.provider_line_bytes,
                stream_bytes=budgets.adapter_stdout_bytes,
                credential=credential,
            )
    except error.HTTPError as exc:
        raw = shoal.without_credential(exc.read(LIMITS.account_http_response_bytes_max), credential)
        payload = _parse_error_payload(raw)
        problem = ProviderProblem.from_http_body(payload, status=exc.code)
        code = problem.code
        retry_after = shoal._refusal_retry_after(payload, exc.headers)
        if exc.code == 401 or (
            exc.code == 403 and code in (None, "unauthorized", "invalid_token", "token_expired")
        ):
            code = "codex_auth_expired"
        elif exc.code == 429 and code is None:
            code = "rate_limit_exceeded" if retry_after is not None else "usage_limit_reached"
        raise shoal.ShoalError(
            code or f"http_{exc.code}", status=exc.code, retry_after=retry_after, detail=problem.message
        ) from exc
    except error.URLError as exc:
        detail = _url_error_reason(exc.reason, credential=credential)
        if not opened and _never_connected(exc.reason):
            raise shoal.ShoalError("service_unreachable", detail=detail) from exc
        if isinstance(exc.reason, TimeoutError):
            raise ProviderFault(
                Fault(
                    Code.DEADLINE,
                    clip_chars(f"timeout: {detail}", LIMITS.provider_fault_cause_chars),
                    retryable=False,
                    stage="provider",
                )
            ) from exc
        raise ProviderFault(
            Fault(
                Code.PROVIDER_DISCONNECTED,
                clip_chars(f"URLError: {detail}", LIMITS.provider_fault_cause_chars),
                retryable=False,
                stage="provider",
            )
        ) from exc
    if not isinstance(result, Mapping):
        raise shoal.ShoalError("invalid_response")
    if result.get("usage") is None and stream_usage:
        return {**result, "usage": stream_usage[-1]}
    return result


def _verify_route(
    body: Mapping[str, object], reported: Mapping[str, object], *, final: bool,
) -> None:
    """A receipt must name the model. A missing optional field makes no claim about service."""
    if (final or "model" in reported) and reported.get("model") != body["model"]:
        raise shoal.ShoalError("codex_model_mismatch")
    if reported.get("service_tier") not in (None, "default"):
        raise shoal.ShoalError("codex_service_tier_mismatch")
    observed, requested = reported.get("reasoning"), body.get("reasoning")
    if (
        isinstance(observed, Mapping) and isinstance(requested, Mapping)
        and observed.get("effort") not in (None, requested["effort"])
    ):
        raise shoal.ShoalError("codex_effort_mismatch")


_Release = Callable[[], None]
_BeforeSend = Callable[[], _Release | None]


def _post(
    body: Mapping[str, object],
    *,
    origin: str,
    auth: CodexAuth,
    opener,
    budgets: AdapterBudgets,
    on_event=None,
    clock=None,
    sleep=None,
    before_send: _BeforeSend | None = None,
) -> Mapping[str, object]:
    """POST to Codex Responses, retrying throttles and overloads that precede output, under a hard bound."""
    url = origin.rstrip("/") + "/responses"
    headers = {
        "Authorization": f"Bearer {auth.access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Originator": "synth-code",
        # A new adapter runs each step. Route by the same opaque turn and role as the prompt key.
        "session_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "synth-code:turn:" + str(body["prompt_cache_key"]))),
    }
    if auth.account_id:
        headers["ChatGPT-Account-Id"] = auth.account_id
    payload = shoal.ready_body(json.dumps(body).encode("utf-8"), on_event)
    output_seen = False

    def track_output(event: object) -> None:
        nonlocal output_seen
        if isinstance(event, Mapping) and event.get("type") in (
            "response.created", "response.in_progress", "response.completed",
        ) and isinstance(event.get("response"), Mapping):
            _verify_route(body, event["response"], final=event["type"] == "response.completed")
        if isinstance(event, Mapping) and event.get("type") in _OUTPUT_PROGRESS_EVENTS:
            output_seen = True
        if on_event is not None:
            on_event(event)

    def retryable(refusal: shoal.ShoalError) -> bool:
        # A server error can follow acceptance. Retry only an explicit capacity
        # refusal or a connection that never stood, before any output.
        return not output_seen and (
            refusal.code in TRANSIENT and refusal.code != TransientCode.SERVER_ERROR
            or (
                refusal.code == "service_unreachable"
                and isinstance(refusal.__cause__, error.URLError)
                and not isinstance(refusal.__cause__, error.HTTPError)
            )
        )

    def send() -> Mapping[str, object]:
        nonlocal output_seen
        output_seen = False
        req = request.Request(url, data=payload, headers=headers, method="POST")
        release = before_send() if before_send is not None else None
        try:
            return _post_once(req, opener=opener, budgets=budgets, on_event=track_output)
        except shoal.ShoalError as refusal:
            rejected = isinstance(refusal.__cause__, error.HTTPError) and refusal.status in (
                400, 401, 402, 403, 404, 422, 429,
            )
            if release is not None and (rejected or retryable(refusal)):
                release()
            raise

    try:
        return until_answered(
            send,
            again=retryable,
            on_event=on_event,
            clock=clock,
            sleep=sleep,
        )
    except shoal.ShoalError as refusal:
        if refusal.code == "service_unreachable" and retryable(refusal):
            detail = refusal.detail or "network unreachable"
            raise ProviderFault(
                Fault(
                    Code.PROVIDER_UNAVAILABLE,
                    clip_chars(f"service_unreachable: {detail}", LIMITS.provider_fault_cause_chars),
                    retryable=True,
                    stage="admission",
                )
            ) from refusal
        raise


def classify_step_usage(raw_usage: object):
    """Map raw Codex Responses usage payload to tagged `Usage` without coercing cost to zero."""
    from .side_agents_preference import TokenCounts, Usage

    if raw_usage is None:
        return Usage.unreported("not_reported_by_codex")
    cleaned = _summable_usage(raw_usage)
    tokens = TokenCounts.from_mapping(cleaned) if cleaned is not None else None
    if tokens is None:
        return Usage.unreported("invalid_usage_from_codex")
    return Usage.included_in_subscription(tokens)


def request_step(
    step: Mapping[str, object],
    *,
    auth: CodexAuth,
    origin: str = CHATGPT_CODEX_ORIGIN,
    opener=None,
    on_event=None,
    fixture: bool = False,
    clock=None,
    sleep=None,
    before_send: _BeforeSend | None = None,
) -> dict[str, object]:
    """Execute one stateless v3 step against the ChatGPT Codex Responses endpoint."""
    budgets = AdapterBudgets.resolve(step)
    body = step_body(step)
    from .portals.vision import attach

    attach(step, body)
    role = shoal.StepRole(step["role"])
    key = shoal.step_idempotency_key(step["identity"], step["step"])
    result = dev_wire.observe(
        _post,
        key,
        body,
        origin=origin,
        auth=auth,
        opener=opener or shoal.opener(),
        budgets=budgets,
        on_event=on_event,
        clock=clock,
        sleep=sleep,
        before_send=before_send,
    )
    _verify_route(body, result, final=True)
    messages = shoal.step_messages(result)
    calls = shoal.function_calls(result, tools_enabled=shoal.offers_tools(role, step))
    if not messages and not calls and not shoal.empty_output_allowed(step):
        raise shoal.StepInvalid(shoal.StepInvalidCode.EMPTY_STEP_OUTPUT, "response carried no text and no function call")
    requested_model = str(body["model"])
    return {
        "provider": PROVIDER_ID,
        "organization": auth.account_id,
        "request_idempotency_key": key,
        "shoal_receipt_id": None,
        "accounting": {
            "usage_record": {"status": "unreported", "reason": "included_in_chatgpt_subscription"},
            "funding_source": {"status": "reported", "value": "chatgpt_subscription"},
        },
        "pricing": None,
        "model": requested_model,
        "checkpoint": None,
        "turn": result["id"],
        "step": step["step"],
        "messages": messages,
        "function_calls": calls,
        "usage": _summable_usage(result.get("usage")),
        "fixture": fixture,
        "history_verified": False,
    }


def _summable_usage(usage: object) -> dict[str, object] | None:
    """Keep scalar/map token counters compatible with Rust's UsageTally (drops array/attribution blobs)."""
    if not isinstance(usage, Mapping):
        return None
    cleaned = _summable_map(usage)
    if not cleaned:
        return None
    inp, out = cleaned.get("input_tokens"), cleaned.get("output_tokens")
    if "total_tokens" not in cleaned and type(inp) is int and type(out) is int:
        cleaned["total_tokens"] = inp + out
    return cleaned


def _summable_map(mapping: Mapping[str, object]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in mapping.items():
        if key == "attribution":
            continue
        if value is None or isinstance(value, bool) or (isinstance(value, int) and value >= 0):
            out[key] = value
        elif isinstance(value, Mapping):
            nested = _summable_map(value)
            if nested:
                out[key] = nested
    return out


def infer_step(
    step: Mapping[str, object],
    *,
    on_event=None,
    resolve_auth: Callable[[], CodexAuth] | None = None,
    admit_auth: Callable[[CodexAuth], _Release | None] | None = None,
) -> dict[str, object]:
    """Resolve local Codex OAuth credentials and execute one stateless step."""
    from .provider_fault import Code, Fault, ProviderFault, exception_fault

    try:
        auth = read_auth() if resolve_auth is None else resolve_auth()
    except shoal.ShoalError as error:
        fault = exception_fault(error)
        if fault.code is Code.SIGNED_OUT:
            raise ProviderFault(replace(fault, stage="admission")) from error
        raise
    current = read_auth if resolve_auth is None else resolve_auth

    def check_session() -> _Release | None:
        # A delayed retry must still belong to the original session.
        if current() != auth:
            if admit_auth is not None:
                raise ProviderFault(Fault(Code.ACCESS_DENIED, "ChatGPT sign-in changed before sending.", stage="admission"))
            raise shoal.ShoalError("codex_auth_changed")
        return admit_auth(auth) if admit_auth is not None else None

    return request_step(step, auth=auth, on_event=on_event, before_send=check_session)
