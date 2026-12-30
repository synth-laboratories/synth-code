"""Persistent user-level preference and concise status line for default-on side agents (SYN-6645)."""

from __future__ import annotations

import argparse
import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import edition
from .agent_accounts import ACCOUNTS
from .side_model_bindings import (
    DEFAULT_SIDE_PROVIDER,
    SIDE_AGENT_ROLES,
    SIDE_MODEL_BINDINGS_FILENAME,
    SIDE_MODEL_BINDINGS_SCHEMA,
    SIDE_MODEL_PROVIDERS,
    SideAgentsPreferenceError,
    SideModelBinding,
    SideModelScope,
    SideModelScopeKind,
    TokenCounts,
    Usage,
    UsageKind,
    atomic_write_json,
    clear_side_model_binding,
    combine_usage,
    format_decimal_usd,
    load_side_model_bindings,
    read_regular_file,
    read_side_role_usage_from_journal,
    reject_json_constant,
    require_built_in_model,
    resolve_side_model_binding,
    set_side_model_binding,
    summarize_usage_cost,
    usage_from_step_receipt,
    usage_from_turn_result,
    validate_state_dir,
)

if TYPE_CHECKING:
    from synth_code_plugins._sdk.contracts import Activation

__all__ = [
    "ALWAYS_ON_PACKS",
    "DEFAULT_ON_PACKS",
    "DEFAULT_SIDE_PROVIDER",
    "PREFERENCE_FILENAME",
    "PREFERENCE_SCHEMA",
    "SIDE_AGENT_ROLES",
    "SIDE_MODEL_BINDINGS_FILENAME",
    "SIDE_MODEL_BINDINGS_SCHEMA",
    "SIDE_MODEL_PROVIDERS",
    "SideAgentsPreference",
    "SideAgentsPreferenceError",
    "SideModelBinding",
    "SideModelScope",
    "SideModelScopeKind",
    "TokenCounts",
    "Usage",
    "UsageKind",
    "apply_to_starter_profile",
    "clear_side_model_binding",
    "combine_usage",
    "current_app_version",
    "default_manifest_activation",
    "default_preference_state_dir",
    "format_side_agents_status",
    "load_side_agents_preference",
    "load_side_model_bindings",
    "parsers",
    "preference_state_dir_for",
    "read_side_role_usage_from_journal",
    "resolve_pack_activation",
    "resolve_side_model_binding",
    "run_cli",
    "set_side_agents_enabled",
    "set_side_model_binding",
    "usage_from_step_receipt",
    "usage_from_turn_result",
]

PREFERENCE_FILENAME = "side-agents-preference.json"
PREFERENCE_SCHEMA = "synth.side-agents-preference.v1"
ALWAYS_ON_PACKS: tuple[str, ...] = ("core",)
DEFAULT_ON_PACKS: tuple[str, ...] = ("subagents", "glyph", "tanha", "pressure")
_SIDE_AGENT_PACK = "subagents"
_LEGACY_OFF_PACKS = frozenset({"glyph", "pressure", "subagents", "tanha"})

_DISTRIBUTION = "synth-code"
_EXPECTED_KEYS = frozenset({"schema", "enabled", "disabled_packs", "updated_at", "app_version", "updated_by"})
_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*\Z", re.ASCII)


@dataclass(frozen=True, slots=True)
class SideAgentsPreference:
    """User-level toggle persisted across sessions and upgrades."""

    schema: str
    enabled: bool
    disabled_packs: tuple[str, ...]
    updated_at: str | None
    app_version: str
    updated_by: str
    persisted: bool

    def pack_enabled(self, pack: str) -> bool:
        """Whether a `default_on` pack starts active under this preference."""
        return (self.enabled or pack != _SIDE_AGENT_PACK) and pack not in self.disabled_packs

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "enabled": self.enabled,
            "disabled_packs": list(self.disabled_packs),
            "updated_at": self.updated_at,
            "app_version": self.app_version,
            "updated_by": self.updated_by,
        }


def default_preference_state_dir() -> Path:
    """Private per-user state root, kept outside per-version installs and pack caches."""
    override = os.environ.get("SYNTH_CODE_STATE_DIR")
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / _DISTRIBUTION
    return Path.home() / ".local" / "state" / _DISTRIBUTION


