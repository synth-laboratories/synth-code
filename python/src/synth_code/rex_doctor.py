"""Preflight diagnostics for Synth Code's Rex integration (`synth-code rex doctor`)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from .limits import LIMITS
from .omission import clip_chars
from .redact import redact
from .rex_client_ops import (
    RexApiCaller,
    RexClientError,
    RexSchemaCapabilities,
    _parse_rex_cli_error,
    get_apple_privacy_status,
    inspect_server_capabilities_via_help_all,
)
from .rex_environment import Reach, rex_environment
from .rex_lua import (
    _MODULE,
    _SHIPPED_DIGEST_RE,
    _is_unmodified_shipped_module,
    _stamp_shipped_module,
)
from .rex_protocol import scrub_osc7577_env
from .rex_view import (
    RexServerCapabilities,
    detect_rex_server_capabilities,
    supports_floating_layers,
    supports_idempotent_split,
)

DOCTOR_SCHEMA = "synth-code.rex-doctor.v1"
CheckStatus = Literal["ok", "warn", "fail"]

_REQUIRE_SYNTH_CODE_RE = re.compile(
    r"""\brequire\s*(?:\(\s*["']synth_code["']\s*\)|["']synth_code["'])"""
)
_REX_TEXT_API_REV_RE = re.compile(r"\bapi:\s*revision\s+(\d+)\b", re.IGNORECASE)
_UV_DIR_TIMEOUT_SECONDS = LIMITS.rex_doctor_uv_seconds
_REX_VERSION_TIMEOUT_SECONDS = LIMITS.rex_doctor_version_seconds


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Single structured diagnostic check emitted by `synth-code rex doctor`."""

    name: str
    status: CheckStatus
    summary: str
    remedy: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
        }
        if self.remedy is not None:
            payload["remedy"] = self.remedy
        if self.details:
            payload["details"] = dict(self.details)
        return payload


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregate report for `synth-code rex doctor`."""

    checks: tuple[DoctorCheck, ...]

    @property
    def ok(self) -> bool:
        return all(check.status != "fail" for check in self.checks)

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    @property
    def status(self) -> CheckStatus:
        if any(check.status == "fail" for check in self.checks):
            return "fail"
        if any(check.status == "warn" for check in self.checks):
            return "warn"
        return "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DOCTOR_SCHEMA,
            "ok": self.ok,
            "status": self.status,
            "exit_code": self.exit_code,
            "checks": [check.to_dict() for check in self.checks],
        }

    def format_text(self) -> str:
        lines: list[str] = []
        tags = {"ok": "OK", "warn": "WARN", "fail": "FAIL"}
        for check in self.checks:
            lines.append(f"[{tags[check.status]}] {check.name}: {check.summary}")
            if check.remedy:
                lines.append(f"  remedy: {check.remedy}")
        failed = sum(1 for check in self.checks if check.status == "fail")
        warned = sum(1 for check in self.checks if check.status == "warn")
        passed = sum(1 for check in self.checks if check.status == "ok")
        lines.append(
            f"Summary: {passed} ok, {warned} warn, {failed} fail (exit {self.exit_code})"
        )
        return "\n".join(lines)


def _normalize_dir(path: str | Path) -> str:
    expanded = Path(path).expanduser()
    try:
        return str(expanded.resolve())
    except OSError:
        return os.path.normpath(str(expanded))


def _path_dirs(env: Mapping[str, str]) -> set[str]:
    raw = env.get("PATH", "")
    return {_normalize_dir(entry) for entry in raw.split(os.pathsep) if entry}


def _uv_tool_bin_dir(
    env: Mapping[str, str],
    *,
    runner: Callable[..., Any] | None = None,
) -> Path | None:
    uv_bin = shutil.which("uv", path=env.get("PATH"))
    if not uv_bin:
        return None
    run_cmd = subprocess.run if runner is None else runner
    try:
        proc = run_cmd(
            [uv_bin, "tool", "dir", "--bin", "--no-config"],  # A project folder names no setting here.
            env=scrub_osc7577_env(env),
            capture_output=True,
            text=True,
            timeout=_UV_DIR_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or "").strip()
    return Path(output).expanduser() if output else None


def check_cli_path(
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    argv0: str | None = None,
) -> DoctorCheck:
    """Verify `synth-code` is discoverable on PATH so Rex Lua actions can invoke it."""
    source_env = os.environ if env is None else env
    path_dirs = _path_dirs(source_env)
    on_path_bin = shutil.which("synth-code", path=source_env.get("PATH"))
    uv_bin_dir = _uv_tool_bin_dir(source_env, runner=runner)
    uv_bin_on_path = (
        _normalize_dir(uv_bin_dir) in path_dirs if uv_bin_dir is not None else None
    )

    resolved_cli: Path | None = None
    if on_path_bin:
        resolved_cli = Path(on_path_bin)
    else:
        candidates: list[Path] = []
        if uv_bin_dir is not None:
            candidates.append(uv_bin_dir / "synth-code")
        candidates.append(Path(sys.executable).parent / "synth-code")
        raw_argv0 = sys.argv[0] if argv0 is None else argv0
        if raw_argv0 and Path(raw_argv0).name == "synth-code":
            candidates.append(Path(raw_argv0))
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                resolved_cli = candidate
                break

    details: dict[str, Any] = {
        "cli_path": str(resolved_cli) if resolved_cli is not None else None,
        "parent_dir": str(resolved_cli.parent) if resolved_cli is not None else None,
        "on_path": False,
        "uv_tool_bin_dir": str(uv_bin_dir) if uv_bin_dir is not None else None,
        "uv_tool_bin_on_path": uv_bin_on_path,
    }

    if resolved_cli is None:
        remedy = "Install synth-code and add its bin directory to PATH."
        if uv_bin_dir is not None and not uv_bin_on_path:
            remedy = (
                f"Install synth-code and add {uv_bin_dir} to PATH "
                "(for example with 'uv tool update-shell')."
            )
        return DoctorCheck(
            name="cli_path",
            status="fail",
            summary="synth-code executable was not found on PATH.",
            remedy=remedy,
            details=details,
        )

    parent_on_path = (
        _normalize_dir(resolved_cli.parent) in path_dirs
        or (on_path_bin is not None and _normalize_dir(Path(on_path_bin).parent) in path_dirs)
    )
    details["on_path"] = parent_on_path
    if not parent_on_path:
        remedy = (
            f'Add "{resolved_cli.parent}" to PATH so Rex Lua actions can invoke synth-code.'
        )
        if uv_bin_dir is not None and _normalize_dir(resolved_cli.parent) == _normalize_dir(uv_bin_dir):
            remedy = (
                f'Add uv tool bin dir "{uv_bin_dir}" to PATH '
                "(for example with 'uv tool update-shell')."
            )
        return DoctorCheck(
            name="cli_path",
            status="fail",
            summary=f"synth-code found at {resolved_cli}, but {resolved_cli.parent} is not on PATH.",
            remedy=remedy,
            details=details,
        )

    if uv_bin_dir is not None and not uv_bin_on_path and (uv_bin_dir / "synth-code").is_file():
        return DoctorCheck(
            name="cli_path",
            status="warn",
            summary=(
                f"synth-code resolved at {resolved_cli}, but uv tool bin dir "
                f"{uv_bin_dir} (which also contains synth-code) is not on PATH."
            ),
            remedy=f'Add "{uv_bin_dir}" to PATH or run "uv tool update-shell".',
            details=details,
        )

    return DoctorCheck(
        name="cli_path",
        status="ok",
        summary=f"synth-code is on PATH at {resolved_cli}.",
        details=details,
    )


def _discover_fallback_rex_path() -> str | None:
    for candidate in (
        Path.home()
        / "Library"
        / "Application Support"
        / "com.superlogical.rex"
        / "RexServer"
        / "Versions"
        / "Current"
        / "Rex Server.app"
        / "Contents"
        / "MacOS"
        / "rex",
        Path("/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"),
        Path("/Applications/Rex.app/Contents/MacOS/rex"),
        Path.home() / "Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex",
        Path.home() / "Applications/Rex.app/Contents/MacOS/rex",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def check_rex_binary(
    *,
    rex_bin: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> tuple[DoctorCheck, str | None]:
    """Verify the `rex` binary is discoverable and report `rex version`."""
    source_env = os.environ if env is None else env
    resolved = rex_bin or shutil.which("rex", path=source_env.get("PATH"))
    if not resolved:
        hint_path = _discover_fallback_rex_path()
        remedy = "Install Rex for macOS and add the `rex` CLI to PATH."
        if hint_path is not None:
            remedy = f'Add "{Path(hint_path).parent}" to PATH so `rex` is discoverable.'
        return (
            DoctorCheck(
                name="rex_binary",
                status="fail",
                summary="rex CLI binary was not found on PATH.",
                remedy=remedy,
                details={"path": None, "hint_path": hint_path},
            ),
            None,
        )

    run_cmd = subprocess.run if runner is None else runner
    clean_env = rex_environment(source_env, reach=Reach.SERVER)
    rex_version: str | None = None
    api_revision: int | None = None

    try:
        proc = run_cmd(
            [resolved, "version", "--json"],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=_REX_VERSION_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (
            DoctorCheck(
                name="rex_binary",
                status="fail",
                summary=f"`{resolved} version` timed out.",
                remedy="Verify the installed Rex binary responds to `rex version`.",
                details={"path": resolved},
            ),
            resolved,
        )
    except OSError as error:
        return (
            DoctorCheck(
                name="rex_binary",
                status="fail",
                summary=f"Could not execute `{resolved}`: {error}.",
                remedy="Reinstall Rex and ensure the `rex` CLI binary is executable.",
                details={"path": resolved},
            ),
            None,
        )

    if proc.returncode == 0:
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            raw_ver = parsed.get("rex_version") or parsed.get("version")
            if isinstance(raw_ver, str) and raw_ver:
                rex_version = raw_ver
            raw_rev = parsed.get("api_revision")
            if type(raw_rev) is int and raw_rev >= 0:
                api_revision = raw_rev
    else:
        # Older Rex builds may not support `--json` on `rex version`.
        try:
            fallback = run_cmd(
                [resolved, "version"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=_REX_VERSION_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return (
                DoctorCheck(
                    name="rex_binary",
                    status="fail",
                    summary=f"`{resolved} version` failed: {error}.",
                    remedy="Verify the installed Rex CLI works cleanly.",
                    details={"path": resolved},
                ),
                resolved,
            )
        if fallback.returncode != 0:
            reason = clip_chars(
                (fallback.stderr or fallback.stdout or "").strip(),
                LIMITS.rex_lua_refusal_reason_chars,
            )
            return (
                DoctorCheck(
                    name="rex_binary",
                    status="fail",
                    summary=f"`rex version` exited with status {fallback.returncode}: {reason or 'error'}.",
                    remedy="Verify the installed Rex CLI binary and permissions.",
                    details={"path": resolved, "returncode": fallback.returncode},
                ),
                resolved,
            )
        text_lines = [line.strip() for line in (fallback.stdout or "").splitlines() if line.strip()]
        if text_lines:
            rex_version = text_lines[0].removeprefix("rex ").strip() or text_lines[0]
        match = _REX_TEXT_API_REV_RE.search(fallback.stdout or "")
        if match:
            api_revision = int(match.group(1))

    version_desc = rex_version or "unknown version"
    rev_desc = f" (API revision {api_revision})" if api_revision is not None else ""
    return (
        DoctorCheck(
            name="rex_binary",
            status="ok",
            summary=f"Found rex {version_desc}{rev_desc} at {resolved}.",
            details={
                "path": resolved,
                "rex_version": rex_version,
                "api_revision": api_revision,
            },
        ),
        resolved,
    )


def _resolve_server_endpoint(server: str | None, env: Mapping[str, str]) -> str | None:
    if server is not None:
        return server
    explicit = env.get("REX_SERVER")
    if explicit:
        return explicit
    sock = env.get("REX_SOCKET")
    if sock:
        return sock if sock.startswith("unix://") else f"unix://{sock}"
    return None


def _make_doctor_api_caller(
    *,
    rex_path: str,
    server: str | None,
    env: Mapping[str, str],
    runner: Callable[..., Any] | None,
    timeout: float,
) -> RexApiCaller:
    run_cmd = subprocess.run if runner is None else runner
    probe_env = rex_environment(env, reach=Reach.SERVER if server is None else Reach.NAMED)
    base = [rex_path, "--autostart=false"]
    if server is not None:
        base.extend(["-S", server])

    def _call(method: str, params: Mapping[str, Any] | None) -> Mapping[str, Any]:
        argv = [*base, "api", "call", method]
        if params is not None and len(params) > 0:
            argv.append(json.dumps(dict(params), separators=(",", ":")))
        try:
            proc = run_cmd(
                argv,
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RexClientError(
                "timeout",
                method,
                f"Rex API call {method} timed out after {timeout:g}s",
                method=method,
            ) from exc
        except OSError as exc:
            raise RexClientError(
                "rex_unavailable",
                method,
                f"Rex CLI unavailable for {method}: {exc}",
                method=method,
            ) from exc
        if proc.returncode != 0:
            raise _parse_rex_cli_error(
                method, proc.returncode, proc.stderr or proc.stdout or ""
            )
        raw = (proc.stdout or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise RexClientError(
                "invalid_response",
                method,
                f"Rex API call {method} returned non-JSON output",
                method=method,
            ) from exc
        if not isinstance(parsed, dict):
            raise RexClientError(
                "invalid_response",
                method,
                f"Rex API call {method} returned non-object JSON",
                method=method,
            )
        return parsed

    return _call


def _server_details_from_schema(
    schema_caps: RexSchemaCapabilities,
    *,
    endpoint: str | None,
) -> dict[str, Any]:
    idempotent_methods = sorted(schema_caps.idempotent_creation_methods)
    idempotent_split = "session.new_split" in schema_caps.idempotent_creation_methods
    new_layer = (
        "session.new_layer" in schema_caps.methods
        or schema_caps.supports_floating_layers
    )
    float_block = (
        "session.float_block" in schema_caps.methods
        or schema_caps.supports_floating_layers
    )
    detach_block = schema_caps.supports_detach_block
    return {
        "reachable": True,
        "endpoint": endpoint,
        "rex_version": schema_caps.rex_version,
        "api_revision": schema_caps.api_revision,
        "platform": schema_caps.platform,
        "capability_source": schema_caps.source,
        "idempotent_split": idempotent_split,
        "idempotent_creation_methods": idempotent_methods,
        "floating_layers": schema_caps.supports_floating_layers,
        "detach_block": detach_block,
        "focus_history": schema_caps.supports_focus_history,
        "undo_close": schema_caps.supports_undo_close,
        "privacy_status": schema_caps.supports_privacy_status,
        "block_creators": {
            creator: list(methods)
            for creator, methods in sorted(schema_caps.block_creators.items())
        },
        "floating_layer_methods": {
            "session.new_layer": new_layer,
            "session.float_block": float_block,
            "session.detach_block": detach_block,
        },
    }


def check_rex_server(
    *,
    rex_path: str | None,
    server: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> DoctorCheck:
    """Query a running Rex server via `help.all` for version, API revision, and live capabilities."""
    source_env = os.environ if env is None else env
    endpoint = _resolve_server_endpoint(server, source_env)
    if not rex_path:
        return DoctorCheck(
            name="rex_server",
            status="warn",
            summary="Skipped Rex server check because the rex binary is unavailable.",
            remedy="Install Rex and re-run `synth-code rex doctor`.",
            details={"reachable": False, "endpoint": endpoint},
        )

    timeout = LIMITS.rex_view_cli_timeout_seconds
    api_caller = _make_doctor_api_caller(
        rex_path=rex_path,
        server=endpoint,
        env=source_env,
        runner=runner,
        timeout=timeout,
    )
    schema_caps: RexSchemaCapabilities | None = None
    try:
        schema_caps = inspect_server_capabilities_via_help_all(
            server=endpoint,
            caller=api_caller,
            timeout=timeout,
        )
    except RexClientError:
        schema_caps = None

    if schema_caps is not None:
        details = _server_details_from_schema(schema_caps, endpoint=endpoint)
        idempotent = bool(details["idempotent_split"])
        floating = bool(details["floating_layers"])
        ver = schema_caps.rex_version or "unknown"
        rev = schema_caps.api_revision
        split_note = (
            f"supported ({len(details['idempotent_creation_methods'])} creation methods)"
            if idempotent
            else "no repeat-safe key"
        )
        float_note = "supported" if floating else "not offered"
        return DoctorCheck(
            name="rex_server",
            status="ok",
            summary=(
                f"Connected to Rex server {ver} (API revision {rev}; "
                f"source: {schema_caps.source}; "
                f"idempotent creation: {split_note}; "
                f"native floating layers: {float_note})."
            ),
            details=details,
        )

    # Fallback for older Rex servers that lack `server.version` and `help.all`.
    caps: RexServerCapabilities = detect_rex_server_capabilities(
        server=endpoint,
        rex_bin=rex_path,
        env=source_env,
        timeout=timeout,
        runner=runner,
    )
    if not caps.reachable:
        return DoctorCheck(
            name="rex_server",
            status="warn",
            summary="No running Rex server detected.",
            remedy="Start Rex (or run `rex server start`) to verify live server capabilities.",
            details=caps.to_dict(),
        )

    idempotent = supports_idempotent_split(caps)
    floating = supports_floating_layers(caps)
    ver = caps.rex_version or "unknown"
    rev = caps.api_revision if caps.api_revision is not None else "unknown"
    split_note = "supported" if idempotent else "no repeat-safe key"
    float_note = "supported" if floating else "not offered"
    fallback_details = {
        **caps.to_dict(),
        "platform": caps.raw.get("platform") if isinstance(caps.raw.get("platform"), str) else None,
        "capability_source": "whoami",
        "idempotent_creation_methods": [],
        "detach_block": caps.detach_block,
        "focus_history": False,
        "undo_close": False,
        "privacy_status": False,
        "block_creators": {},
    }
    return DoctorCheck(
        name="rex_server",
        status="ok",
        summary=(
            f"Connected to Rex server {ver} (API revision {rev}; "
            f"idempotent session.new_split: {split_note}; "
            f"native floating layers: {float_note})."
        ),
        details=fallback_details,
    )


def _normalize_platform(platform: str | None) -> str:
    raw = sys.platform if platform is None else platform
    return "darwin" if raw.startswith("darwin") else raw


def _sanitize_error_reason(text: str) -> str:
    redacted, _ = redact(text)
    home_str = str(Path.home())
    if home_str and home_str in redacted:
        redacted = redacted.replace(home_str, "~")
    return clip_chars(redacted.strip(), LIMITS.rex_lua_refusal_reason_chars) or "unavailable"


def check_macos_privacy(
    *,
    rex_path: str | None,
    server: str | None = None,
    server_reachable: bool | None = None,
    supports_privacy_status: bool | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> DoctorCheck:
    """Query macOS privacy permissions via `server.apple.privacy_status` without leaking home paths."""
    source_env = os.environ if env is None else env
    effective_platform = _normalize_platform(platform)
    if effective_platform != "darwin":
        return DoctorCheck(
            name="macos_privacy",
            status="ok",
            summary="macOS privacy permission check skipped on non-macOS platform.",
            details={
                "supported": False,
                "status": "unsupported",
                "reason": "non_macos",
                "services": {},
                "responsible_path": None,
            },
        )

    if not rex_path:
        return DoctorCheck(
            name="macos_privacy",
            status="warn",
            summary="Skipped macOS privacy check because the rex binary is unavailable.",
            remedy="Install Rex and re-run `synth-code rex doctor`.",
            details={
                "supported": False,
                "status": "unsupported",
                "reason": "rex_unavailable",
                "services": {},
                "responsible_path": None,
            },
        )

    if server_reachable is False:
        return DoctorCheck(
            name="macos_privacy",
            status="warn",
            summary="Skipped macOS privacy check because no running Rex server was detected.",
            remedy="Start Rex (or run `rex server start`) to inspect macOS privacy permissions.",
            details={
                "supported": False,
                "status": "unsupported",
                "reason": "server_offline",
                "services": {},
                "responsible_path": None,
            },
        )

    if supports_privacy_status is False:
        return DoctorCheck(
            name="macos_privacy",
            status="ok",
            summary="Connected Rex server does not expose `server.apple.privacy_status`.",
            details={
                "supported": False,
                "status": "unsupported",
                "reason": "unsupported",
                "services": {},
                "responsible_path": None,
            },
        )

    endpoint = _resolve_server_endpoint(server, source_env)
    timeout = LIMITS.rex_view_cli_timeout_seconds
    api_caller = _make_doctor_api_caller(
        rex_path=rex_path,
        server=endpoint,
        env=source_env,
        runner=runner,
        timeout=timeout,
    )
    try:
        result = get_apple_privacy_status(
            server=endpoint,
            caller=api_caller,
            platform=effective_platform,
            timeout=timeout,
        )
    except RexClientError as exc:
        reason = _sanitize_error_reason(str(exc))
        return DoctorCheck(
            name="macos_privacy",
            status="warn",
            summary=f"Could not inspect macOS privacy permissions: {reason}.",
            remedy="Start a local Rex server and re-run `synth-code rex doctor`.",
            details={
                "supported": False,
                "status": "unavailable",
                "reason": exc.code,
                "services": {},
                "responsible_path": None,
            },
        )

    if not result.get("supported"):
        reason = str(result.get("reason") or "unsupported")
        status: CheckStatus = (
            "ok"
            if reason in {"non_macos", "method_not_found", "not_found", "unsupported"}
            else "warn"
        )
        remedy = (
            "Connect to a local Rex Unix socket to inspect macOS privacy permissions."
            if reason == "local_socket_required"
            else None
        )
        return DoctorCheck(
            name="macos_privacy",
            status=status,
            summary=f"macOS privacy status unavailable ({reason}).",
            remedy=remedy,
            details=dict(result),
        )

    services = dict(result.get("services") or {})
    granted = sorted(k for k, v in services.items() if v == "granted")
    denied = sorted(k for k, v in services.items() if v == "denied")
    not_determined = sorted(k for k, v in services.items() if v == "not_determined")
    unknown = sorted(k for k, v in services.items() if v == "unknown")
    details: dict[str, Any] = {
        "supported": True,
        "status": result.get("status", "ok"),
        "services": services,
        "granted": granted,
        "denied": denied,
        "not_determined": not_determined,
        "responsible_path": result.get("responsible_path"),
    }
    if unknown:
        details["unknown"] = unknown

    summary = (
        f"macOS privacy permissions: {len(granted)} granted, "
        f"{len(denied)} denied, {len(not_determined)} not_determined."
    )
    if denied:
        return DoctorCheck(
            name="macos_privacy",
            status="warn",
            summary=summary,
            remedy=(
                f"Review denied macOS privacy permissions ({', '.join(denied)}) in "
                "System Settings > Privacy & Security if needed."
            ),
            details=details,
        )
    return DoctorCheck(
        name="macos_privacy",
        status="ok",
        summary=summary,
        details=details,
    )


def _resolve_config_paths(
    config_dir: Path | None,
    env: Mapping[str, str],
) -> tuple[Path, Path]:
    if config_dir is not None:
        cfg_dir = Path(config_dir).expanduser()
        return cfg_dir, cfg_dir / "init.lua"
    explicit = env.get("REX_CONFIG")
    if explicit:
        init_path = Path(explicit).expanduser().absolute()
        return init_path.parent, init_path
    base = env.get("XDG_CONFIG_HOME")
    cfg_dir = (Path(base).expanduser() if base else Path.home() / ".config") / "rex"
    return cfg_dir, cfg_dir / "init.lua"


def _bundled_lua_bytes() -> bytes:
    from .rex_selection import ENABLED

    raw = files("synth_code").joinpath(_MODULE).read_bytes()
    if ENABLED:
        raw = raw.replace(
            b"local selection_enabled = false", b"local selection_enabled = true"
        )
    return raw


def _init_loads_synth_code(init_path: Path) -> tuple[bool, bool]:
    """Return `(init_exists, loads_synth_code)` ignoring Lua single-line comments."""
    try:
        info = os.lstat(init_path)
    except FileNotFoundError:
        return False, False
    if not stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        return False, False
    try:
        text = init_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, False
    for line in text.splitlines():
        code_part = line.split("--", 1)[0]
        if _REQUIRE_SYNTH_CODE_RE.search(code_part):
            return True, True
    return True, False


def check_lua_module(
    *,
    config_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[DoctorCheck, Path]:
    """Verify `synth_code.lua` SHA-256 against the bundled module and `init.lua` require."""
    source_env = os.environ if env is None else env
    cfg_dir, init_path = _resolve_config_paths(config_dir, source_env)
    module_path = cfg_dir / _MODULE
    bundled_raw = _bundled_lua_bytes()
    bundled_stamped = _stamp_shipped_module(bundled_raw)
    bundled_sha256 = hashlib.sha256(bundled_raw).hexdigest()
    init_exists, init_loads = _init_loads_synth_code(init_path)

    details: dict[str, Any] = {
        "config_dir": str(cfg_dir),
        "module_path": str(module_path),
        "installed": False,
        "module_state": "missing",
        "installed_sha256": None,
        "bundled_sha256": bundled_sha256,
        "init_path": str(init_path),
        "init_exists": init_exists,
        "init_loads_module": init_loads,
    }

    try:
        info = os.lstat(module_path)
    except FileNotFoundError:
        remedy = "Run `synth-code rex setup` to install synth_code.lua"
        if not init_loads:
            remedy += f' and add require("synth_code") to {init_path}.'
        else:
            remedy += "."
        return (
            DoctorCheck(
                name="lua_module",
                status="fail",
                summary=f"{_MODULE} is missing from {cfg_dir}.",
                remedy=remedy,
                details=details,
            ),
            init_path,
        )

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        details["module_state"] = "invalid"
        return (
            DoctorCheck(
                name="lua_module",
                status="fail",
                summary=f"{module_path} must be a regular file (symlinks are refused).",
                remedy=f"Remove {module_path} and run `synth-code rex setup`.",
                details=details,
            ),
            init_path,
        )

    existing = module_path.read_bytes()
    details["installed"] = True
    match = _SHIPPED_DIGEST_RE.match(existing)
    body = existing[match.end() :] if match is not None else existing
    installed_body_sha256 = hashlib.sha256(body).hexdigest()
    details["installed_sha256"] = installed_body_sha256

    if existing == bundled_stamped or installed_body_sha256 == bundled_sha256:
        module_state = "match"
    elif _is_unmodified_shipped_module(existing):
        module_state = "outdated"
    else:
        module_state = "modified"
    details["module_state"] = module_state

    if module_state == "match" and init_loads:
        return (
            DoctorCheck(
                name="lua_module",
                status="ok",
                summary=(
                    f"{_MODULE} matches bundled SHA-256 ({bundled_sha256[:12]}) "
                    f'and {init_path.name} loads require("synth_code").'
                ),
                details=details,
            ),
            init_path,
        )

    notes: list[str] = []
    remedies: list[str] = []
    if module_state == "outdated":
        notes.append(
            f"{_MODULE} is outdated (installed {installed_body_sha256[:12]} != bundled {bundled_sha256[:12]})"
        )
        remedies.append("Run `synth-code rex setup` to upgrade synth_code.lua.")
    elif module_state == "modified":
        notes.append(
            f"{_MODULE} has local modifications (installed {installed_body_sha256[:12]} != bundled {bundled_sha256[:12]})"
        )
        remedies.append(
            "Review local edits or run `synth-code rex setup --force` to back up and refresh synth_code.lua."
        )
    else:
        notes.append(f"{_MODULE} matches bundled SHA-256 ({bundled_sha256[:12]})")

    if not init_exists:
        notes.append(f"{init_path} does not exist")
        remedies.append(f'Create {init_path} containing require("synth_code").')
    elif not init_loads:
        notes.append(f'{init_path.name} does not load require("synth_code")')
        remedies.append(f'Add require("synth_code") to {init_path}.')

    return (
        DoctorCheck(
            name="lua_module",
            status="warn",
            summary="; ".join(notes) + ".",
            remedy=" ".join(remedies),
            details=details,
        ),
        init_path,
    )


def check_rex_config(
    *,
    rex_path: str | None,
    init_path: Path,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> DoctorCheck:
    """Run `rex config check` with a bounded timeout to validate Synth Code actions and OSC 7577 rules."""
    source_env = os.environ if env is None else env
    if not rex_path:
        return DoctorCheck(
            name="rex_config_check",
            status="warn",
            summary="Skipped rex config check because the rex binary is unavailable.",
            remedy="Install Rex and re-run `synth-code rex doctor`.",
            details={"path": str(init_path)},
        )
    if not init_path.is_file():
        return DoctorCheck(
            name="rex_config_check",
            status="warn",
            summary=f"Skipped rex config check because {init_path} does not exist.",
            remedy=f'Create {init_path} with require("synth_code") and re-run `synth-code rex doctor`.',
            details={"path": str(init_path), "exists": False},
        )

    run_cmd = subprocess.run if runner is None else runner
    clean_env = rex_environment(source_env, reach=Reach.SERVER)
    timeout = LIMITS.rex_lua_api_call_timeout_seconds
    try:
        proc = run_cmd(
            [rex_path, "--autostart=false", "config", "check", "--json", str(init_path)],
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DoctorCheck(
            name="rex_config_check",
            status="fail",
            summary=f"`rex config check` timed out after {timeout}s.",
            remedy=f"Inspect {init_path} for blocking or slow startup logic.",
            details={"path": str(init_path)},
        )
    except OSError as error:
        return DoctorCheck(
            name="rex_config_check",
            status="fail",
            summary=f"Could not run `rex config check`: {error}.",
            remedy="Verify the installed Rex CLI binary.",
            details={"path": str(init_path)},
        )

    # Older Rex builds might not accept `--json` on `rex config check`.
    if proc.returncode != 0 and "unknown flag" in (proc.stderr or "").lower():
        try:
            plain = run_cmd(
                [rex_path, "--autostart=false", "config", "check", str(init_path)],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return DoctorCheck(
                name="rex_config_check",
                status="fail",
                summary=f"`rex config check` failed: {error}.",
                remedy=f"Run `rex config check {init_path}` to inspect configuration errors.",
                details={"path": str(init_path)},
            )
        if plain.returncode != 0:
            reason = clip_chars(
                (plain.stderr or plain.stdout or "").strip(),
                LIMITS.rex_lua_refusal_reason_chars,
            )
            return DoctorCheck(
                name="rex_config_check",
                status="fail",
                summary=f"`rex config check` reported errors: {reason or 'config error'}.",
                remedy=f"Fix Lua errors reported by `rex config check {init_path}`.",
                details={"path": str(init_path), "returncode": plain.returncode},
            )
        return DoctorCheck(
            name="rex_config_check",
            status="ok",
            summary=f"`rex config check` passed for {init_path}.",
            details={"path": str(init_path)},
        )

    parsed: dict[str, Any] | None = None
    try:
        raw_obj = json.loads(proc.stdout or "")
        if isinstance(raw_obj, dict):
            parsed = raw_obj
    except ValueError:
        parsed = None

    diagnostics = parsed.get("diagnostics") if isinstance(parsed, dict) else None
    diag_list = diagnostics if isinstance(diagnostics, list) else []

    if proc.returncode != 0:
        first_diag = ""
        if diag_list:
            first = diag_list[0]
            first_diag = (
                str(first.get("message") or first)
                if isinstance(first, Mapping)
                else str(first)
            )
        reason = clip_chars(
            first_diag or (proc.stderr or proc.stdout or "").strip(),
            LIMITS.rex_lua_refusal_reason_chars,
        )
        return DoctorCheck(
            name="rex_config_check",
            status="fail",
            summary=f"`rex config check` failed: {reason or 'configuration error'}.",
            remedy=f"Fix Lua configuration errors reported by `rex config check {init_path}`.",
            details={
                "path": str(init_path),
                "returncode": proc.returncode,
                "diagnostics": diag_list,
            },
        )

    if parsed is None:
        return DoctorCheck(
            name="rex_config_check",
            status="ok",
            summary=f"`rex config check` passed for {init_path}.",
            details={"path": str(init_path)},
        )

    raw_actions = parsed.get("actions")
    action_names = [
        item.get("name") if isinstance(item, Mapping) else item
        for item in (raw_actions if isinstance(raw_actions, list) else [])
    ]
    synth_actions = sorted(
        name for name in action_names if isinstance(name, str) and name.startswith("synth_code_")
    )

    raw_rules = parsed.get("resume_rules")
    rule_names = [
        item.get("name") if isinstance(item, Mapping) else item
        for item in (raw_rules if isinstance(raw_rules, list) else [])
    ]
    synth_rules = sorted(
        name for name in rule_names if isinstance(name, str) and name.startswith("synth-code")
    )

    details = {
        "path": str(init_path),
        "synth_actions": synth_actions,
        "synth_resume_rules": synth_rules,
        "diagnostics": diag_list,
    }

    if not synth_actions or not synth_rules:
        missing_parts: list[str] = []
        if not synth_actions:
            missing_parts.append("Synth Code actions")
        if not synth_rules:
            missing_parts.append("OSC 7577 resume trust rules")
        return DoctorCheck(
            name="rex_config_check",
            status="warn",
            summary=(
                f"`rex config check` succeeded, but did not register {' or '.join(missing_parts)}."
            ),
            remedy=f'Ensure {init_path} loads require("synth_code") and run `synth-code rex setup`.',
            details=details,
        )

    if diag_list:
        return DoctorCheck(
            name="rex_config_check",
            status="warn",
            summary=(
                f"`rex config check` loaded {len(synth_actions)} Synth Code actions and "
                f"{len(synth_rules)} OSC 7577 resume rules with {len(diag_list)} warning(s)."
            ),
            remedy=f"Run `rex config check {init_path}` to review config warnings.",
            details=details,
        )

    return DoctorCheck(
        name="rex_config_check",
        status="ok",
        summary=(
            f"`rex config check` passed ({len(synth_actions)} Synth Code actions, "
            f"{len(synth_rules)} OSC 7577 resume rules)."
        ),
        details=details,
    )


def run_doctor(
    *,
    config_dir: Path | None = None,
    server: str | None = None,
    rex_bin: str | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
) -> DoctorReport:
    """Run all Synth Code Rex integration preflight checks."""
    cli_check = check_cli_path(env=env, runner=runner)
    rex_check, resolved_rex = check_rex_binary(rex_bin=rex_bin, env=env, runner=runner)
    server_check = check_rex_server(
        rex_path=resolved_rex,
        server=server,
        env=env,
        runner=runner,
    )
    lua_check, init_path = check_lua_module(config_dir=config_dir, env=env)
    config_check = check_rex_config(
        rex_path=resolved_rex,
        init_path=init_path,
        env=env,
        runner=runner,
    )
    server_reachable = bool(server_check.details.get("reachable", False))
    supports_privacy = (
        bool(server_check.details.get("privacy_status"))
        if server_reachable and "privacy_status" in server_check.details
        else None
    )
    server_platform = server_check.details.get("platform")
    privacy_check = check_macos_privacy(
        rex_path=resolved_rex,
        server=server,
        server_reachable=server_reachable,
        supports_privacy_status=supports_privacy,
        platform=server_platform if isinstance(server_platform, str) else None,
        env=env,
        runner=runner,
    )
    return DoctorReport(
        checks=(cli_check, rex_check, server_check, lua_check, config_check, privacy_check)
    )
