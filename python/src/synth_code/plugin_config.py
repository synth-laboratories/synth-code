"""Deterministic layered plugin configuration resolution (built-in -> user -> project -> session).

Follows fail-closed validation: unknown options, invalid types/ranges, symlinked config files,
and immutable/policy conflicts are never silently coerced or swallowed.
"""

from __future__ import annotations

import errno
import json
import math
import os
import stat
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

__all__ = [
    "DEFAULT_PLUGIN_CONFIG_SCHEMA",
    "LAYER_PRECEDENCE",
    "ConfigConflict",
    "ConfigDiagnostic",
    "ConfigDiagnosticCode",
    "ConfigLayer",
    "ConfigOptionSpec",
    "ConfigSchema",
    "ConfigValueType",
    "PluginConfigError",
    "ResolvedConfig",
    "load_plugin_config_file",
    "resolve_layered_config",
]

_CONFIG_MAX_BYTES = 64 * 1024


class ConfigLayer(StrEnum):
    """Configuration precedence layers from lowest to highest."""

    BUILT_IN = "built_in"
    USER = "user"
    PROJECT = "project"
    SESSION = "session"


LAYER_PRECEDENCE: tuple[ConfigLayer, ...] = (
    ConfigLayer.BUILT_IN,
    ConfigLayer.USER,
    ConfigLayer.PROJECT,
    ConfigLayer.SESSION,
)


class ConfigValueType(StrEnum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    STR = "str"
    STR_LIST = "list[str]"


class ConfigDiagnosticCode(StrEnum):
    UNSUPPORTED_OPTION = "unsupported_option"
    INVALID_OPTION_TYPE = "invalid_option_type"
    INVALID_OPTION_VALUE = "invalid_option_value"
    LAYER_NOT_ALLOWED = "layer_not_allowed"
    POLICY_CONFLICT = "policy_conflict"
    IMMUTABLE_OPTION = "immutable_option"
    CONFIG_UNREADABLE = "config_unreadable"
    CONFIG_CORRUPT = "config_corrupt"
    CONFIG_SYMLINK_REFUSED = "config_symlink_refused"


@dataclass(frozen=True, slots=True)
class ConfigOptionSpec:
    """Typed declaration for one supported plugin configuration option."""

    name: str
    value_type: ConfigValueType
    default: Any = None
    allowed_layers: frozenset[ConfigLayer] = frozenset(LAYER_PRECEDENCE)
    choices: tuple[Any, ...] | None = None
    min_value: int | float | None = None
    max_value: int | float | None = None
    owner_only: bool = False
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("config_option_name_required")
        if not self.allowed_layers:
            raise ValueError(f"config_option_layers_empty: {self.name}")


@dataclass(frozen=True, slots=True)
class ConfigSchema:
    """Closed schema of supported plugin options; unknown keys fail closed."""

    options: tuple[ConfigOptionSpec, ...]

    def __post_init__(self) -> None:
        names = [opt.name for opt in self.options]
        if len(names) != len(set(names)):
            raise ValueError("config_schema_duplicate_option")

    def by_name(self) -> dict[str, ConfigOptionSpec]:
        return {opt.name: opt for opt in self.options}

    def with_options(self, *extra: ConfigOptionSpec) -> ConfigSchema:
        merged = self.by_name()
        for option in extra:
            merged[option.name] = option
        return ConfigSchema(tuple(merged.values()))


DEFAULT_PLUGIN_CONFIG_SCHEMA = ConfigSchema(
    options=(
        ConfigOptionSpec(
            name="enabled",
            value_type=ConfigValueType.BOOL,
            default=False,
            description="Desired activation preference for the package.",
        ),
        ConfigOptionSpec(
            name="scope",
            value_type=ConfigValueType.STR,
            default="run",
            choices=("built_in", "user", "project", "run", "session", "thread"),
            description="Effective operational scope.",
        ),
        ConfigOptionSpec(
            name="timeout_seconds",
            value_type=ConfigValueType.INT,
            default=60,
            min_value=1,
            max_value=3600,
            description="Bounded dispatch timeout in seconds.",
        ),
        ConfigOptionSpec(
            name="max_concurrency",
            value_type=ConfigValueType.INT,
            default=2,
            min_value=1,
            max_value=64,
            description="Maximum concurrent operations for the package.",
        ),
        ConfigOptionSpec(
            name="log_level",
            value_type=ConfigValueType.STR,
            default="info",
            choices=("error", "warn", "info", "debug"),
            description="Structured diagnostic verbosity.",
        ),
        ConfigOptionSpec(
            name="network",
            value_type=ConfigValueType.BOOL,
            default=False,
            description="Whether outbound network access is requested (bounded by declared permissions).",
        ),
        ConfigOptionSpec(
            name="read_only",
            value_type=ConfigValueType.BOOL,
            default=True,
            description="Restrict package operations to read-only access.",
        ),
        ConfigOptionSpec(
            name="auto_start",
            value_type=ConfigValueType.BOOL,
            default=False,
            description="Start supporting services automatically when eligible and enabled.",
        ),
        ConfigOptionSpec(
            name="endpoint",
            value_type=ConfigValueType.STR,
            default="",
            owner_only=True,
            description="Owner-configured runtime or service endpoint.",
        ),
        ConfigOptionSpec(
            name="allowed_roots",
            value_type=ConfigValueType.STR_LIST,
            default=(),
            owner_only=True,
            description="Owner-configured filesystem root allowlist.",
        ),
    )
)


@dataclass(frozen=True, slots=True)
class ConfigDiagnostic:
    """Explicit failure or unsupported-option diagnostic from config resolution."""

    code: ConfigDiagnosticCode
    layer: ConfigLayer
    key: str | None
    detail: str

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code.value,
            "layer": self.layer.value,
            "key": self.key,
        }
        if not agent_facing:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True, slots=True)
