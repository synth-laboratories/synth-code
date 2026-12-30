"""Persistent typed side-agent model bindings and tagged usage aggregation (Package A)."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import sqlite3
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from .agent_accounts import ACCOUNTS
from .limits import LIMITS
from .model_routes import all_provider_routes, provider_routes

__all__ = [
    "DEFAULT_SIDE_PROVIDER",
    "SIDE_AGENT_ROLES",
    "SIDE_MODEL_BINDINGS_FILENAME",
    "SIDE_MODEL_BINDINGS_SCHEMA",
    "SIDE_MODEL_PROVIDERS",
    "SideAgentsPreferenceError",
    "SideModelBinding",
    "SideModelScope",
    "SideModelScopeKind",
    "TokenCounts",
    "Usage",
    "UsageKind",
    "atomic_write_json",
    "clear_side_model_binding",
    "combine_usage",
    "format_decimal_usd",
    "load_side_model_bindings",
    "read_regular_file",
    "read_side_role_usage_from_journal",
    "require_built_in_model",
    "resolve_side_model_binding",
    "set_side_model_binding",
    "summarize_usage_cost",
    "usage_from_step_receipt",
    "usage_from_turn_result",
    "validate_state_dir",
]

SIDE_MODEL_BINDINGS_FILENAME = "side-model-bindings.json"
SIDE_MODEL_BINDINGS_SCHEMA = "synth.side-model-bindings.v1"
DEFAULT_SIDE_PROVIDER = "inkling-2-mini"
SIDE_MODEL_PROVIDERS: tuple[str, ...] = (
    *(account.provider for account in ACCOUNTS),
    "reflection-subscription",
)
SIDE_AGENT_ROLES: tuple[str, ...] = ("advisor", "manager", "visualizer")

_BINDINGS_DOC_KEYS = frozenset({"schema", "bindings", "updated_at", "updated_by"})
_BINDING_KEYS = frozenset({"scope", "provider", "model", "effort"})
_UNREPORTED_WORDS = {
    "invalid_usage_from_codex": "not readable",
    "partial_unreported_cost": "partly reported",
}
_FINAL_PRICING_STATUSES = frozenset({"final", "reported", "settled"})
_FILE_BYTES_MAX = LIMITS.runtime_registry_credential_bytes_max


class SideAgentsPreferenceError(ValueError):
    """Fail-closed refusal when reading, validating, or writing side-agent preferences or bindings."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def reject_json_constant(token: str) -> Any:
    raise SideAgentsPreferenceError("preference_corrupt", f"disallowed JSON constant {token!r}")


