"""First-class ChatGPT / Codex subscription provider over the v3 stepped Responses wire.

Reads OAuth credentials exclusively from ``~/.codex/auth.json`` (or ``$CODEX_HOME/auth.json``)
written by ``codex login``. Never reads or accepts ``OPENAI_API_KEY`` or API-key credentials.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib import error, request

from . import shoal
from .limits import LIMITS
from .provider_frames import AdapterBudgets

__all__ = [
    "CHATGPT_CODEX_ORIGIN",
    "CHATGPT_WHAM_USAGE_URL",
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "EFFORTS",
    "MODELS",
    "PROVIDER_ID",
    "CodexAuth",
    "auth_path",
    "infer_step",
    "login",
    "read_auth",
    "request_step",
    "status",
    "step_body",
]

PROVIDER_ID = "chatgpt-subscription"
CHATGPT_CODEX_ORIGIN = "https://chatgpt.com/backend-api/codex"
CHATGPT_WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "medium"
MODELS: tuple[str, ...] = (
    "gpt-6.2-sol",
    "gpt-6.1-terra",
    "gpt-6-luna",
    "gpt-5.4",
    "gpt-5.3-codex",
    "gpt-5.2-codex",
    "gpt-5-mini",
)
EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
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
    access_token: str
    account_id: str | None
    plan: str | None
    path: Path


def auth_path() -> Path:
    configured = os.environ.get("CODEX_HOME")
    base = Path(configured).expanduser() if configured else Path.home() / ".codex"
    return base / "auth.json"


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


def _plan_from_jwt(token: object) -> str | None:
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
    if not isinstance(claims, Mapping):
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
    target = (path or auth_path()).expanduser()
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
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
    access_token = next(
        (
            token
            for candidate in (tokens.get("access_token"), doc.get("access_token"), oauth.get("access_token"))
            if (token := _clean_token(candidate)) is not None
        ),
        None,
    )
    if access_token is None:
        raise shoal.ShoalError("codex_auth_missing")
    account_id = next(
        (
            cleaned
            for candidate in (tokens.get("account_id"), doc.get("account_id"), oauth.get("account_id"))
            if (cleaned := _clean_token(candidate)) is not None
        ),
        None,
    )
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


def _probe_usage(auth: CodexAuth, *, opener=None) -> tuple[str | None, str | None]:
    headers = {
        "Authorization": f"Bearer {auth.access_token}",
        "Accept": "application/json",
        "Originator": "synth-code",
    }
    if auth.account_id:
        headers["ChatGPT-Account-Id"] = auth.account_id
    req = request.Request(CHATGPT_WHAM_USAGE_URL, headers=headers, method="GET")
    try:
        with (opener or shoal.opener()).open(req, timeout=LIMITS.account_http_timeout_seconds) as response:
            payload = json.loads(response.read(LIMITS.account_http_response_bytes_max + 1).decode("utf-8"))
    except (OSError, ValueError, error.URLError):
        return auth.plan, None
    if not isinstance(payload, Mapping):
        return auth.plan, None
    plan = (
        _format_plan(payload.get("plan_type") or payload.get("chatgpt_plan_type") or payload.get("plan"))
        or auth.plan
    )
    rate_limit = payload.get("rate_limit")
    if not isinstance(rate_limit, Mapping):
        return plan, None
    parts = [
        part
        for key, label in (("primary_window", "5h"), ("secondary_window", "wk"))
        if (part := _format_window(rate_limit.get(key), label)) is not None
    ]
    return plan, " · ".join(parts) if parts else None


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
        return AccountStatus("Auth invalid", (("Cause", exc.code),))
    plan, windows = _probe_usage(auth) if probe_usage else (auth.plan, None)
    details: list[tuple[str, str]] = [("Plan", plan or "ChatGPT subscription")]
    if windows:
        details.append(("Allowance", windows))
    details.append(("Model", DEFAULT_MODEL))
    return AccountStatus("Connected", tuple(details))


def login() -> str:
    """Run ``codex login`` interactively, suspending curses if active."""
    binary = shutil.which("codex")
    if binary is None:
        return "Install the Codex CLI (`codex login`) to connect your ChatGPT subscription"
    import curses

    suspended = False
    try:
        curses.def_prog_mode()
        curses.endwin()
        suspended = True
    except curses.error:
        suspended = False
    try:
        done = subprocess.run([binary, "login"], check=False)
        if done.returncode != 0:
            return f"Codex sign-in failed (exit {done.returncode})"
        return status(probe_usage=False).state
    except KeyboardInterrupt:
        return "Codex sign-in canceled"
    finally:
        if suspended:
            curses.reset_prog_mode()


def step_body(step: Mapping[str, object]) -> dict[str, object]:
    """Validate a v3 step frame and produce the ChatGPT Codex Responses API request body."""
    if step.get("provider") != PROVIDER_ID:
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"provider is not {PROVIDER_ID}",
        )
    model = step.get("model") or DEFAULT_MODEL
    if not isinstance(model, str) or model not in MODELS:
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"model {model!r} is not supported by {PROVIDER_ID}",
        )
    effort = step.get("effort")
    if effort is not None and (not isinstance(effort, str) or effort not in EFFORTS):
        raise shoal.StepInvalid(
            shoal.StepInvalidCode.STEP_REQUEST_INVALID,
            f"effort {effort!r} is not supported by {PROVIDER_ID}",
        )
    body = shoal.step_body({**step, "provider": shoal.STEP_MODEL}, stream=True, effort=None)
    body["model"] = model
    body["store"] = False
    body["stream"] = True
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    # ChatGPT's /backend-api/codex/responses rejects max_output_tokens and max_tool_calls.
    body.pop("max_output_tokens", None)
    body.pop("max_tool_calls", None)
    # OpenAI Responses strict mode rejects optional properties omitted from `required`
    # (used by Synth Code built-in and pack tool schemas); the runtime validates every call strictly.
    if isinstance(body.get("tools"), list):
        body["tools"] = [
            {**tool, "strict": False} if isinstance(tool, Mapping) and tool.get("type") == "function" else tool
            for tool in body["tools"]
        ]
    return body


def _post(
    body: Mapping[str, object],
    *,
    origin: str,
    auth: CodexAuth,
    opener,
    budgets: AdapterBudgets,
    on_event=None,
) -> Mapping[str, object]:
    url = origin.rstrip("/") + "/responses"
    headers = {
        "Authorization": f"Bearer {auth.access_token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Originator": "synth-code",
    }
    if auth.account_id:
        headers["ChatGPT-Account-Id"] = auth.account_id
    req = request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with opener.open(req, timeout=shoal.SOCKET_IDLE_TIMEOUT_SECONDS) as response:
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
                on_event,
                line_bytes=budgets.provider_line_bytes,
                stream_bytes=budgets.adapter_stdout_bytes,
            )
    except error.HTTPError as exc:
        raw = exc.read(65_536)
        code = shoal.refusal_code(raw)
        if exc.code in (401, 403) and code in (
            None,
            "untyped_http_error",
            "unauthorized",
            "invalid_token",
            "token_expired",
        ):
            code = "codex_auth_expired"
        elif exc.code == 429 and code in (None, "untyped_http_error"):
            code = "usage_limit_reached"
        raise shoal.ShoalError(code or f"http_{exc.code}", status=exc.code) from exc
    if not isinstance(result, Mapping):
        raise shoal.ShoalError("invalid_response")
    return result


def request_step(
    step: Mapping[str, object],
    *,
    auth: CodexAuth,
    origin: str = CHATGPT_CODEX_ORIGIN,
    opener=None,
    on_event=None,
    fixture: bool = False,
) -> dict[str, object]:
    """Execute one stateless v3 step against the ChatGPT Codex Responses endpoint."""
    budgets = AdapterBudgets.resolve(step)
    body = step_body(step)
    role = shoal.StepRole(step["role"])
    key = shoal.step_idempotency_key(step["identity"], step["step"])
    result = _post(
        body,
        origin=origin,
        auth=auth,
        opener=opener or shoal.opener(),
        budgets=budgets,
        on_event=on_event,
    )
    messages = shoal.step_messages(result)
    calls = shoal.function_calls(result, tools_enabled=role.uses_tools or bool(step.get("tools")))
    if not messages and not calls:
        raise shoal.StepInvalid(shoal.StepInvalidCode.EMPTY_STEP_OUTPUT, "response carried no text and no function call")
    requested_model = str(body["model"])
    return {
        "provider": PROVIDER_ID,
        "organization": auth.account_id,
        "request_idempotency_key": key,
        "shoal_receipt_id": None,
        "accounting": {
            "usage_record": {"status": "unreported", "reason": "not_reported_by_shoal"},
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
    return cleaned or None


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


def infer_step(step: Mapping[str, object], *, on_event=None) -> dict[str, object]:
    """Resolve local Codex OAuth credentials and execute one stateless step."""
    auth = read_auth()
    return request_step(step, auth=auth, on_event=on_event)