def preference_state_dir_for(session_state: Path | None) -> Path:
    """Resolve the preference directory for a session/daemon state directory."""
    if session_state is None:
        return default_preference_state_dir()
    candidate = Path(session_state)
    try:
        validate_state_dir(candidate, create=False)
    except FileNotFoundError:
        return default_preference_state_dir()
    try:
        os.lstat(candidate / PREFERENCE_FILENAME)
    except FileNotFoundError:
        return default_preference_state_dir()
    except OSError as error:
        raise SideAgentsPreferenceError(
            "preference_unreadable", f"unable to inspect preference path: {error}"
        ) from error
    return candidate


def saved_side_models_for(session_state: Path | None) -> tuple[SideModelBinding, ...]:
    """Read legacy workspace bindings with user preferences taking precedence per scope."""
    root = default_preference_state_dir()
    bindings = load_side_model_bindings(root)
    if session_state is None or Path(session_state).resolve() == root.resolve():
        return bindings
    user_keys = {(row.provider, row.scope) for row in bindings}
    legacy = load_side_model_bindings(session_state)
    return (*bindings, *(row for row in legacy if (row.provider, row.scope) not in user_keys))


def default_manifest_activation(pack: str) -> Activation:
    """Declared default activation mode matching bundled `plugin.toml` manifests."""
    from synth_code_plugins._sdk.contracts import Activation

    if pack in ALWAYS_ON_PACKS:
        return Activation.ALWAYS
    if pack in DEFAULT_ON_PACKS:
        return Activation.DEFAULT_ON
    return Activation.EXPLICIT


def current_app_version() -> str:
    """Resolve the active Synth Code version from package metadata or an adjacent Git checkout."""
    checkout = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if (checkout.parent / ".git").exists() and checkout.is_file():
        data = tomllib.loads(checkout.read_text(encoding="utf-8"))
        version = data.get("project", {}).get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    try:
        return metadata.version(_DISTRIBUTION)
    except metadata.PackageNotFoundError as error:
        raise SideAgentsPreferenceError(
            "app_version_unavailable",
            f"distribution metadata missing for {_DISTRIBUTION!r}",
        ) from error


def _parse_payload(raw: bytes) -> SideAgentsPreference:
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=reject_json_constant)
    except SideAgentsPreferenceError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SideAgentsPreferenceError("preference_corrupt", f"invalid JSON: {error}") from error
    if not isinstance(document, dict) or document.keys() != _EXPECTED_KEYS:
        raise SideAgentsPreferenceError("preference_corrupt", "preference object keys do not match schema")
    schema, enabled, disabled_raw = document["schema"], document["enabled"], document["disabled_packs"]
    updated_at, app_version, updated_by = document["updated_at"], document["app_version"], document["updated_by"]
    if schema != PREFERENCE_SCHEMA:
        raise SideAgentsPreferenceError("preference_schema_invalid", f"unsupported schema {schema!r}")
    if type(enabled) is not bool:
        raise SideAgentsPreferenceError("preference_corrupt", "`enabled` must be a boolean")
    if not isinstance(disabled_raw, list) or any(
        type(item) is not str or _PACK_ID_RE.fullmatch(item) is None for item in disabled_raw
    ):
        raise SideAgentsPreferenceError("preference_corrupt", "`disabled_packs` must be a list of pack identifiers")
    if len(set(disabled_raw)) != len(disabled_raw):
        raise SideAgentsPreferenceError("preference_corrupt", "`disabled_packs` contains duplicates")
    if type(updated_at) is not str or not updated_at.strip():
        raise SideAgentsPreferenceError("preference_corrupt", "`updated_at` must be an ISO-8601 string")
    try:
        datetime.fromisoformat(updated_at)
    except ValueError as error:
        raise SideAgentsPreferenceError("preference_corrupt", "`updated_at` must be a valid ISO-8601 timestamp") from error
    if type(app_version) is not str or not app_version.strip():
        raise SideAgentsPreferenceError("preference_corrupt", "`app_version` must be a non-empty string")
    if updated_by != "owner":
        raise SideAgentsPreferenceError("preference_corrupt", "`updated_by` must be 'owner'")
    # Older clients generated this entire list from a single side-agent toggle.
    if not enabled and set(disabled_raw) == _LEGACY_OFF_PACKS:
        disabled_raw = [_SIDE_AGENT_PACK]
    return SideAgentsPreference(schema, enabled, tuple(disabled_raw), updated_at, app_version, updated_by, True)