def validate_state_dir(state_dir: Path, *, create: bool) -> Path:
    try:
        info = os.lstat(state_dir)
    except FileNotFoundError:
        if not create:
            raise
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(state_dir)
    except OSError as error:
        raise SideAgentsPreferenceError("preference_unreadable", f"unable to inspect state directory: {error}") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SideAgentsPreferenceError("preference_path_invalid", "state directory must be a real directory")
    return state_dir


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_regular_file(path: Path, *, prefix: str) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise SideAgentsPreferenceError(f"{prefix}_symlink_refused", "file must not be a symlink") from error
        raise SideAgentsPreferenceError(f"{prefix}_unreadable", f"unable to open file: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SideAgentsPreferenceError(f"{prefix}_not_regular", "path must be a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_FILE_BYTES_MAX + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _FILE_BYTES_MAX:
        raise SideAgentsPreferenceError(f"{prefix}_corrupt", "file exceeds byte limit")
    return raw


def atomic_write_json(root: Path, filename: str, payload: Mapping[str, Any], *, prefix: str) -> None:
    target = root / filename
    try:
        existing = os.lstat(target)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise SideAgentsPreferenceError(f"{prefix}_unreadable", f"unable to inspect path: {error}") from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise SideAgentsPreferenceError(f"{prefix}_symlink_refused", "file must not be a symlink")
        if not stat.S_ISREG(existing.st_mode):
            raise SideAgentsPreferenceError(f"{prefix}_not_regular", "path must be a regular file")
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = root / f".{filename}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
        _fsync_directory(root)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


def _default_state_dir() -> Path:
    from .side_agents_preference import default_preference_state_dir

    return default_preference_state_dir()


def _provider_catalog(provider: str) -> Mapping[str, Mapping[str, Any]]:
    if type(provider) is not str or provider not in SIDE_MODEL_PROVIDERS:
        raise SideAgentsPreferenceError("side_model_provider_invalid", f"unsupported side provider {provider!r}")
    from . import subscriptions

    return subscriptions.available_models(provider)


class SideModelScopeKind(StrEnum):
    ALL_SIDE_AGENTS = "all_side_agents"
    ROLE = "role"


@dataclass(frozen=True, slots=True)
class SideModelScope:
    """Scope targeting either all side agents (`advisor`, `manager`, `visualizer`) or one named role."""

    kind: SideModelScopeKind
    name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SideModelScopeKind):
            raise SideAgentsPreferenceError("side_model_scope_invalid", f"unknown scope kind {self.kind!r}")
        if self.kind is SideModelScopeKind.ALL_SIDE_AGENTS:
            if self.name is not None:
                raise SideAgentsPreferenceError("side_model_scope_invalid", "all_side_agents omits name")
        elif type(self.name) is not str or self.name not in SIDE_AGENT_ROLES:
            raise SideAgentsPreferenceError(
                "side_model_scope_invalid", f"role scope must be one of {', '.join(SIDE_AGENT_ROLES)}"
            )

    @classmethod
    def all_side_agents(cls) -> SideModelScope:
        return cls(SideModelScopeKind.ALL_SIDE_AGENTS)

    @classmethod
    def role(cls, name: str) -> SideModelScope:
        return cls(SideModelScopeKind.ROLE, name=name)

    @classmethod
    def parse(cls, raw: str) -> SideModelScope:
        if raw in ("side", "all", "all_side_agents"):
            return cls.all_side_agents()
        if raw in SIDE_AGENT_ROLES:
            return cls.role(raw)
        raise SideAgentsPreferenceError("side_model_scope_invalid", f"unknown side scope {raw!r}")

    @classmethod
    def from_payload(cls, raw: Any) -> SideModelScope:
        if not isinstance(raw, dict) or "kind" not in raw:
            raise SideAgentsPreferenceError("side_model_binding_corrupt", "scope must be an object with kind")
        if raw["kind"] == SideModelScopeKind.ALL_SIDE_AGENTS.value and raw.keys() == {"kind"}:
            return cls.all_side_agents()
        if raw["kind"] == SideModelScopeKind.ROLE.value and raw.keys() == {"kind", "name"}:
            return cls.role(raw["name"])
        raise SideAgentsPreferenceError("side_model_binding_corrupt", "scope object does not match schema")

    @property
    def storage_key(self) -> str:
        return "side" if self.kind is SideModelScopeKind.ALL_SIDE_AGENTS else str(self.name)

    def to_payload(self) -> dict[str, str]:
        if self.kind is SideModelScopeKind.ALL_SIDE_AGENTS:
            return {"kind": self.kind.value}
        return {"kind": self.kind.value, "name": str(self.name)}