class ConfigConflict:
    """Recorded conflict when a higher layer overrides or contradicts a lower layer/policy."""

    key: str
    lower_layer: ConfigLayer
    lower_value: Any
    higher_layer: ConfigLayer
    higher_value: Any
    winner: ConfigLayer
    kind: Literal["layer_override", "policy_conflict", "immutable_option"]
    detail: str

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "lower_layer": self.lower_layer.value,
            "higher_layer": self.higher_layer.value,
            "winner": self.winner.value,
            "kind": self.kind,
        }
        if not agent_facing:
            payload["lower_value"] = _json_safe(self.lower_value)
            payload["higher_value"] = _json_safe(self.higher_value)
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    """Deterministic merged configuration with explicit conflict and error reporting."""

    plugin_id: str
    values: Mapping[str, Any]
    sources: Mapping[str, ConfigLayer]
    conflicts: tuple[ConfigConflict, ...]
    unsupported_options: tuple[ConfigDiagnostic, ...]
    errors: tuple[ConfigDiagnostic, ...]
    owner_only_keys: frozenset[str] = frozenset()
    config_files: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.unsupported_options and not self.errors

    def to_dict(self, *, agent_facing: bool = False) -> dict[str, Any]:
        visible_values: dict[str, Any] = {}
        visible_sources: dict[str, str] = {}
        for key, value in sorted(self.values.items()):
            if agent_facing and key in self.owner_only_keys:
                continue
            visible_values[key] = _json_safe(value)
            if key in self.sources:
                visible_sources[key] = self.sources[key].value
        visible_conflicts = [
            conflict.to_dict(agent_facing=agent_facing)
            for conflict in self.conflicts
            if not (agent_facing and conflict.key in self.owner_only_keys)
        ]
        payload: dict[str, Any] = {
            "valid": self.valid,
            "values": visible_values,
            "sources": visible_sources,
            "conflicts": visible_conflicts,
            "unsupported_options": [
                item.to_dict(agent_facing=agent_facing) for item in self.unsupported_options
            ],
            "errors": [item.to_dict(agent_facing=agent_facing) for item in self.errors],
        }
        if not agent_facing:
            payload["config_files"] = list(self.config_files)
        return payload


class PluginConfigError(ValueError):
    """Fail-closed configuration error raised when strict resolution or mutation hits invalid config."""

    def __init__(
        self,
        code: str,
        plugin_id: str,
        diagnostics: Sequence[ConfigDiagnostic],
    ) -> None:
        self.code = code
        self.plugin_id = plugin_id
        self.diagnostics = tuple(diagnostics)
        summary = "; ".join(
            f"{d.layer.value}.{d.key or '<file>'}: {d.code.value} ({d.detail})"
            for d in self.diagnostics
        )
        super().__init__(f"{code} for {plugin_id}: {summary or 'invalid configuration'}")


