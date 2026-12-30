"""Headless CLI and `/notebook providers` subcommands for general provider/subscription setup."""

from __future__ import annotations

import getpass
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import notebook_provider_registry as registry
from .notebook_key_folders import key_places

__all__ = ("register_provider_cli", "run_provider_cli")

_IN_THE_APP = {"test": "Test", "confirm-key": "Use key"}


def register_provider_cli(subparsers: Any) -> None:
    """Attach `providers` subcommands under `synth-code notebook providers`."""
    p = subparsers.add_parser("providers", help="Configure custom API-key and subscription providers")
    sub = p.add_subparsers(dest="providers_action", required=True)

    sub.add_parser("presets", help="List built-in provider and subscription presets")
    sub.add_parser("list", help="List configured custom providers with passive readiness")

    cfg = sub.add_parser("configure", help="Add or update a provider from a preset or shared patterns")
    cfg.add_argument("--preset", default=None, help="Preset name (e.g. morph, reflection, openrouter, anthropic, openai)")
    cfg.add_argument("--id", dest="provider_id", default=None, help="Provider slug id")
    cfg.add_argument("--label", default=None, help="Display label")
    cfg.add_argument("--wire", dest="wire_pattern", default=None, help="openai_chat|openai_responses|anthropic_messages")
    cfg.add_argument("--auth", dest="auth_pattern", default=None, help="bearer_api_key|header_api_key|oauth_token_file|none")
    cfg.add_argument("--base-url", dest="base_url", default=None, help="HTTPS or loopback base URL")
    cfg.add_argument("--auth-header", dest="auth_header", default=None, help="Auth header name (e.g. Authorization, x-api-key)")
    cfg.add_argument("--model", dest="models", action="append", default=None, help="Model ID (repeatable)")
    cfg.add_argument("--default-model", dest="default_model", default=None, help="Default model ID")
    cfg.add_argument("--env-var", dest="env_var", default=None, help="Environment variable holding key/token")
    cfg.add_argument("--dotenv", dest="dotenv_path", default=None, help="Private 0600 .env file path")
    cfg.add_argument("--json-file", dest="json_file", default=None, help="Private 0600 JSON auth/subscription file path")
    cfg.add_argument("--json-path", dest="json_path", default=None, help="Dotted JSON key path to token")
    cfg.add_argument("--expires-json-path", dest="expires_json_path", default=None, help="Optional dotted JSON expiry path")
    cfg.add_argument("--secret-stdin", dest="secret_stdin", action="store_true", help="Read secret from stdin into owner 0600 store")
    cfg.add_argument("--delete-stored-key", action="store_true", help="Delete the key that is stored for another address")

    sec = sub.add_parser("set-secret", help="Store an API key or token privately (stdin or prompt; never argv)")
    sec.add_argument("provider_id", help="Configured provider ID")
    sec.add_argument("--stdin", dest="from_stdin", action="store_true", help="Read secret from stdin")

    prb = sub.add_parser("probe", help="Passive zero-network readiness check")
    prb.add_argument("provider_id", help="Configured provider ID")

    tst = sub.add_parser("test", help="Says where the live check is")
    tst.add_argument("provider_id", help="Configured provider ID")

    con = sub.add_parser("confirm-key", help="Says where a key is confirmed for the provider's address")
    con.add_argument("provider_id", help="Configured provider ID")

    rem = sub.add_parser("remove", help="Remove a configured provider")
    rem.add_argument("provider_id", help="Configured provider ID")
    rem.add_argument("--keep-secret", action="store_true", help="The stored key is always kept; delete-key deletes it")

    dlt = sub.add_parser("delete-key", help="Say where the key of a provider is stored, or delete it there")
    dlt.add_argument("provider_id", help="Provider ID")
    dlt.add_argument("--place", dest="places", action="append", default=None, help="Delete the key in this place (repeatable)")