@dataclass(frozen=True, slots=True)
class SideModelBinding:
    """Authoritative typed model binding shared across dispatch, roster display, and status."""

    scope: SideModelScope
    provider: str
    model: str
    effort: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.scope, SideModelScope):
            raise SideAgentsPreferenceError("side_model_scope_invalid", "scope must be a SideModelScope")
        catalog = _provider_catalog(self.provider)
        if type(self.model) is not str or not self.model.strip() or not self.model.isprintable():
            raise SideAgentsPreferenceError("side_model_invalid", f"model {self.model!r} is not a model id")
        if any(self.model in route.models for route in all_provider_routes() if route.id != self.provider):
            raise SideAgentsPreferenceError("side_model_invalid", f"model {self.model!r} is unsupported for {self.provider}")
        # A model newer than this version came from the runtime's list. The runtime checks it, and
        # its effort, again whenever it is used.
        efforts = (
            catalog[self.model].get("efforts", ()) if self.model in catalog
            else provider_routes(self.provider).efforts.levels
        )
        if self.effort is not None and (type(self.effort) is not str or self.effort not in efforts):
            raise SideAgentsPreferenceError("side_model_effort_invalid", f"effort {self.effort!r} is unsupported for {self.model}")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"scope": self.scope.to_payload(), "provider": self.provider, "model": self.model}
        if self.effort is not None:
            payload["effort"] = self.effort
        return payload

    @classmethod
    def from_payload(cls, raw: Any) -> SideModelBinding:
        if not isinstance(raw, dict) or not (raw.keys() <= _BINDING_KEYS) or not ({"scope", "provider", "model"} <= raw.keys()):
            raise SideAgentsPreferenceError("side_model_binding_corrupt", "binding keys do not match schema")
        return cls(SideModelScope.from_payload(raw["scope"]), raw["provider"], raw["model"], raw.get("effort"))


def _parse_bindings_payload(raw: bytes) -> tuple[SideModelBinding, ...]:
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=reject_json_constant)
    except SideAgentsPreferenceError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SideAgentsPreferenceError("side_model_binding_corrupt", f"invalid JSON: {error}") from error
    if not isinstance(document, dict) or document.keys() != _BINDINGS_DOC_KEYS:
        raise SideAgentsPreferenceError("side_model_binding_corrupt", "bindings document keys do not match schema")
    if document["schema"] != SIDE_MODEL_BINDINGS_SCHEMA:
        raise SideAgentsPreferenceError("side_model_schema_invalid", f"unsupported schema {document['schema']!r}")
    if document["updated_by"] != "owner" or type(document["updated_at"]) is not str:
        raise SideAgentsPreferenceError("side_model_binding_corrupt", "invalid binding audit metadata")
    try:
        datetime.fromisoformat(document["updated_at"])
    except ValueError as error:
        raise SideAgentsPreferenceError("side_model_binding_corrupt", "updated_at must be ISO-8601") from error
    entries = document["bindings"]
    if not isinstance(entries, list):
        raise SideAgentsPreferenceError("side_model_binding_corrupt", "`bindings` must be a list")
    parsed: list[SideModelBinding] = []
    seen: set[tuple[str, str]] = set()
    for item in entries:
        binding = SideModelBinding.from_payload(item)
        key = (binding.scope.storage_key, binding.provider)
        if key in seen:
            raise SideAgentsPreferenceError("side_model_binding_corrupt", f"duplicate binding for {key!r}")
        seen.add(key)
        parsed.append(binding)
    return tuple(parsed)


def load_side_model_bindings(state_dir: Path | None = None) -> tuple[SideModelBinding, ...]:
    """Load persisted cross-run `SideModelBinding` rows, failing closed on corruption or symlinks."""
    root = _default_state_dir() if state_dir is None else Path(state_dir)
    try:
        validate_state_dir(root, create=False)
    except FileNotFoundError:
        return ()
    raw = read_regular_file(root / SIDE_MODEL_BINDINGS_FILENAME, prefix="side_model_binding")
    return () if raw is None else _parse_bindings_payload(raw)


def _write_side_model_bindings(root: Path, bindings: Iterable[SideModelBinding]) -> tuple[SideModelBinding, ...]:
    ordered = tuple(sorted(bindings, key=lambda b: (b.provider, b.scope.storage_key)))
    payload = {
        "schema": SIDE_MODEL_BINDINGS_SCHEMA,
        "bindings": [binding.to_payload() for binding in ordered],
        "updated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "updated_by": "owner",
    }
    atomic_write_json(root, SIDE_MODEL_BINDINGS_FILENAME, payload, prefix="side_model_binding")
    return ordered