def load_side_agents_preference(state_dir: Path | None = None) -> SideAgentsPreference:
    """Read the persisted preference, defaulting to enabled when absent and failing closed otherwise."""
    default = SideAgentsPreference(PREFERENCE_SCHEMA, True, (), None, "", "default", False)
    root = default_preference_state_dir() if state_dir is None else Path(state_dir)
    try:
        validate_state_dir(root, create=False)
    except FileNotFoundError:
        return default
    raw = read_regular_file(root / PREFERENCE_FILENAME, prefix="preference")
    return default if raw is None else _parse_payload(raw)


def set_side_agents_enabled(
    state_dir: Path | None,
    enabled: bool,
    *,
    app_version: str | None = None,
) -> SideAgentsPreference:
    """Atomically persist the owner toggle for the side-agent roles (`0o600`)."""
    if type(enabled) is not bool:
        raise SideAgentsPreferenceError("preference_invalid", "`enabled` must be a boolean")
    version = current_app_version() if app_version is None else app_version
    if type(version) is not str or not version.strip():
        raise SideAgentsPreferenceError("preference_invalid", "`app_version` must be a non-empty string")
    root = validate_state_dir(default_preference_state_dir() if state_dir is None else Path(state_dir), create=True)
    preference = SideAgentsPreference(
        schema=PREFERENCE_SCHEMA,
        enabled=enabled,
        disabled_packs=() if enabled else (_SIDE_AGENT_PACK,),
        updated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        app_version=version.strip(),
        updated_by="owner",
        persisted=True,
    )
    atomic_write_json(root, PREFERENCE_FILENAME, preference.to_payload(), prefix="preference")
    return preference


def resolve_pack_activation(
    pack: str,
    activation: Activation,
    *,
    state_dir: Path | None = None,
    committed_enabled: bool | None = None,
) -> bool:
    """Resolve effective activation: `always` stays on, committed per-run state wins, then `default_on`."""
    from synth_code_plugins._sdk.contracts import Activation

    if not isinstance(activation, Activation):
        raise SideAgentsPreferenceError("activation_invalid", f"unknown activation {activation!r}")
    if activation is Activation.ALWAYS:
        return True
    if committed_enabled is not None:
        if type(committed_enabled) is not bool:
            raise SideAgentsPreferenceError("committed_state_invalid", "`committed_enabled` must be a boolean")
        return committed_enabled
    if activation is Activation.DEFAULT_ON:
        return load_side_agents_preference(state_dir).pack_enabled(pack)
    return False


def apply_to_starter_profile(
    profile: Mapping[str, Any],
    *,
    state_dir: Path | None = None,
    respect_explicit_key: bool = False,
) -> dict[str, Any]:
    """Apply the persisted side-agents preference to a fresh starter profile.

    An explicit persisted opt-out overrides a packaged starter profile's `"subagents": "on"`
    unless `respect_explicit_key=True`.
    """
    resolved = dict(profile)
    if not edition.side_agents_shipped(edition.BUILD_EDITION):
        return resolved
    preference = load_side_agents_preference(state_dir)
    enabled = preference.pack_enabled("subagents")
    if "subagents" in resolved and (respect_explicit_key or not (preference.persisted and not enabled)):
        return resolved
    resolved["subagents"] = "on" if enabled else "off"
    resolved["advisor"] = enabled
    return resolved


def _format_cost(*, cost_usd_major: Decimal | float | None, cost_micros: int | None) -> str:
    if cost_usd_major is not None and cost_micros is not None:
        raise SideAgentsPreferenceError("status_cost_ambiguous", "specify at most one of cost_usd_major or cost_micros")
    if cost_usd_major is None and cost_micros is None:
        return "n/a"
    if cost_micros is not None:
        if type(cost_micros) is not int or cost_micros < 0:
            raise SideAgentsPreferenceError("status_cost_invalid", "`cost_micros` must be a non-negative int")
        return format_decimal_usd(Decimal(cost_micros).scaleb(-6))
    if type(cost_usd_major) is bool or not isinstance(cost_usd_major, (Decimal, int, float)):
        raise SideAgentsPreferenceError("status_cost_invalid", "`cost_usd_major` must be numeric")
    amount = Decimal(str(cost_usd_major))
    if not amount.is_finite() or amount < 0:
        raise SideAgentsPreferenceError("status_cost_invalid", "`cost_usd_major` must be finite and >= 0")
    return format_decimal_usd(amount)