def _build_sources(args: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    sources: list[dict[str, Any]] = []
    if args.get("env_var"):
        sources.append({"kind": "env", "env_var": args["env_var"]})
    if args.get("dotenv_path") and args.get("env_var"):
        sources.append({"kind": "dotenv_file", "path": args["dotenv_path"], "env_var": args["env_var"]})
    if args.get("json_file") and args.get("json_path"):
        src: dict[str, Any] = {"kind": "json_file", "path": args["json_file"], "json_path": args["json_path"]}
        if args.get("expires_json_path"):
            src["expires_json_path"] = args["expires_json_path"]
        sources.append(src)
    if sources or args.get("secret_stdin"):
        sources.append({"kind": "owner_secret"})
        return sources
    return None


def _read_secret(from_stdin: bool) -> str:
    if from_stdin or not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return getpass.getpass("API key / token: ").strip()


def _as_cli_refusal(error: registry.ProviderRegistryError) -> registry.ProviderRegistryError:
    """Wrap ProviderRegistryError as a typed CliInputError (exit 2) while preserving isinstance()."""
    main_cls = getattr(sys.modules.get("__main__"), "CliInputError", None)
    if isinstance(main_cls, type) and hasattr(main_cls, "payload"):
        cli_error_cls = main_cls
    else:
        from .cli_refusal import CliInputError

        cli_error_cls = CliInputError

    class _ProviderCliInputError(cli_error_cls, registry.ProviderRegistryError):  # type: ignore[misc,valid-type]
        def __init__(self, code: str, detail: str) -> None:
            cli_error_cls.__init__(self, code, detail or code)
            Exception.__init__(self, f"{code}: {detail}" if detail else code)

    return _ProviderCliInputError(error.code, error.detail)


def run_provider_cli(owner: Path, args: Mapping[str, Any]) -> int:
    """Execute one `notebook providers` command and print JSON."""
    action = str(args.get("providers_action") or "")
    try:
        if action == "presets":
            payload: dict[str, Any] = {
                "presets": registry.list_presets(),
                "wire_patterns": [w.value for w in registry.WirePattern],
                "auth_patterns": [a.value for a in registry.AuthPattern],
                "secret_sources": [s.value for s in registry.SecretSourceKind],
            }
        elif action == "list":
            items = registry.provider_rows(owner)
            payload = {"providers": items, "count": len(items), "network": False}
        elif action == "configure":
            cfg: dict[str, Any] = {
                "preset": args.get("preset"),
                "id": args.get("provider_id"),
                "label": args.get("label"),
                "wire_pattern": args.get("wire_pattern"),
                "auth_pattern": args.get("auth_pattern"),
                "base_url": args.get("base_url"),
                "auth_header": args.get("auth_header"),
                "models": args.get("models"),
                "default_model": args.get("default_model"),
                "delete_stored_key": bool(args.get("delete_stored_key")),
            }
            if (built := _build_sources(args)) is not None:
                cfg["credential_sources"] = built
            profile = registry.configure_provider(owner, cfg)
            secret_receipt = None
            if args.get("secret_stdin"):
                secret_receipt = registry.set_provider_secret(owner, profile.id, _read_secret(True))
            payload = {"provider": registry.probe_provider_passive(owner, profile), "secret": secret_receipt}
        elif action == "set-secret":
            pid = str(args["provider_id"])
            payload = registry.set_provider_secret(owner, pid, _read_secret(bool(args.get("from_stdin"))))
        elif action == "probe":
            profile = registry.get_provider(owner, str(args["provider_id"]))
            payload = {"provider": registry.probe_provider_passive(owner, profile)}
        elif action in _IN_THE_APP:
            # A program can answer a terminal, so a key leaves this Mac only after the owner's own click.
            raise registry.ProviderRegistryError(
                "provider_needs_the_app", f"{_IN_THE_APP[action]} in Synth Code, Agent access, Providers & keys")
        elif action == "remove":
            payload = registry.remove_provider(owner, str(args["provider_id"]))
        elif action == "delete-key":
            pid = str(args["provider_id"])
            payload = (registry.delete_provider_secret(owner, pid, places) if (places := args.get("places"))
                       else {"provider": pid, "places": key_places(owner, pid)})
        else:
            raise registry.ProviderRegistryError("unsupported_providers_action", action)
    except registry.ProviderRegistryError as error:
        raise _as_cli_refusal(error) from error
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0