def require_built_in_model(provider: str, model: str) -> None:
    """Refuse a mistyped id where no runtime can check it. `/model` offers the newer ones."""
    if model not in _provider_catalog(provider):
        raise SideAgentsPreferenceError("side_model_invalid", f"model {model!r} is unsupported for {provider}")


def set_side_model_binding(
    state_dir: Path | None,
    scope: SideModelScope | str,
    provider: str,
    model: str,
    effort: str | None = None,
) -> SideModelBinding:
    """Atomically persist a `SideModelBinding` (`all_side_agents` or named side role) at mode `0o600`."""
    resolved_scope = scope if isinstance(scope, SideModelScope) else SideModelScope.parse(scope)
    binding = SideModelBinding(scope=resolved_scope, provider=provider, model=model, effort=effort)
    root = validate_state_dir(_default_state_dir() if state_dir is None else Path(state_dir), create=True)
    key = (binding.scope.storage_key, binding.provider)
    remaining = [row for row in load_side_model_bindings(root) if (row.scope.storage_key, row.provider) != key]
    remaining.append(binding)
    _write_side_model_bindings(root, remaining)
    return binding


def clear_side_model_binding(
    state_dir: Path | None,
    scope: SideModelScope | str,
    provider: str,
) -> tuple[SideModelBinding, ...]:
    """Remove a persisted `SideModelBinding` for `(scope, provider)` atomically."""
    resolved_scope = scope if isinstance(scope, SideModelScope) else SideModelScope.parse(scope)
    _provider_catalog(provider)
    root = validate_state_dir(_default_state_dir() if state_dir is None else Path(state_dir), create=True)
    key = (resolved_scope.storage_key, provider)
    remaining = [row for row in load_side_model_bindings(root) if (row.scope.storage_key, row.provider) != key]
    return _write_side_model_bindings(root, remaining)


def resolve_side_model_binding(
    role: str,
    provider: str,
    *,
    run_models: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    persisted: Iterable[SideModelBinding] = (),
) -> SideModelBinding:
    """Resolve `SideModelBinding`: live role -> live `side` -> persisted role -> persisted `side` -> default."""
    scope = SideModelScope.parse(role)
    catalog = _provider_catalog(provider)
    keys = [scope.storage_key] if scope.kind is SideModelScopeKind.ALL_SIDE_AGENTS else [scope.storage_key, "side"]
    if run_models:
        for key in keys:
            entry = run_models.get((key, provider))
            if isinstance(entry, Mapping) and entry.get("model"):
                return SideModelBinding(SideModelScope.parse(key), provider, entry["model"], entry.get("effort"))
    indexed = {(row.scope.storage_key, row.provider): row for row in persisted}
    for key in keys:
        if (found := indexed.get((key, provider))) is not None:
            return found
    return SideModelBinding(scope, provider, next(iter(catalog)), None)


def format_decimal_usd(amount: Decimal) -> str:
    """Money as every surface shows it: whole cents, and `<$0.01` for less. The receipt keeps the exact amount."""
    cent = Decimal("0.01")
    return "<$0.01" if 0 < amount < cent else f"${amount.quantize(cent)}"


def _non_neg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