def _json_safe(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return value


def _validate_value(
    spec: ConfigOptionSpec,
    layer: ConfigLayer,
    raw: Any,
) -> tuple[Any, ConfigDiagnostic | None]:
    vt = spec.value_type
    if vt is ConfigValueType.BOOL:
        if type(raw) is not bool:
            return None, ConfigDiagnostic(
                ConfigDiagnosticCode.INVALID_OPTION_TYPE,
                layer,
                spec.name,
                f"expected bool, got {type(raw).__name__}",
            )
        value: Any = raw
    elif vt is ConfigValueType.INT:
        if type(raw) is not int:
            return None, ConfigDiagnostic(
                ConfigDiagnosticCode.INVALID_OPTION_TYPE,
                layer,
                spec.name,
                f"expected int, got {type(raw).__name__}",
            )
        value = raw
    elif vt is ConfigValueType.FLOAT:
        if type(raw) is bool or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            return None, ConfigDiagnostic(
                ConfigDiagnosticCode.INVALID_OPTION_TYPE,
                layer,
                spec.name,
                f"expected finite number, got {type(raw).__name__}",
            )
        value = float(raw)
    elif vt is ConfigValueType.STR:
        if type(raw) is not str:
            return None, ConfigDiagnostic(
                ConfigDiagnosticCode.INVALID_OPTION_TYPE,
                layer,
                spec.name,
                f"expected str, got {type(raw).__name__}",
            )
        value = raw
    elif vt is ConfigValueType.STR_LIST:
        if not isinstance(raw, (list, tuple)) or any(type(item) is not str for item in raw):
            return None, ConfigDiagnostic(
                ConfigDiagnosticCode.INVALID_OPTION_TYPE,
                layer,
                spec.name,
                "expected list of strings",
            )
        value = tuple(raw)
    else:
        return None, ConfigDiagnostic(
            ConfigDiagnosticCode.INVALID_OPTION_TYPE,
            layer,
            spec.name,
            f"unrecognized schema type {vt!r}",
        )

    if spec.choices is not None and value not in spec.choices:
        return None, ConfigDiagnostic(
            ConfigDiagnosticCode.INVALID_OPTION_VALUE,
            layer,
            spec.name,
            f"value {value!r} not in allowed choices {list(spec.choices)!r}",
        )
    if spec.min_value is not None and value < spec.min_value:
        return None, ConfigDiagnostic(
            ConfigDiagnosticCode.INVALID_OPTION_VALUE,
            layer,
            spec.name,
            f"value {value!r} below minimum {spec.min_value!r}",
        )
    if spec.max_value is not None and value > spec.max_value:
        return None, ConfigDiagnostic(
            ConfigDiagnosticCode.INVALID_OPTION_VALUE,
            layer,
            spec.name,
            f"value {value!r} above maximum {spec.max_value!r}",
        )
    return value, None


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"disallowed JSON constant {token}")


