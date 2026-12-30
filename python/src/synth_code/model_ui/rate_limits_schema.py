"""Wire envelopes, enums, and strict validators for `account/rateLimits/*` (SUB-616)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import tzinfo
from decimal import Decimal
from enum import StrEnum
from typing import Any

from ..account_summary import local_time_text, parse_instant
from ..model_catalog import (
    ModelCatalogError,
    ModelCatalogErrorCode,
    PriceUnits,
)
from ..model_catalog_schema import (
    check_mapping,
    check_nonempty_str,
    check_op,
    check_timestamp,
    opt_int,
    opt_str,
    req_enum,
    req_str,
)

__all__ = [
    "CHATGPT_5H_WINDOW_SECONDS",
    "CHATGPT_WEEKLY_WINDOW_SECONDS",
    "RATE_LIMITS_SCHEMA_MAJOR",
    "RATE_LIMITS_SCHEMA_VERSION",
    "AccountUsageState",
    "PopoverState",
    "RateLimitError",
    "RateLimitErrorCode",
    "RateLimitScope",
    "RateLimitSnapshot",
    "RateLimitSource",
    "RateLimitUpdateReason",
    "RateLimitsReadRequest",
    "RateLimitsReadResponse",
    "RateLimitsUpdatedEvent",
    "RingState",
    "SynthAllowanceSummary",
    "UpdateDisposition",
    "UsageWindow",
    "format_fraction_left",
    "format_fraction_used",
    "format_micros_usd",
    "format_reset_timestamp",
    "source_display_label",
]

RATE_LIMITS_SCHEMA_VERSION = "synth.account-rate-limits.v1"
RATE_LIMITS_SCHEMA_MAJOR = 1
CHATGPT_5H_WINDOW_SECONDS = 18_000
CHATGPT_WEEKLY_WINDOW_SECONDS = 604_800


class RateLimitErrorCode(StrEnum):
    SCHEMA_VERSION_INCOMPATIBLE = "schema_version_incompatible"
    UNKNOWN_FIELD = "unknown_field"
    MISSING_FIELD = "missing_field"
    WRONG_TYPE = "wrong_type"
    INVALID_VALUE = "invalid_value"
    SIDE_EFFECT_FORBIDDEN = "side_effect_forbidden"


class RateLimitError(ValueError):
    """Typed boundary failure for rate-limit envelopes and tracking."""

    def __init__(self, code: RateLimitErrorCode, path: str, detail: str) -> None:
        super().__init__(f"{code} at {path}: {detail}")
        self.code = code
        self.path = path
        self.detail = detail


class RateLimitSource(StrEnum):
    SYNTH = "synth"
    CHATGPT = "chatgpt"
    BYOK = "byok"
    LOCAL = "local"
    CUSTOM = "custom"


class AccountUsageState(StrEnum):
    CONNECTED = "connected"
    SIGNED_OUT = "signed_out"
    EXHAUSTED = "exhausted"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


class RateLimitUpdateReason(StrEnum):
    REFRESH = "refresh"
    ACCOUNT_CHANGED = "account_changed"
    SIGNED_OUT = "signed_out"
    EXHAUSTED = "exhausted"
    RENEWED = "renewed"
    TURN_COMPLETED = "turn_completed"


class RingState(StrEnum):
    MEASURED = "measured"
    EXHAUSTED = "exhausted"
    UNAVAILABLE = "unavailable"
    SIGNED_OUT = "signed_out"


class UpdateDisposition(StrEnum):
    APPLIED_CORE = "applied_core"
    APPLIED_CONNECTED = "applied_connected"
    DISCARDED_STALE_EPOCH = "discarded_stale_epoch"
    DISCARDED_STALE_SEQUENCE = "discarded_stale_sequence"
    DISCARDED_STALE_TIMESTAMP = "discarded_stale_timestamp"


class PopoverState(StrEnum):
    CLOSED = "closed"
    HOVER_PREVIEW = "hover_preview"
    PINNED = "pinned"


def validate_schema_version(value: object, path: str = "schema_version") -> str:
    if not isinstance(value, str):
        raise RateLimitError(RateLimitErrorCode.SCHEMA_VERSION_INCOMPATIBLE, path, "must be string")
    prefix = "synth.account-rate-limits.v"
    if not value.startswith(prefix):
        raise RateLimitError(
            RateLimitErrorCode.SCHEMA_VERSION_INCOMPATIBLE,
            path,
            f"incompatible schema_version {value!r}",
        )
    major = value.removeprefix(prefix).split(".", 1)[0]
    if not major.isdigit() or int(major) != RATE_LIMITS_SCHEMA_MAJOR:
        raise RateLimitError(
            RateLimitErrorCode.SCHEMA_VERSION_INCOMPATIBLE,
            path,
            f"unsupported major version {value!r}",
        )
    return value


def check_optional_fraction(value: object, path: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RateLimitError(RateLimitErrorCode.WRONG_TYPE, path, "expected float or None")
    as_float = float(value)
    if not (0.0 <= as_float <= 1.0):
        raise RateLimitError(RateLimitErrorCode.INVALID_VALUE, path, "must be in [0.0, 1.0]")
    return as_float


def wrap_catalog_err(exc: ModelCatalogError) -> RateLimitError:
    mapping = {
        ModelCatalogErrorCode.UNKNOWN_FIELD: RateLimitErrorCode.UNKNOWN_FIELD,
        ModelCatalogErrorCode.MISSING_FIELD: RateLimitErrorCode.MISSING_FIELD,
        ModelCatalogErrorCode.WRONG_TYPE: RateLimitErrorCode.WRONG_TYPE,
    }
    return RateLimitError(mapping.get(exc.code, RateLimitErrorCode.INVALID_VALUE), exc.path, exc.detail)


def format_fraction_left(remaining_fraction: float | None) -> str:
    """Format remaining fraction cleanly; missing (`None`) is never shown as `0%`."""
    if remaining_fraction is None:
        return "Unavailable"
    pct = remaining_fraction * 100.0
    if 0.0 < pct < 1.0:
        return "<1% left"
    return f"{round(pct)}% left"


def format_fraction_used(used_fraction: float | None) -> str:
    """Format used fraction cleanly; missing (`None`) is never shown as `0%`."""
    if used_fraction is None:
        return "Unavailable"
    pct = used_fraction * 100.0
    if 0.0 < pct < 1.0:
        return "<1% used"
    return f"{round(pct)}% used"


def format_micros_usd(micros: int | None, currency: str = "USD") -> str:
    """Format integer micros; `None` stays `'Unavailable'`, never `'$0.00'`."""
    if micros is None:
        return "Unavailable"
    amount = (Decimal(micros) / Decimal(1_000_000)).quantize(Decimal("0.01"))
    prefix = "$" if currency == "USD" else f"{currency} "
    return f"{prefix}{amount:,}"


def format_reset_timestamp(reset_at: str | None, tz: tzinfo | None = None) -> str:
    if reset_at is None:
        return "Reset time unavailable"
    instant = parse_instant(reset_at)
    if instant is None:
        return "Reset time unavailable"
    return f"Resets {local_time_text(instant, tz)}"


def source_display_label(source: RateLimitSource) -> str:
    return {
        RateLimitSource.SYNTH: "Synth",
        RateLimitSource.CHATGPT: "ChatGPT",
        RateLimitSource.BYOK: "Your key",
        RateLimitSource.LOCAL: "Local",
        RateLimitSource.CUSTOM: "Provider",
    }[source]


@dataclass(frozen=True, slots=True)
class RateLimitScope:
    """Identity scope binding rate limits to provider, account, org, workspace, and session."""

    provider: str
    account_id: str | None = None
    organization: str | None = None
    workspace: str | None = None
    session: str | None = None

    _KEYS = frozenset({"provider", "account_id", "organization", "workspace", "session"})

    def __post_init__(self) -> None:
        try:
            check_nonempty_str(self.provider, "scope.provider")
            for name in ("account_id", "organization", "workspace", "session"):
                val = getattr(self, name)
                if val is not None:
                    check_nonempty_str(val, f"scope.{name}")
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc

    @property
    def subscription_key(self) -> tuple[str, str | None]:
        return (self.provider, self.account_id)

    def to_payload(self) -> dict[str, str | None]:
        return {
            "provider": self.provider,
            "account_id": self.account_id,
            "organization": self.organization,
            "workspace": self.workspace,
            "session": self.session,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "scope") -> RateLimitScope:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            return cls(
                provider=req_str(d, "provider", f"{path}.provider"),
                account_id=opt_str(d, "account_id", f"{path}.account_id"),
                organization=opt_str(d, "organization", f"{path}.organization"),
                workspace=opt_str(d, "workspace", f"{path}.workspace"),
                session=opt_str(d, "session", f"{path}.session"),
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """Single rolling or calendar usage window (e.g. ChatGPT 5-hour or weekly)."""

    window_id: str
    label: str
    duration_seconds: int
    remaining_fraction: float | None = None
    reset_at: str | None = None

    _KEYS = frozenset({"window_id", "label", "duration_seconds", "remaining_fraction", "reset_at"})

    def __post_init__(self) -> None:
        try:
            check_nonempty_str(self.window_id, "window.window_id")
            check_nonempty_str(self.label, "window.label")
            check_timestamp(self.reset_at, "window.reset_at")
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc
        if type(self.duration_seconds) is not int or self.duration_seconds <= 0:
            raise RateLimitError(
                RateLimitErrorCode.INVALID_VALUE, "window.duration_seconds", "must be positive int"
            )
        checked = check_optional_fraction(self.remaining_fraction, "window.remaining_fraction")
        object.__setattr__(self, "remaining_fraction", checked)

    @property
    def used_fraction(self) -> float | None:
        if self.remaining_fraction is None:
            return None
        return max(0.0, min(1.0, round(1.0 - self.remaining_fraction, 6)))

    @property
    def is_exhausted(self) -> bool:
        return self.remaining_fraction is not None and self.remaining_fraction <= 0.0

    def format_reset_label(self, tz: tzinfo | None = None) -> str:
        return format_reset_timestamp(self.reset_at, tz)

    def format_remaining_label(self) -> str:
        return format_fraction_left(self.remaining_fraction)

    def format_used_label(self) -> str:
        return format_fraction_used(self.used_fraction)

    def to_payload(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "label": self.label,
            "duration_seconds": self.duration_seconds,
            "remaining_fraction": self.remaining_fraction,
            "reset_at": self.reset_at,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "window") -> UsageWindow:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            dur = opt_int(d, "duration_seconds", f"{path}.duration_seconds", min_value=1)
            if dur is None:
                raise RateLimitError(
                    RateLimitErrorCode.MISSING_FIELD, f"{path}.duration_seconds", "required"
                )
            return cls(
                window_id=req_str(d, "window_id", f"{path}.window_id"),
                label=req_str(d, "label", f"{path}.label"),
                duration_seconds=dur,
                remaining_fraction=check_optional_fraction(
                    d.get("remaining_fraction"), f"{path}.remaining_fraction"
                ),
                reset_at=check_timestamp(opt_str(d, "reset_at", f"{path}.reset_at"), f"{path}.reset_at"),
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class SynthAllowanceSummary:
    """Synth plan, allowance balances in integer micros, and applicable route price units."""

    plan: str | None = None
    included_limit_micros: int | None = None
    included_used_micros: int | None = None
    included_remaining_micros: int | None = None
    purchased_credits_micros: int | None = None
    auto_reload_enabled: bool | None = None
    reset_at: str | None = None
    price_units: PriceUnits | None = None

    _KEYS = frozenset({
        "plan",
        "included_limit_micros",
        "included_used_micros",
        "included_remaining_micros",
        "purchased_credits_micros",
        "auto_reload_enabled",
        "reset_at",
        "price_units",
    })

    def __post_init__(self) -> None:
        try:
            if self.plan is not None:
                check_nonempty_str(self.plan, "synth_allowance.plan")
            check_timestamp(self.reset_at, "synth_allowance.reset_at")
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc
        for name in (
            "included_limit_micros",
            "included_used_micros",
            "included_remaining_micros",
            "purchased_credits_micros",
        ):
            val = getattr(self, name)
            if val is not None and (type(val) is not int or val < 0):
                raise RateLimitError(
                    RateLimitErrorCode.INVALID_VALUE, f"synth_allowance.{name}", "must be >= 0 or None"
                )
        if self.auto_reload_enabled is not None and type(self.auto_reload_enabled) is not bool:
            raise RateLimitError(
                RateLimitErrorCode.WRONG_TYPE, "synth_allowance.auto_reload_enabled", "bool or None"
            )

    @property
    def remaining_fraction(self) -> float | None:
        if (
            self.included_limit_micros is None
            or self.included_limit_micros <= 0
            or self.included_remaining_micros is None
        ):
            return None
        return max(0.0, min(1.0, self.included_remaining_micros / self.included_limit_micros))

    @property
    def used_fraction(self) -> float | None:
        rem = self.remaining_fraction
        return None if rem is None else max(0.0, min(1.0, round(1.0 - rem, 6)))

    def to_payload(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "included_limit_micros": self.included_limit_micros,
            "included_used_micros": self.included_used_micros,
            "included_remaining_micros": self.included_remaining_micros,
            "purchased_credits_micros": self.purchased_credits_micros,
            "auto_reload_enabled": self.auto_reload_enabled,
            "reset_at": self.reset_at,
            "price_units": self.price_units.to_payload() if self.price_units else None,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "synth_allowance") -> SynthAllowanceSummary:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            pu = d.get("price_units")
            ar = d.get("auto_reload_enabled")
            if ar is not None and type(ar) is not bool:
                raise RateLimitError(
                    RateLimitErrorCode.WRONG_TYPE, f"{path}.auto_reload_enabled", "bool or None"
                )
            return cls(
                plan=opt_str(d, "plan", f"{path}.plan"),
                included_limit_micros=opt_int(
                    d, "included_limit_micros", f"{path}.included_limit_micros", min_value=0
                ),
                included_used_micros=opt_int(
                    d, "included_used_micros", f"{path}.included_used_micros", min_value=0
                ),
                included_remaining_micros=opt_int(
                    d, "included_remaining_micros", f"{path}.included_remaining_micros", min_value=0
                ),
                purchased_credits_micros=opt_int(
                    d, "purchased_credits_micros", f"{path}.purchased_credits_micros", min_value=0
                ),
                auto_reload_enabled=ar,
                reset_at=check_timestamp(
                    opt_str(d, "reset_at", f"{path}.reset_at"), f"{path}.reset_at"
                ),
                price_units=PriceUnits.from_payload(pu, f"{path}.price_units") if pu is not None else None,
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class RateLimitSnapshot:
    """Live provider/account usage snapshot, strictly separate from model catalog metadata."""

    source: RateLimitSource
    scope: RateLimitScope
    observed_at: str
    state: AccountUsageState = AccountUsageState.CONNECTED
    remaining_fraction: float | None = None
    reset_at: str | None = None
    windows: tuple[UsageWindow, ...] = ()
    synth_allowance: SynthAllowanceSummary | None = None
    unavailable_reason: str | None = None
    sequence: int = 0
    epoch: int = 0

    _KEYS = frozenset({
        "source",
        "scope",
        "observed_at",
        "state",
        "remaining_fraction",
        "reset_at",
        "windows",
        "synth_allowance",
        "unavailable_reason",
        "sequence",
        "epoch",
    })

    def __post_init__(self) -> None:
        try:
            check_timestamp(self.observed_at, "snapshot.observed_at")
            check_timestamp(self.reset_at, "snapshot.reset_at")
            if self.unavailable_reason is not None:
                check_nonempty_str(self.unavailable_reason, "snapshot.unavailable_reason")
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc
        checked = check_optional_fraction(self.remaining_fraction, "snapshot.remaining_fraction")
        object.__setattr__(self, "remaining_fraction", checked)
        if type(self.sequence) is not int or self.sequence < 0:
            raise RateLimitError(RateLimitErrorCode.INVALID_VALUE, "snapshot.sequence", "must be >= 0")
        if type(self.epoch) is not int or self.epoch < 0:
            raise RateLimitError(RateLimitErrorCode.INVALID_VALUE, "snapshot.epoch", "must be >= 0")

    @property
    def effective_remaining_fraction(self) -> float | None:
        if self.state in (AccountUsageState.SIGNED_OUT, AccountUsageState.UNAVAILABLE):
            return None
        measured_windows = [w.remaining_fraction for w in self.windows if w.remaining_fraction is not None]
        if measured_windows:
            return min(measured_windows)
        if self.remaining_fraction is not None:
            return self.remaining_fraction
        if self.synth_allowance is not None:
            return self.synth_allowance.remaining_fraction
        return None

    @property
    def effective_used_fraction(self) -> float | None:
        rem = self.effective_remaining_fraction
        if rem is None:
            return None
        return max(0.0, min(1.0, round(1.0 - rem, 6)))

    @property
    def effective_reset_at(self) -> str | None:
        if self.reset_at is not None:
            return self.reset_at
        if self.windows:
            measured = [w for w in self.windows if w.remaining_fraction is not None and w.reset_at]
            if measured:
                tightest = min(
                    measured,
                    key=lambda w: w.remaining_fraction if w.remaining_fraction is not None else 2.0,
                )
                return tightest.reset_at
            for w in self.windows:
                if w.reset_at:
                    return w.reset_at
        if self.synth_allowance is not None:
            return self.synth_allowance.reset_at
        return None

    @property
    def is_exhausted(self) -> bool:
        rem = self.effective_remaining_fraction
        return self.state is AccountUsageState.EXHAUSTED or (rem is not None and rem <= 0.0)

    def format_reset_label(self, tz: tzinfo | None = None) -> str:
        return format_reset_timestamp(self.effective_reset_at, tz)

    def to_payload(self) -> dict[str, Any]:
        return {
            "source": self.source.value,
            "scope": self.scope.to_payload(),
            "observed_at": self.observed_at,
            "state": self.state.value,
            "remaining_fraction": self.remaining_fraction,
            "reset_at": self.reset_at,
            "windows": [w.to_payload() for w in self.windows],
            "synth_allowance": self.synth_allowance.to_payload() if self.synth_allowance else None,
            "unavailable_reason": self.unavailable_reason,
            "sequence": self.sequence,
            "epoch": self.epoch,
        }

    @classmethod
    def from_payload(cls, raw: object, path: str = "snapshot") -> RateLimitSnapshot:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            raw_windows = d.get("windows", [])
            if not isinstance(raw_windows, list):
                raise RateLimitError(RateLimitErrorCode.WRONG_TYPE, f"{path}.windows", "expected array")
            sa = d.get("synth_allowance")
            obs = req_str(d, "observed_at", f"{path}.observed_at")
            check_timestamp(obs, f"{path}.observed_at")
            seq = opt_int(d, "sequence", f"{path}.sequence", min_value=0)
            ep = opt_int(d, "epoch", f"{path}.epoch", min_value=0)
            return cls(
                source=req_enum(d, "source", f"{path}.source", RateLimitSource),
                scope=RateLimitScope.from_payload(d.get("scope"), f"{path}.scope"),
                observed_at=obs,
                state=req_enum(
                    d, "state", f"{path}.state", AccountUsageState, default=AccountUsageState.CONNECTED
                ),
                remaining_fraction=check_optional_fraction(
                    d.get("remaining_fraction"), f"{path}.remaining_fraction"
                ),
                reset_at=check_timestamp(
                    opt_str(d, "reset_at", f"{path}.reset_at"), f"{path}.reset_at"
                ),
                windows=tuple(
                    UsageWindow.from_payload(w, f"{path}.windows.{i}")
                    for i, w in enumerate(raw_windows)
                ),
                synth_allowance=(
                    SynthAllowanceSummary.from_payload(sa, f"{path}.synth_allowance")
                    if sa is not None
                    else None
                ),
                unavailable_reason=opt_str(d, "unavailable_reason", f"{path}.unavailable_reason"),
                sequence=seq if seq is not None else 0,
                epoch=ep if ep is not None else 0,
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class RateLimitsReadRequest:
    """Read-only `account/rateLimits/read` wire envelope."""

    scope: RateLimitScope
    include_connected: bool = True
    schema_version: str = RATE_LIMITS_SCHEMA_VERSION

    OP = "account/rateLimits/read"
    _KEYS = frozenset({"op", "schema_version", "scope", "include_connected"})

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        if type(self.include_connected) is not bool:
            raise RateLimitError(RateLimitErrorCode.WRONG_TYPE, "include_connected", "must be bool")

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "scope": self.scope.to_payload(),
            "include_connected": self.include_connected,
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "account/rateLimits/read") -> RateLimitsReadRequest:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            check_op(d, cls.OP, path)
            inc = d.get("include_connected", True)
            if type(inc) is not bool:
                raise RateLimitError(RateLimitErrorCode.WRONG_TYPE, f"{path}.include_connected", "bool")
            return cls(
                schema_version=validate_schema_version(
                    d.get("schema_version", RATE_LIMITS_SCHEMA_VERSION), f"{path}.schema_version"
                ),
                scope=RateLimitScope.from_payload(d.get("scope"), f"{path}.scope"),
                include_connected=inc,
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class RateLimitsReadResponse:
    """Response for `account/rateLimits/read` carrying active Core + connected snapshots."""

    active_core_scope: RateLimitScope
    snapshots: tuple[RateLimitSnapshot, ...]
    observed_at: str
    schema_version: str = RATE_LIMITS_SCHEMA_VERSION

    _KEYS = frozenset({"schema_version", "active_core_scope", "snapshots", "observed_at"})

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)
        try:
            check_timestamp(self.observed_at, "observed_at")
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "active_core_scope": self.active_core_scope.to_payload(),
            "snapshots": [s.to_payload() for s in self.snapshots],
            "observed_at": self.observed_at,
        }

    @classmethod
    def from_payload(
        cls, raw: object, path: str = "account/rateLimits/read.response"
    ) -> RateLimitsReadResponse:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            raw_snaps = d.get("snapshots")
            if not isinstance(raw_snaps, list):
                raise RateLimitError(RateLimitErrorCode.WRONG_TYPE, f"{path}.snapshots", "array")
            obs = req_str(d, "observed_at", f"{path}.observed_at")
            check_timestamp(obs, f"{path}.observed_at")
            return cls(
                schema_version=validate_schema_version(
                    d.get("schema_version"), f"{path}.schema_version"
                ),
                active_core_scope=RateLimitScope.from_payload(
                    d.get("active_core_scope"), f"{path}.active_core_scope"
                ),
                snapshots=tuple(
                    RateLimitSnapshot.from_payload(s, f"{path}.snapshots.{i}")
                    for i, s in enumerate(raw_snaps)
                ),
                observed_at=obs,
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc


@dataclass(frozen=True, slots=True)
class RateLimitsUpdatedEvent:
    """Scoped notification `account/rateLimits/updated`."""

    snapshot: RateLimitSnapshot
    reason: RateLimitUpdateReason
    schema_version: str = RATE_LIMITS_SCHEMA_VERSION

    OP = "account/rateLimits/updated"
    _KEYS = frozenset({"op", "schema_version", "snapshot", "reason"})

    def __post_init__(self) -> None:
        validate_schema_version(self.schema_version)

    def to_payload(self, *, include_op: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "snapshot": self.snapshot.to_payload(),
            "reason": self.reason.value,
        }
        if include_op:
            out["op"] = self.OP
        return out

    @classmethod
    def from_payload(cls, raw: object, path: str = "account/rateLimits/updated") -> RateLimitsUpdatedEvent:
        try:
            d = check_mapping(raw, path, cls._KEYS)
            check_op(d, cls.OP, path)
            return cls(
                schema_version=validate_schema_version(
                    d.get("schema_version"), f"{path}.schema_version"
                ),
                snapshot=RateLimitSnapshot.from_payload(d.get("snapshot"), f"{path}.snapshot"),
                reason=req_enum(d, "reason", f"{path}.reason", RateLimitUpdateReason),
            )
        except ModelCatalogError as exc:
            raise wrap_catalog_err(exc) from exc