@dataclass(frozen=True, slots=True)
class TokenCounts:
    """Measured token counters; absent counters remain `None` and are never coerced to zero."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None

    def __post_init__(self) -> None:
        for value in (self.input_tokens, self.output_tokens, self.total_tokens, self.cached_tokens, self.reasoning_tokens):
            if value is not None and _non_neg_int(value) is None:
                raise SideAgentsPreferenceError("usage_tokens_invalid", "token counts must be non-negative ints")
        if self.input_tokens is None and self.output_tokens is None and self.total_tokens is None:
            raise SideAgentsPreferenceError("usage_tokens_invalid", "at least one token counter is required")

    @classmethod
    def from_mapping(cls, raw: object) -> TokenCounts | None:
        if not isinstance(raw, Mapping):
            return None
        inp, out, total = _non_neg_int(raw.get("input_tokens")), _non_neg_int(raw.get("output_tokens")), _non_neg_int(raw.get("total_tokens"))
        if total is None and inp is not None and out is not None:
            total = inp + out
        if inp is None and out is None and total is None:
            return None
        in_d = raw.get("input_tokens_details")
        out_d = raw.get("output_tokens_details")
        cached = _non_neg_int(in_d.get("cached_tokens")) if isinstance(in_d, Mapping) else None
        reasoning = _non_neg_int(out_d.get("reasoning_tokens")) if isinstance(out_d, Mapping) else None
        return cls(inp, out, total, cached, reasoning)

    @property
    def display_total(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        if self.input_tokens is not None and self.output_tokens is not None:
            return self.input_tokens + self.output_tokens
        return None

    def add(self, other: TokenCounts) -> TokenCounts:
        def _sum(left: int | None, right: int | None) -> int | None:
            return left + right if left is not None and right is not None else None

        total, inp, out = _sum(self.display_total, other.display_total), _sum(self.input_tokens, other.input_tokens), _sum(self.output_tokens, other.output_tokens)
        if inp is None and out is None and total is None:
            raise SideAgentsPreferenceError("usage_tokens_incompatible", "disjoint partial token measurements")
        return TokenCounts(inp, out, total, _sum(self.cached_tokens, other.cached_tokens), _sum(self.reasoning_tokens, other.reasoning_tokens))

    def to_payload(self) -> dict[str, int]:
        pairs = (("input_tokens", self.input_tokens), ("output_tokens", self.output_tokens), ("total_tokens", self.total_tokens), ("cached_tokens", self.cached_tokens), ("reasoning_tokens", self.reasoning_tokens))
        return {key: value for key, value in pairs if value is not None}

    def render(self) -> str:
        if self.display_total is not None:
            return f"{self.display_total} tok"
        parts = [label for label in (f"{self.input_tokens} in" if self.input_tokens is not None else "", f"{self.output_tokens} out" if self.output_tokens is not None else "") if label]
        return " ".join(parts) + " tok"


class UsageKind(StrEnum):
    REPORTED = "reported"
    INCLUDED_IN_SUBSCRIPTION = "included_in_subscription"
    UNREPORTED = "unreported"


@dataclass(frozen=True, slots=True)
class Usage:
    """Tagged usage accounting; unreported cost is never coerced to zero."""

    kind: UsageKind
    tokens: TokenCounts | None = None
    cost_usd: Decimal | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, UsageKind):
            raise SideAgentsPreferenceError("usage_kind_invalid", f"unknown usage kind {self.kind!r}")
        if self.kind is UsageKind.REPORTED:
            if not isinstance(self.tokens, TokenCounts) or not isinstance(self.cost_usd, Decimal) or not self.cost_usd.is_finite() or self.cost_usd < 0 or self.reason is not None:
                raise SideAgentsPreferenceError("usage_invalid", "reported usage requires tokens and finite cost_usd >= 0")
        elif self.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION:
            if not isinstance(self.tokens, TokenCounts) or self.cost_usd is not None or self.reason is not None:
                raise SideAgentsPreferenceError("usage_invalid", "included_in_subscription usage requires tokens only")
        elif type(self.reason) is not str or not self.reason.strip() or self.cost_usd is not None:
            raise SideAgentsPreferenceError("usage_invalid", "unreported usage requires a non-empty reason and no cost_usd")

    @classmethod
    def reported(cls, tokens: TokenCounts, cost_usd: Decimal | float | str) -> Usage:
        if type(cost_usd) is bool:
            raise SideAgentsPreferenceError("usage_invalid", "cost_usd must be numeric")
        try:
            amount = cost_usd if isinstance(cost_usd, Decimal) else Decimal(str(cost_usd))
        except InvalidOperation as error:
            raise SideAgentsPreferenceError("usage_invalid", f"invalid cost_usd {cost_usd!r}") from error
        return cls(UsageKind.REPORTED, tokens=tokens, cost_usd=amount)

    @classmethod
    def included_in_subscription(cls, tokens: TokenCounts) -> Usage:
        return cls(UsageKind.INCLUDED_IN_SUBSCRIPTION, tokens=tokens)

    @classmethod
    def unreported(cls, reason: str, *, tokens: TokenCounts | None = None) -> Usage:
        return cls(UsageKind.UNREPORTED, tokens=tokens, reason=reason.strip() if isinstance(reason, str) else reason)

    def to_payload(self) -> dict[str, Any]:
        if self.kind is UsageKind.REPORTED:
            return {"kind": self.kind.value, "tokens": self.tokens.to_payload(), "cost_usd": format(self.cost_usd, "f")}
        if self.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION:
            return {"kind": self.kind.value, "tokens": self.tokens.to_payload()}
        payload: dict[str, Any] = {"kind": self.kind.value, "reason": self.reason}
        if self.tokens is not None:
            payload["tokens"] = self.tokens.to_payload()
        return payload

    def render(self) -> str:
        prefix = f"{self.tokens.render()} · " if self.tokens is not None else ""
        if self.kind is UsageKind.REPORTED:
            return f"{prefix}{format_decimal_usd(self.cost_usd)}"
        if self.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION:
            return f"{prefix}included"
        return f"{prefix}cost {unreported_words(self.reason)}"


def unreported_words(reason: str | None) -> str:
    """Why a cost has no number; the exact code stays in `to_payload`."""
    return _UNREPORTED_WORDS.get(reason or "", "not reported")


def _merge_tokens(left: TokenCounts | None, right: TokenCounts | None) -> TokenCounts | None:
    if left is None or right is None:
        return None
    try:
        return left.add(right)
    except SideAgentsPreferenceError:
        return None


def combine_usage(left: Usage, right: Usage) -> Usage:
    """Aggregate two usage readings without converting unreported costs to zero."""
    tokens = _merge_tokens(left.tokens, right.tokens)
    if left.kind is UsageKind.REPORTED and right.kind is UsageKind.REPORTED and tokens is not None:
        return Usage.reported(tokens, left.cost_usd + right.cost_usd)
    if left.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION and right.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION and tokens is not None:
        return Usage.included_in_subscription(tokens)
    if left.kind is UsageKind.UNREPORTED and right.kind is UsageKind.UNREPORTED:
        return Usage.unreported(left.reason if left.reason == right.reason else "mixed_unreported", tokens=tokens)
    return Usage.unreported("partial_unreported_cost", tokens=tokens)


def summarize_usage_cost(role_usage: Mapping[str, Usage]) -> tuple[str, str | None]:
    entries = list(role_usage.values())
    if not entries:
        return "n/a", None
    unreported = sorted({entry.reason for entry in entries if entry.kind is UsageKind.UNREPORTED and entry.reason})
    if unreported:
        reason = unreported[0] if len(unreported) == 1 else "mixed_unreported"
        return unreported_words(reason), None
    reported = [entry.cost_usd for entry in entries if entry.kind is UsageKind.REPORTED and entry.cost_usd is not None]
    has_included = any(entry.kind is UsageKind.INCLUDED_IN_SUBSCRIPTION for entry in entries)
    if reported and not has_included:
        total = sum(reported, Decimal(0))
        return format_decimal_usd(total), format(total, "f")
    if has_included and not reported:
        return "included", None
    return f"{format_decimal_usd(sum(reported, Decimal(0)))} + included", None


def _parse_pricing_usd(pricing: object) -> Decimal | None:
    if not isinstance(pricing, Mapping):
        return None
    status, currency, raw = pricing.get("status"), pricing.get("currency"), pricing.get("charge")
    if (status is not None and status not in _FINAL_PRICING_STATUSES) or (currency is not None and str(currency).upper() != "USD"):
        return None
    if raw is None or type(raw) is bool or not isinstance(raw, (Decimal, int, float, str)):
        return None
    try:
        amount = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def usage_from_step_receipt(receipt: Mapping[str, Any], *, default_provider: str | None = None) -> Usage:
    """Classify one step receipt dict into a tagged `Usage` record."""
    provider = receipt.get("provider") or default_provider
    tokens = TokenCounts.from_mapping(receipt.get("usage"))
    accounting = receipt.get("accounting") if isinstance(receipt.get("accounting"), Mapping) else {}
    funding = accounting.get("funding_source") if isinstance(accounting.get("funding_source"), Mapping) else {}
    funding_value = funding.get("value") if funding.get("status") == "reported" else None
    usage_record = accounting.get("usage_record") if isinstance(accounting.get("usage_record"), Mapping) else {}
    reason = usage_record.get("reason") if usage_record.get("status") == "unreported" and isinstance(usage_record.get("reason"), str) else None
    if provider == "chatgpt-subscription" or funding_value == "chatgpt_subscription":
        return Usage.included_in_subscription(tokens) if tokens is not None else Usage.unreported("not_reported_by_codex")
    cost_usd = _parse_pricing_usd(receipt.get("pricing"))
    if cost_usd is not None and tokens is not None:
        return Usage.reported(tokens, cost_usd)
    if funding_value == "included_allowance" and tokens is not None:
        return Usage.included_in_subscription(tokens)
    return Usage.unreported(reason or "not_reported_by_shoal", tokens=tokens)


def usage_from_turn_result(result: Mapping[str, Any], *, default_provider: str | None = None) -> Usage:
    """Classify one persisted `turns.result` payload (stepped or single-shot) into tagged `Usage`."""
    provider = result.get("provider") or default_provider
    steps = result.get("steps")
    if isinstance(steps, list) and steps:
        total = usage_from_step_receipt(steps[0], default_provider=provider)
        for step in steps[1:]:
            if isinstance(step, Mapping):
                total = combine_usage(total, usage_from_step_receipt(step, default_provider=provider))
        return total
    return usage_from_step_receipt(result, default_provider=provider)


def read_side_role_usage_from_journal(
    state_dir: Path,
    *,
    run: str | None = None,
    roles: tuple[str, ...] = SIDE_AGENT_ROLES,
) -> dict[str, Usage]:
    """Read aggregated per-role tagged `Usage` from `<state_dir>/journal.sqlite` read-only."""
    try:
        root = validate_state_dir(Path(state_dir), create=False)
    except FileNotFoundError:
        return {}
    db_path = root / "journal.sqlite"
    try:
        info = os.lstat(db_path)
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise SideAgentsPreferenceError("journal_unreadable", f"unable to inspect journal: {error}") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SideAgentsPreferenceError("journal_path_invalid", "journal.sqlite must be a regular file")
    uri = f"file:{quote(str(db_path))}?mode=ro"
    role_set = set(roles)
    totals: dict[str, Usage] = {}
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        target_run = run
        if target_run is None:
            row = conn.execute("SELECT run FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
            if row is None:
                return {}
            target_run = row[0]
        rows = conn.execute(
            "SELECT t.role, j.provider, t.result FROM turns t JOIN jobs j ON j.run = t.run AND j.id = t.id "
            "WHERE t.run = ? AND t.result IS NOT NULL ORDER BY j.seq",
            (target_run,),
        ).fetchall()
    for role, provider, raw_result in rows:
        if role not in role_set or not isinstance(raw_result, str):
            continue
        parsed = json.loads(raw_result, parse_constant=reject_json_constant)
        if not isinstance(parsed, Mapping) or "fault" in parsed:
            continue
        reading = usage_from_turn_result(parsed, default_provider=provider)
        totals[role] = reading if role not in totals else combine_usage(totals[role], reading)
    return totals