def load_plugin_config_file(
    path: Path,
    layer: ConfigLayer,
    *,
    section_required: bool = False,
) -> tuple[dict[str, dict[str, Any]], tuple[ConfigDiagnostic, ...]]:
    """Read per-plugin config tables from a regular file (O_NOFOLLOW, bounded bytes).

    Returns ``(per_plugin_settings, diagnostics)``. Absent files return ``({}, ())``.
    Symlinks, non-regular files, oversized files, and corrupt TOML/JSON fail closed
    with explicit diagnostics instead of raising or silently returning defaults.
    """
    # Without O_NONBLOCK, opening a named pipe waits for a writer.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}, ()
    except OSError as error:
        if error.errno == errno.ELOOP:
            return {}, (
                ConfigDiagnostic(
                    ConfigDiagnosticCode.CONFIG_SYMLINK_REFUSED,
                    layer,
                    None,
                    f"refused symlinked config file: {path.name}",
                ),
            )
        return {}, (
            ConfigDiagnostic(
                ConfigDiagnosticCode.CONFIG_UNREADABLE,
                layer,
                None,
                f"unable to open config file ({type(error).__name__})",
            ),
        )
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return {}, (
                ConfigDiagnostic(
                    ConfigDiagnosticCode.CONFIG_CORRUPT,
                    layer,
                    None,
                    f"config path is not a regular file: {path.name}",
                ),
            )
        if info.st_size > _CONFIG_MAX_BYTES:
            return {}, (
                ConfigDiagnostic(
                    ConfigDiagnosticCode.CONFIG_CORRUPT,
                    layer,
                    None,
                    f"config file exceeds {_CONFIG_MAX_BYTES} bytes",
                ),
            )
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_CONFIG_MAX_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _CONFIG_MAX_BYTES:
        return {}, (
            ConfigDiagnostic(
                ConfigDiagnosticCode.CONFIG_CORRUPT,
                layer,
                None,
                f"config file exceeds {_CONFIG_MAX_BYTES} bytes",
            ),
        )
    try:
        text = raw.decode("utf-8")
        if path.suffix == ".json":
            doc = json.loads(text, parse_constant=_reject_json_constant)
        else:
            doc = tomllib.loads(text)
    except (UnicodeDecodeError, ValueError, tomllib.TOMLDecodeError) as error:
        return {}, (
            ConfigDiagnostic(
                ConfigDiagnosticCode.CONFIG_CORRUPT,
                layer,
                None,
                f"malformed config file {path.name}: {error}",
            ),
        )
    if not isinstance(doc, dict):
        return {}, (
            ConfigDiagnostic(
                ConfigDiagnosticCode.CONFIG_CORRUPT,
                layer,
                None,
                f"config root must be a table/object in {path.name}",
            ),
        )

    if section_required:
        raw_plugins = doc.get("plugins")
        if raw_plugins is None:
            return {}, ()
    else:
        raw_plugins = doc.get("plugins") if "plugins" in doc else doc

    if not isinstance(raw_plugins, dict):
        return {}, (
            ConfigDiagnostic(
                ConfigDiagnosticCode.CONFIG_CORRUPT,
                layer,
                "plugins",
                f"[plugins] section in {path.name} must be a table",
            ),
        )
    result: dict[str, dict[str, Any]] = {}
    diagnostics: list[ConfigDiagnostic] = []
    for plugin_id, table in raw_plugins.items():
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            diagnostics.append(
                ConfigDiagnostic(
                    ConfigDiagnosticCode.CONFIG_CORRUPT,
                    layer,
                    None,
                    "plugin config key must be a non-empty string",
                )
            )
            continue
        if not isinstance(table, dict):
            diagnostics.append(
                ConfigDiagnostic(
                    ConfigDiagnosticCode.CONFIG_CORRUPT,
                    layer,
                    plugin_id,
                    f"plugin config for {plugin_id!r} must be a table",
                )
            )
            continue
        result[plugin_id] = dict(table)
    return result, tuple(diagnostics)


