"""Synth OAuth lifecycle with Synth Code's product scopes, and account limits."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from synth_ai._auth_models import AuthStatus, DeviceAuthorization
    from synth_ai.environments import Environment


def product_token_path() -> Path:
    """Return Synth Code's isolated credential file path."""
    configured_file = os.environ.get("SYNTH_AUTH_FILE")
    if configured_file:
        return Path(configured_file).expanduser()
    configured_dir = os.environ.get("SYNTH_CONFIG_DIR")
    if configured_dir:
        return Path(configured_dir).expanduser() / "credentials.json"
    root = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return root / "synth-code" / "account" / "credentials.json"


def _sanitize_field(field: object) -> str:
    if field is None:
        return "Unknown"
    return json.dumps(str(field), ensure_ascii=True)[1:-1]


def _print_error(error: Exception, *, default_code: str) -> int:
    payload = {
        "code": getattr(error, "code", None) or default_code,
        "status": getattr(error, "status", None),
        "request_id": getattr(error, "request_id", None),
    }
    print(json.dumps(payload), file=sys.stderr)
    return 1


def _parse_environment(raw: str | None) -> Environment | None:
    if raw is None:
        return None
    from synth_ai.environments import Environment

    return Environment(raw)


def _add_target_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--environment", choices=("local", "staging", "prod"), default=None)
    parser.add_argument("--json", action="store_true")


def _no_browser(url: str) -> bool:
    return False


def _show_device_code(device: DeviceAuthorization) -> None:
    print(
        f"Open {device.verification_uri} and enter {device.user_code}",
        file=sys.stderr,
        flush=True,
    )
    if device.verification_uri_complete is not None:
        print(device.verification_uri_complete, file=sys.stderr, flush=True)


def _print_auth_status(status: AuthStatus, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(status.model_dump(mode="json")))
        return
    state = "authenticated" if status.authenticated else "not authenticated"
    print(f"Status\t{state}")
    print(f"Source\t{_sanitize_field(status.source)}")
    print(f"BaseURL\t{_sanitize_field(status.base_url)}")


def _run_login(arguments: Sequence[str]) -> int:
    from synth_ai import auth as sdk_auth
    from synth_ai.environments import resolve_base_url
    from synth_ai.errors import SynthError

    from . import oauth

    parser = argparse.ArgumentParser(prog="synth-code login")
    parser.add_argument("--device", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    _add_target_arguments(parser)
    args = parser.parse_args(arguments)
    try:
        base_url = resolve_base_url(args.base_url, _parse_environment(args.environment))
        # Synth Code's own flows request exactly SYNTH_CODE_OAUTH_SCOPES; the SDK's
        # login()/login_device() would request the SDK's default scope list instead.
        if args.device:
            oauth.login_device(sdk_auth, base_url, show=_show_device_code)
        else:
            oauth.login_pkce(
                sdk_auth,
                base_url,
                open_browser=_no_browser if args.no_browser else None,
            )
        status = sdk_auth.status(base_url)
    except SynthError as error:
        return _print_error(error, default_code="auth_login_failed")
    _print_auth_status(status, as_json=args.json)
    return 0


def _run_logout(arguments: Sequence[str]) -> int:
    from synth_ai import auth as sdk_auth
    from synth_ai.environments import resolve_base_url
    from synth_ai.errors import SynthError

    parser = argparse.ArgumentParser(prog="synth-code logout")
    _add_target_arguments(parser)
    args = parser.parse_args(arguments)
    try:
        base_url = resolve_base_url(args.base_url, _parse_environment(args.environment))
        sdk_auth.logout(base_url)
        status = sdk_auth.status(base_url)
    except SynthError as error:
        return _print_error(error, default_code="auth_logout_failed")
    _print_auth_status(status, as_json=args.json)
    return 0


def auth_status(arguments: Sequence[str]) -> int:
    from synth_ai import auth as sdk_auth
    from synth_ai.environments import resolve_base_url
    from synth_ai.errors import SynthError

    parser = argparse.ArgumentParser(prog="synth-code auth status")
    _add_target_arguments(parser)
    args = parser.parse_args(arguments)
    try:
        base_url = resolve_base_url(args.base_url, _parse_environment(args.environment))
        status = sdk_auth.status(base_url)
    except SynthError as error:
        return _print_error(error, default_code="auth_status_failed")
    _print_auth_status(status, as_json=args.json)
    return 0


def account_limits(arguments: Sequence[str]) -> int:
    from synth_ai import SynthClient
    from synth_ai.errors import SynthError

    parser = argparse.ArgumentParser(prog="synth-code account limits")
    _add_target_arguments(parser)
    args = parser.parse_args(arguments)
    try:
        with SynthClient(
            base_url=args.base_url,
            environment=_parse_environment(args.environment),
            retries=0,
        ) as client:
            value = client.account.limits()
    except SynthError as error:
        return _print_error(error, default_code="account_read_refused")
    if args.json:
        print(json.dumps({"source": "synth.account.limits", "limits": value.model_dump(mode="json")}))
    else:
        print("Resource\tMetric\tWindow\tCurrent\tCap\tUnit\tResetAt")
        for row in value.items:
            fields = [row.resource, row.metric, row.window, row.current, row.cap, row.unit, row.reset_at]
            print("\t".join(_sanitize_field(field) for field in fields))
    return 0


def main(arguments: Sequence[str]) -> int:
    previous_auth_file = os.environ.get("SYNTH_AUTH_FILE")
    previous_storage = os.environ.get("SYNTH_AUTH_STORAGE")
    if previous_storage not in {None, "file"}:
        raise ValueError("Synth Code supports file account storage")
    try:
        if previous_auth_file is None or previous_auth_file == "":
            os.environ["SYNTH_AUTH_FILE"] = str(product_token_path())
        os.environ["SYNTH_AUTH_STORAGE"] = "file"
        if not arguments:
            raise ValueError("Supported commands: login, logout, auth, account")
        command = arguments[0]
        if command == "login":
            return _run_login(arguments[1:])
        if command == "logout":
            return _run_logout(arguments[1:])
        if command == "auth":
            if len(arguments) < 2 or arguments[1] != "status":
                raise ValueError("Supported auth commands: status")
            return auth_status(arguments[2:])
        if command == "account":
            if len(arguments) < 2 or arguments[1] not in {"limits", "entitlements"}:
                raise ValueError("Supported account commands: limits, entitlements")
            return account_limits(arguments[2:])
        raise ValueError(f"Unsupported auth command: {command}")
    finally:
        for key, value in [
            ("SYNTH_AUTH_FILE", previous_auth_file),
            ("SYNTH_AUTH_STORAGE", previous_storage),
        ]:
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