def format_side_agents_status(
    preference: SideAgentsPreference,
    *,
    cost_usd_major: Decimal | float | None = None,
    cost_micros: int | None = None,
    roles: tuple[str, ...] = SIDE_AGENT_ROLES,
    role_usage: Mapping[str, Usage] | None = None,
    role_bindings: Mapping[str, SideModelBinding] | None = None,
) -> str:
    """Return one concise status line; unmeasured cost never renders as `$0.00`."""
    if cost_usd_major is None and cost_micros is None and role_usage is not None:
        cost_label, _ = summarize_usage_cost(role_usage)
    else:
        cost_label = _format_cost(cost_usd_major=cost_usd_major, cost_micros=cost_micros)
    if not preference.enabled:
        suffix = " · /side-agents on" if role_usage is None and role_bindings is None else ""
        return f"side-agents: off · cost: {cost_label}{suffix}"
    parts: list[str] = []
    for role in roles:
        label = f"{role}={role_bindings[role].model}" if role_bindings and role in role_bindings else role
        if role_usage and role in role_usage:
            label = f"{label} ({role_usage[role].render()})"
        parts.append(label)
    suffix = " · /side-agents off" if role_usage is None and role_bindings is None else ""
    return f"side-agents: on ({', '.join(parts)}) · cost: {cost_label}{suffix}"


def parsers(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--state", dest="side_agents_state", type=Path, default=argparse.SUPPRESS)
    actions = sub.add_subparsers(dest="side_agents_action", required=True)
    for action in ("on", "off", "status"):
        command = actions.add_parser(action)
        command.add_argument("--state", dest="side_agents_state", type=Path, default=argparse.SUPPRESS)
        command.add_argument("--json", dest="as_json", action="store_true")
    model_cmd = actions.add_parser("model")
    model_cmd.add_argument("--state", dest="side_agents_state", type=Path, default=argparse.SUPPRESS)
    model_cmd.add_argument("scope")
    model_cmd.add_argument("model")
    model_cmd.add_argument("--provider", default=DEFAULT_SIDE_PROVIDER)
    model_cmd.add_argument("--effort", default=None)
    model_cmd.add_argument("--json", dest="as_json", action="store_true")


def run_cli(
    args: Mapping[str, Any],
    *,
    state_dir: Path | None = None,
    journal_state: Path | None = None,
    run: str | None = None,
) -> str:
    sub_state = args.get("side_agents_state")
    if state_dir is not None and sub_state is not None and Path(state_dir).resolve() != Path(sub_state).resolve():
        raise SideAgentsPreferenceError("state_dir_conflict", "conflicting --state arguments")
    effective_state = Path(sub_state) if sub_state is not None else state_dir
    action = args["side_agents_action"]
    if action == "on":
        preference = set_side_agents_enabled(effective_state, True)
    elif action == "off":
        preference = set_side_agents_enabled(effective_state, False)
    elif action == "status":
        preference = load_side_agents_preference(effective_state)
    elif action == "model":
        provider_arg = args.get("provider", DEFAULT_SIDE_PROVIDER)
        provider = {
            **{account.key: account.provider for account in ACCOUNTS},
            "reflection": "reflection-subscription",
        }.get(provider_arg, provider_arg)
        require_built_in_model(provider, args["model"])
        set_side_model_binding(effective_state, args["scope"], provider, args["model"], args.get("effort"))
        preference = load_side_agents_preference(effective_state)
    else:
        raise SideAgentsPreferenceError("side_agents_action_invalid", f"unknown action {action!r}")
    root = default_preference_state_dir() if effective_state is None else Path(effective_state)
    journal_usage = read_side_role_usage_from_journal(journal_state or root, run=run)
    persisted_bindings = (
        saved_side_models_for(journal_state)
        if effective_state is None
        else load_side_model_bindings(root)
    )
    resolved_bindings: dict[str, SideModelBinding] | None = None
    if persisted_bindings:
        active_provider = persisted_bindings[-1].provider
        resolved_bindings = {
            role: resolve_side_model_binding(role, active_provider, persisted=persisted_bindings)
            for role in SIDE_AGENT_ROLES
        }
    status_line = format_side_agents_status(preference, role_usage=journal_usage or None, role_bindings=resolved_bindings)
    if args.get("as_json"):
        _, reported_cost = summarize_usage_cost(journal_usage)
        return json.dumps(
            {
                **preference.to_payload(),
                "persisted": preference.persisted,
                "roles": list(SIDE_AGENT_ROLES),
                "cost_usd_major": reported_cost,
                "usage": {role: usage.to_payload() for role, usage in journal_usage.items()},
                "model_bindings": [binding.to_payload() for binding in persisted_bindings],
                "status_line": status_line,
            },
            sort_keys=True,
        )
    return status_line