def resolve_layered_config(
    plugin_id: str,
    *,
    schema: ConfigSchema = DEFAULT_PLUGIN_CONFIG_SCHEMA,
    built_in: Mapping[str, Any] | None = None,
    user: Mapping[str, Any] | None = None,
    project: Mapping[str, Any] | None = None,
    session: Mapping[str, Any] | None = None,
    immutable_keys: frozenset[str] = frozenset(),
    policy_constraints: Mapping[str, Any] | None = None,
    extra_errors: Sequence[ConfigDiagnostic] = (),
    config_files: Sequence[str] = (),
    strict: bool = False,
) -> ResolvedConfig:
    """Deterministically resolve built-in -> user -> project -> session settings for ``plugin_id``.

    Reports cross-layer overrides as explicit conflicts, records policy/immutable conflicts and
    unsupported options as fail-closed diagnostics, and never coerces unknown keys or types.
    """
    specs = schema.by_name()
    values: dict[str, Any] = {}
    sources: dict[str, ConfigLayer] = {}
    conflicts: list[ConfigConflict] = []
    unsupported: list[ConfigDiagnostic] = []
    errors: list[ConfigDiagnostic] = list(extra_errors)
    owner_only_keys = frozenset(opt.name for opt in schema.options if opt.owner_only)

    # Seed defaults at BUILT_IN layer.
    for opt in schema.options:
        if opt.default is not None:
            values[opt.name] = opt.default
            sources[opt.name] = ConfigLayer.BUILT_IN

    layer_inputs: tuple[tuple[ConfigLayer, Mapping[str, Any] | None], ...] = (
        (ConfigLayer.BUILT_IN, built_in),
        (ConfigLayer.USER, user),
        (ConfigLayer.PROJECT, project),
        (ConfigLayer.SESSION, session),
    )

    for layer, raw_map in layer_inputs:
        if not raw_map:
            continue
        for key in sorted(raw_map):
            raw_value = raw_map[key]
            spec = specs.get(key)
            if spec is None:
                unsupported.append(
                    ConfigDiagnostic(
                        ConfigDiagnosticCode.UNSUPPORTED_OPTION,
                        layer,
                        key,
                        f"unsupported option {key!r} at {layer.value} layer",
                    )
                )
                continue
            if layer not in spec.allowed_layers:
                errors.append(
                    ConfigDiagnostic(
                        ConfigDiagnosticCode.LAYER_NOT_ALLOWED,
                        layer,
                        key,
                        f"option {key!r} is not permitted at {layer.value} layer",
                    )
                )
                continue
            validated, diag = _validate_value(spec, layer, raw_value)
            if diag is not None:
                errors.append(diag)
                continue

            prev_layer = sources.get(key)
            prev_value = values.get(key)

            # Immutable built-in keys (e.g. `enabled=True` on an always-on pack like `core`).
            if (
                layer is not ConfigLayer.BUILT_IN
                and key in immutable_keys
                and prev_value is not None
                and validated != prev_value
            ):
                detail = f"option {key!r} is immutable for {plugin_id} (built_in={prev_value!r})"
                conflicts.append(
                    ConfigConflict(
                        key=key,
                        lower_layer=prev_layer or ConfigLayer.BUILT_IN,
                        lower_value=prev_value,
                        higher_layer=layer,
                        higher_value=validated,
                        winner=prev_layer or ConfigLayer.BUILT_IN,
                        kind="immutable_option",
                        detail=detail,
                    )
                )
                errors.append(
                    ConfigDiagnostic(
                        ConfigDiagnosticCode.IMMUTABLE_OPTION,
                        layer,
                        key,
                        detail,
                    )
                )
                continue

            # Policy constraints (e.g. requesting `network=True` without declared network permission).
            if policy_constraints and key in policy_constraints:
                required = policy_constraints[key]
                if validated != required:
                    detail = (
                        f"option {key!r}={validated!r} at {layer.value} conflicts with package policy "
                        f"(required {required!r})"
                    )
                    conflicts.append(
                        ConfigConflict(
                            key=key,
                            lower_layer=ConfigLayer.BUILT_IN,
                            lower_value=required,
                            higher_layer=layer,
                            higher_value=validated,
                            winner=ConfigLayer.BUILT_IN,
                            kind="policy_conflict",
                            detail=detail,
                        )
                    )
                    errors.append(
                        ConfigDiagnostic(
                            ConfigDiagnosticCode.POLICY_CONFLICT,
                            layer,
                            key,
                            detail,
                        )
                    )
                    continue

            if (
                prev_layer is not None
                and prev_layer is not layer
                and prev_value != validated
            ):
                conflicts.append(
                    ConfigConflict(
                        key=key,
                        lower_layer=prev_layer,
                        lower_value=prev_value,
                        higher_layer=layer,
                        higher_value=validated,
                        winner=layer,
                        kind="layer_override",
                        detail=(
                            f"{layer.value} overrode {prev_layer.value} for {key!r} "
                            f"({prev_value!r} -> {validated!r})"
                        ),
                    )
                )
            values[key] = validated
            sources[key] = layer

    resolved = ResolvedConfig(
        plugin_id=plugin_id,
        values=MappingProxyType(values),
        sources=MappingProxyType(sources),
        conflicts=tuple(conflicts),
        unsupported_options=tuple(unsupported),
        errors=tuple(errors),
        owner_only_keys=owner_only_keys,
        config_files=tuple(config_files),
    )
    if strict and not resolved.valid:
        all_diags = resolved.unsupported_options + resolved.errors
        code = (
            ConfigDiagnosticCode.UNSUPPORTED_OPTION.value
            if resolved.unsupported_options
            else all_diags[0].code.value
        )
        raise PluginConfigError(code, plugin_id, all_diags)
    return resolved
