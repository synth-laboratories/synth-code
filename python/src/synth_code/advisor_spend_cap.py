"""Integer USD micro-unit advisor spend cap, atomic step reservation, and Core usage reconciler.

Enforces run-scoped USD spend caps using exact integer micro-USD arithmetic (never float),
per-call ceiling rounding matching Shoal authority semantics, durable 0o600 atomic state
persistence with serialized locking, strict no-effect refusal release vs. unresolved holds,
and strict Core ``/v1/usage/records`` reconciliation.
"""

from __future__ import annotations

import contextlib
import errno
import inspect
import json
import os
import stat
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS

__all__ = [
    "LEDGER_SCHEMA",
    "BindingMismatchError",
    "FundingBasis",
    "InvalidRefusalReasonError",
    "LeaseRenewalRecord",
    "LedgerCorruptError",
    "NoEffectRefusalReason",
    "ReconciliationReport",
    "ReconciliationStatus",
    "SettlementConflictError",
    "SpendCapError",
    "SpendCapExceededError",
    "SpendCapLedger",
    "StepNotFoundError",
    "StepRecord",
    "StepReservation",
    "StepStatus",
    "UnpricedFallbackRefusedError",
    "UnresolvedSpendHoldError",
    "format_shoal_max_charge_usd",
    "usd_to_micros_ceil",
]

LEDGER_SCHEMA = "synth.advisor-spend-cap.v1"

_micro_usd_scale = 1_000_000
_micro_usd_exponent_shift = 6
_max_decimal_exponent = 100
_file_bytes_max = max(LIMITS.runtime_registry_credential_bytes_max, 2 * 1024 * 1024)


class FundingBasis(StrEnum):
    """Typed funding basis recorded on a settled advisor step."""

    INCLUDED = "included"
    PURCHASED = "purchased"
    COVERED_ZERO = "covered_zero"
    UNPRICED = "unpriced"
    UNREPORTED = "unreported"


class NoEffectRefusalReason(StrEnum):
    """Only proven no-effect refusals may release a step reservation."""

    PRE_ADMISSION_FAILURE = "pre_admission_failure"
    SHARED_GRANT_EXHAUSTED = "shared_grant_exhausted"
    LOCAL_CAP_EXHAUSTED = "local_cap_exhausted"


class StepStatus(StrEnum):
    """Lifecycle status of one reserved advisor step."""

    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED = "released"
    UNRESOLVED = "unresolved"


class ReconciliationStatus(StrEnum):
    """Core /v1/usage/records reconciliation status for a metered step."""

    PENDING = "pending"
    VERIFIED = "verified"
    UNRESOLVED = "unresolved"
    CONFLICT = "conflict"


class SpendCapError(ValueError):
    """Base typed refusal for advisor spend-cap operations."""

    code = "spend_cap_error"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.detail = detail
        super().__init__(f"{self.code}: {detail}")


class SpendCapExceededError(SpendCapError):
    """Raised when a metered step exceeds available cap or cap is zero."""

    code = "spend_cap_exceeded"


class UnpricedFallbackRefusedError(SpendCapError):
    """Raised when an unpriced subscription route is attempted without explicit authorization."""

    code = "unpriced_fallback_refused"


class UnresolvedSpendHoldError(SpendCapError):
    """Raised when prior unresolved spend blocks further metered step admission."""

    code = "unresolved_spend_hold"


class SettlementConflictError(SpendCapError):
    """Raised when a step is re-settled or re-reserved with conflicting state or payload."""

    code = "settlement_conflict"


class BindingMismatchError(SpendCapError):
    """Raised when active binding verification or generation matching fails."""

    code = "binding_mismatch"


class StepNotFoundError(SpendCapError):
    """Raised when settling, releasing, or marking unresolved an unknown step."""

    code = "step_not_found"


class InvalidRefusalReasonError(SpendCapError):
    """Raised when attempting to release a reservation without a proven no-effect refusal reason."""

    code = "invalid_refusal_reason"


class LedgerCorruptError(SpendCapError):
    """Raised when the durable spend-cap ledger file is corrupt, unsafe, or invalid."""

    code = "spend_cap_ledger_corrupt"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _require_non_empty_str(value: object, name: str, *, exc_cls: type[SpendCapError] = SpendCapError) -> str:
    if type(value) is not str or not value.strip():
        raise exc_cls(f"{name} must be a non-empty string")
    return value


def _require_optional_non_empty_str(
    value: object, name: str, *, exc_cls: type[SpendCapError] = SpendCapError
) -> str | None:
    if value is None:
        return None
    return _require_non_empty_str(value, name, exc_cls=exc_cls)


def _require_non_negative_int(
    value: object, name: str, *, exc_cls: type[SpendCapError] = SpendCapError
) -> int:
    if type(value) is not int or value < 0:
        raise exc_cls(f"{name} must be a non-negative integer (bool and float are rejected)")
    return value


def _parse_non_negative_decimal(amount: Decimal | str, *, name: str = "amount") -> Decimal:
    if isinstance(amount, (bool, float)) or not isinstance(amount, (Decimal, str)):
        raise SpendCapError(f"{name} must be a Decimal or decimal string (bool and float are rejected)")
    if isinstance(amount, str):
        raw = amount.strip()
        if not raw:
            raise SpendCapError(f"{name} must not be empty")
        try:
            parsed = Decimal(raw)
        except InvalidOperation as error:
            raise SpendCapError(f"{name} is not a valid decimal string: {amount!r}") from error
    else:
        parsed = amount
    if not parsed.is_finite():
        raise SpendCapError(f"{name} must be finite (NaN and infinity are rejected)")
    if parsed < 0:
        raise SpendCapError(f"{name} must be non-negative")
    return parsed


def _canonical_decimal_str(value: Decimal) -> str:
    if value == 0:
        return "0"
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def usd_to_micros_ceil(amount: Decimal | str) -> int:
    """Parse an exact USD ``Decimal`` or decimal string and round UP to integer micro-USD.

    Matches Shoal authority per-call ceiling rounding. Rejects negative values, NaN,
    infinity, booleans, floats, and non-decimal inputs.
    """
    parsed = _parse_non_negative_decimal(amount, name="amount")
    if parsed == 0:
        return 0
    dec_tuple = parsed.as_tuple()
    exponent = dec_tuple.exponent
    if not isinstance(exponent, int):
        raise SpendCapError("amount must have a finite decimal exponent")
    digits = dec_tuple.digits
    first_non_zero = 0
    while first_non_zero < len(digits) and digits[first_non_zero] == 0:
        first_non_zero += 1
    trimmed = digits[first_non_zero:]
    if not trimmed:
        return 0
    shifted_exp = exponent + _micro_usd_exponent_shift
    if shifted_exp > _max_decimal_exponent:
        raise SpendCapError("amount exceeds supported decimal range")
    int_digits = int("".join(str(digit) for digit in trimmed))
    if shifted_exp >= 0:
        return int_digits * (10**shifted_exp)
    divisor_exp = -shifted_exp
    if divisor_exp >= len(trimmed):
        return 1
    quotient, remainder = divmod(int_digits, 10**divisor_exp)
    return quotient + (1 if remainder > 0 else 0)


def format_shoal_max_charge_usd(micros: int) -> str:
    """Format non-negative integer micro-USD as an exact decimal USD string for ``shoal.max_charge_usd``."""
    validated = _require_non_negative_int(micros, "usd_micro_units")
    dollars, remainder = divmod(validated, _micro_usd_scale)
    return f"{dollars}.{remainder:06d}"


def _parse_funding_basis(value: FundingBasis | str) -> FundingBasis:
    if isinstance(value, FundingBasis):
        return value
    if type(value) is str:
        try:
            return FundingBasis(value)
        except ValueError as error:
            raise SpendCapError(f"unsupported funding_basis: {value!r}") from error
    raise SpendCapError(f"funding_basis must be a FundingBasis or string, got {type(value).__name__}")


def _parse_refusal_reason(value: NoEffectRefusalReason | str) -> NoEffectRefusalReason:
    if isinstance(value, NoEffectRefusalReason):
        return value
    if type(value) is str:
        try:
            return NoEffectRefusalReason(value)
        except ValueError as error:
            raise InvalidRefusalReasonError(
                f"refusal reason {value!r} is not a proven no-effect refusal"
            ) from error
    raise InvalidRefusalReasonError(
        f"refusal reason must be a NoEffectRefusalReason or string, got {type(value).__name__}"
    )


def _step_key(turn_id: str, step_id: str) -> str:
    return json.dumps([turn_id, step_id], separators=(",", ":"))


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _reject_json_constant(token: str) -> Any:
    raise LedgerCorruptError(f"disallowed JSON constant {token!r}")


def _read_regular_file(path: Path) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LedgerCorruptError("ledger file must not be a symlink") from error
        raise LedgerCorruptError(f"unable to open ledger file: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise LedgerCorruptError("ledger path must be a regular file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_file_bytes_max + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _file_bytes_max:
        raise LedgerCorruptError("ledger file exceeds maximum allowed byte size")
    return raw


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    parent = path.parent
    try:
        parent_info = os.lstat(parent)
    except FileNotFoundError:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_info = os.lstat(parent)
    except OSError as error:
        raise LedgerCorruptError(f"unable to inspect ledger directory: {error}") from error
    if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):
        raise LedgerCorruptError("ledger parent must be a real directory")
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        existing = None
    except OSError as error:
        raise LedgerCorruptError(f"unable to inspect ledger path: {error}") from error
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise LedgerCorruptError("ledger file must not be a symlink")
        if not stat.S_ISREG(existing.st_mode):
            raise LedgerCorruptError("ledger path must be a regular file")
    encoded = (json.dumps(payload, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    tmp_path = parent / f".{path.name}.{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(parent)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)
        raise


@dataclass(frozen=True, slots=True)
class StepReservation:
    """Atomic per-step reservation issued before outbound advisor inference."""

    binding_id: str
    run_id: str
    generation: int
    turn_id: str
    step_id: str
    reserved_micros: int
    shoal_max_charge_usd: str
    is_unpriced_route: bool
    created_at: str
    status: StepStatus = StepStatus.RESERVED


@dataclass(frozen=True, slots=True)
class LeaseRenewalRecord:
    """Audit record proving lease renewal occurred without altering spend cap."""

    lease_id: str
    renewed_at: str
    cap_micros_unchanged: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "renewed_at": self.renewed_at,
            "cap_micros_unchanged": self.cap_micros_unchanged,
        }

    @classmethod
    def from_payload(cls, raw: Any) -> LeaseRenewalRecord:
        if not isinstance(raw, Mapping):
            raise LedgerCorruptError("lease renewal entry must be an object")
        return cls(
            lease_id=_require_non_empty_str(raw.get("lease_id"), "lease_id", exc_cls=LedgerCorruptError),
            renewed_at=_require_non_empty_str(raw.get("renewed_at"), "renewed_at", exc_cls=LedgerCorruptError),
            cap_micros_unchanged=_require_non_negative_int(
                raw.get("cap_micros_unchanged"), "cap_micros_unchanged", exc_cls=LedgerCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class StepRecord:
    """Durable state for one advisor step across reservation, settlement, release, and reconciliation."""

    turn_id: str
    step_id: str
    generation: int
    status: StepStatus
    is_unpriced_route: bool
    requested_micros: int
    reserved_micros: int
    shoal_max_charge_usd: str
    created_at: str
    raw_charge_usd: str | None = None
    settled_micros: int | None = None
    wallet_debit_micros: int | None = None
    funding_basis: FundingBasis | None = None
    role: str | None = None
    model: str | None = None
    checkpoint: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    receipt_id: str | None = None
    response_id: str | None = None
    usage_record_id: str | None = None
    settled_at: str | None = None
    release_reason: NoEffectRefusalReason | None = None
    released_at: str | None = None
    unresolved_reason: str | None = None
    unresolved_at: str | None = None
    reconciliation_status: ReconciliationStatus = ReconciliationStatus.PENDING
    reconciled_record_id: str | None = None
    reconciled_charge_micros: int | None = None
    reconciled_at: str | None = None
    reconciliation_detail: str | None = None

    def held_micros(self) -> int:
        if self.status is StepStatus.RESERVED:
            return self.reserved_micros
        if self.status is StepStatus.UNRESOLVED:
            return max(self.reserved_micros, self.settled_micros or 0)
        return 0

    def active_settled_micros(self) -> int:
        if self.status is StepStatus.SETTLED and self.settled_micros is not None:
            return self.settled_micros
        return 0

    def to_reservation(self, *, binding_id: str, run_id: str) -> StepReservation:
        return StepReservation(
            binding_id=binding_id,
            run_id=run_id,
            generation=self.generation,
            turn_id=self.turn_id,
            step_id=self.step_id,
            reserved_micros=self.reserved_micros,
            shoal_max_charge_usd=self.shoal_max_charge_usd,
            is_unpriced_route=self.is_unpriced_route,
            created_at=self.created_at,
            status=self.status,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "step_id": self.step_id,
            "generation": self.generation,
            "status": self.status.value,
            "is_unpriced_route": self.is_unpriced_route,
            "requested_micros": self.requested_micros,
            "reserved_micros": self.reserved_micros,
            "shoal_max_charge_usd": self.shoal_max_charge_usd,
            "created_at": self.created_at,
            "raw_charge_usd": self.raw_charge_usd,
            "settled_micros": self.settled_micros,
            "wallet_debit_micros": self.wallet_debit_micros,
            "funding_basis": self.funding_basis.value if self.funding_basis is not None else None,
            "role": self.role,
            "model": self.model,
            "checkpoint": self.checkpoint,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "receipt_id": self.receipt_id,
            "response_id": self.response_id,
            "usage_record_id": self.usage_record_id,
            "settled_at": self.settled_at,
            "release_reason": self.release_reason.value if self.release_reason is not None else None,
            "released_at": self.released_at,
            "unresolved_reason": self.unresolved_reason,
            "unresolved_at": self.unresolved_at,
            "reconciliation_status": self.reconciliation_status.value,
            "reconciled_record_id": self.reconciled_record_id,
            "reconciled_charge_micros": self.reconciled_charge_micros,
            "reconciled_at": self.reconciled_at,
            "reconciliation_detail": self.reconciliation_detail,
        }

    @classmethod
    def from_payload(cls, raw: Any) -> StepRecord:
        if not isinstance(raw, Mapping):
            raise LedgerCorruptError("step entry must be an object")
        try:
            status = StepStatus(raw.get("status"))
            recon_status = ReconciliationStatus(raw.get("reconciliation_status", ReconciliationStatus.PENDING.value))
        except ValueError as error:
            raise LedgerCorruptError(f"invalid step enum value: {error}") from error
        is_unpriced = raw.get("is_unpriced_route")
        if type(is_unpriced) is not bool:
            raise LedgerCorruptError("is_unpriced_route must be a boolean")
        funding_raw = raw.get("funding_basis")
        funding: FundingBasis | None = None
        if funding_raw is not None:
            try:
                funding = FundingBasis(funding_raw)
            except ValueError as error:
                raise LedgerCorruptError(f"invalid funding_basis: {funding_raw!r}") from error
        release_raw = raw.get("release_reason")
        release_reason: NoEffectRefusalReason | None = None
        if release_raw is not None:
            try:
                release_reason = NoEffectRefusalReason(release_raw)
            except ValueError as error:
                raise LedgerCorruptError(f"invalid release_reason: {release_raw!r}") from error
        settled_micros_raw = raw.get("settled_micros")
        settled_micros = (
            None
            if settled_micros_raw is None
            else _require_non_negative_int(settled_micros_raw, "settled_micros", exc_cls=LedgerCorruptError)
        )
        wallet_debit_raw = raw.get("wallet_debit_micros")
        wallet_debit = (
            None
            if wallet_debit_raw is None
            else _require_non_negative_int(wallet_debit_raw, "wallet_debit_micros", exc_cls=LedgerCorruptError)
        )
        input_tokens_raw = raw.get("input_tokens")
        input_tokens = (
            None
            if input_tokens_raw is None
            else _require_non_negative_int(input_tokens_raw, "input_tokens", exc_cls=LedgerCorruptError)
        )
        output_tokens_raw = raw.get("output_tokens")
        output_tokens = (
            None
            if output_tokens_raw is None
            else _require_non_negative_int(output_tokens_raw, "output_tokens", exc_cls=LedgerCorruptError)
        )
        reconciled_charge_raw = raw.get("reconciled_charge_micros")
        reconciled_charge = (
            None
            if reconciled_charge_raw is None
            else _require_non_negative_int(
                reconciled_charge_raw, "reconciled_charge_micros", exc_cls=LedgerCorruptError
            )
        )
        reserved_micros = _require_non_negative_int(
            raw.get("reserved_micros"), "reserved_micros", exc_cls=LedgerCorruptError
        )
        shoal_max = _require_non_empty_str(
            raw.get("shoal_max_charge_usd"), "shoal_max_charge_usd", exc_cls=LedgerCorruptError
        )
        if shoal_max != format_shoal_max_charge_usd(reserved_micros):
            raise LedgerCorruptError("shoal_max_charge_usd does not match reserved_micros")
        if status is StepStatus.SETTLED and settled_micros is None:
            raise LedgerCorruptError("settled step must carry settled_micros")
        return cls(
            turn_id=_require_non_empty_str(raw.get("turn_id"), "turn_id", exc_cls=LedgerCorruptError),
            step_id=_require_non_empty_str(raw.get("step_id"), "step_id", exc_cls=LedgerCorruptError),
            generation=_require_non_negative_int(raw.get("generation"), "generation", exc_cls=LedgerCorruptError),
            status=status,
            is_unpriced_route=is_unpriced,
            requested_micros=_require_non_negative_int(
                raw.get("requested_micros"), "requested_micros", exc_cls=LedgerCorruptError
            ),
            reserved_micros=reserved_micros,
            shoal_max_charge_usd=shoal_max,
            created_at=_require_non_empty_str(raw.get("created_at"), "created_at", exc_cls=LedgerCorruptError),
            raw_charge_usd=_require_optional_non_empty_str(
                raw.get("raw_charge_usd"), "raw_charge_usd", exc_cls=LedgerCorruptError
            ),
            settled_micros=settled_micros,
            wallet_debit_micros=wallet_debit,
            funding_basis=funding,
            role=_require_optional_non_empty_str(raw.get("role"), "role", exc_cls=LedgerCorruptError),
            model=_require_optional_non_empty_str(raw.get("model"), "model", exc_cls=LedgerCorruptError),
            checkpoint=_require_optional_non_empty_str(
                raw.get("checkpoint"), "checkpoint", exc_cls=LedgerCorruptError
            ),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            receipt_id=_require_optional_non_empty_str(
                raw.get("receipt_id"), "receipt_id", exc_cls=LedgerCorruptError
            ),
            response_id=_require_optional_non_empty_str(
                raw.get("response_id"), "response_id", exc_cls=LedgerCorruptError
            ),
            usage_record_id=_require_optional_non_empty_str(
                raw.get("usage_record_id"), "usage_record_id", exc_cls=LedgerCorruptError
            ),
            settled_at=_require_optional_non_empty_str(
                raw.get("settled_at"), "settled_at", exc_cls=LedgerCorruptError
            ),
            release_reason=release_reason,
            released_at=_require_optional_non_empty_str(
                raw.get("released_at"), "released_at", exc_cls=LedgerCorruptError
            ),
            unresolved_reason=_require_optional_non_empty_str(
                raw.get("unresolved_reason"), "unresolved_reason", exc_cls=LedgerCorruptError
            ),
            unresolved_at=_require_optional_non_empty_str(
                raw.get("unresolved_at"), "unresolved_at", exc_cls=LedgerCorruptError
            ),
            reconciliation_status=recon_status,
            reconciled_record_id=_require_optional_non_empty_str(
                raw.get("reconciled_record_id"), "reconciled_record_id", exc_cls=LedgerCorruptError
            ),
            reconciled_charge_micros=reconciled_charge,
            reconciled_at=_require_optional_non_empty_str(
                raw.get("reconciled_at"), "reconciled_at", exc_cls=LedgerCorruptError
            ),
            reconciliation_detail=_require_optional_non_empty_str(
                raw.get("reconciliation_detail"), "reconciliation_detail", exc_cls=LedgerCorruptError
            ),
        )


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    """Result of reconciling metered ledger steps against Core /v1/usage/records."""

    verified_steps: tuple[tuple[str, str], ...]
    unresolved_steps: tuple[tuple[str, str], ...]
    conflict_steps: tuple[tuple[str, str], ...]
    ledger_settled_micros: int
    core_matched_micros: int
    scoped_sum_matches: bool
    all_reconciled: bool
    details: dict[str, str]


@dataclass(frozen=True, slots=True)
class _ParsedCoreRecord:
    record_id: str
    response_id: str | None
    charge_micros: int | None
    wallet_debit_micros: int | None
    platform_covered: bool | None
    parse_error: str | None = None


def _parse_money_field(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, Mapping):
        currency = raw.get("currency")
        if currency is not None and currency != "USD":
            raise SpendCapError(f"{field_name} currency must be USD, got {currency!r}")
        if "amount" not in raw:
            raise SpendCapError(f"{field_name} object is missing amount")
        return usd_to_micros_ceil(raw["amount"])
    return usd_to_micros_ceil(raw)


def _parse_core_record(raw: Mapping[str, Any]) -> _ParsedCoreRecord | None:
    record_id_raw = raw.get("record_id")
    if type(record_id_raw) is not str or not record_id_raw.strip():
        return None
    record_id = record_id_raw
    response_id_raw = raw.get("response_id")
    response_id: str | None = None
    if response_id_raw is not None:
        if type(response_id_raw) is str and response_id_raw.strip():
            response_id = response_id_raw
        else:
            return _ParsedCoreRecord(
                record_id=record_id,
                response_id=None,
                charge_micros=None,
                wallet_debit_micros=None,
                platform_covered=None,
                parse_error="Core record has invalid response_id",
            )
    covered_raw = raw.get("platform_covered")
    if covered_raw is not None and type(covered_raw) is not bool:
        return _ParsedCoreRecord(
            record_id=record_id,
            response_id=response_id,
            charge_micros=None,
            wallet_debit_micros=None,
            platform_covered=None,
            parse_error="Core record has invalid platform_covered flag",
        )
    platform_covered: bool | None = covered_raw
    funding_src = raw.get("funding_source")
    if platform_covered is None and funding_src == "covered":
        platform_covered = True
    elif platform_covered is None and funding_src == "ordinary":
        platform_covered = False

    charge_micros: int | None = None
    try:
        if "charge" in raw and raw["charge"] is not None:
            charge_micros = _parse_money_field(raw["charge"], field_name="charge")
        elif "charge_usd" in raw and raw["charge_usd"] is not None:
            charge_micros = usd_to_micros_ceil(raw["charge_usd"])
        elif "raw_charge_usd" in raw and raw["raw_charge_usd"] is not None:
            charge_micros = usd_to_micros_ceil(raw["raw_charge_usd"])
        elif "cost_usd" in raw and raw["cost_usd"] is not None:
            charge_micros = usd_to_micros_ceil(raw["cost_usd"])
        elif "charge_micros" in raw and raw["charge_micros"] is not None:
            charge_micros = _require_non_negative_int(raw["charge_micros"], "charge_micros")
        else:
            return _ParsedCoreRecord(
                record_id=record_id,
                response_id=response_id,
                charge_micros=None,
                wallet_debit_micros=None,
                platform_covered=platform_covered,
                parse_error="Core record is missing charge amount",
            )
    except SpendCapError as error:
        return _ParsedCoreRecord(
            record_id=record_id,
            response_id=response_id,
            charge_micros=None,
            wallet_debit_micros=None,
            platform_covered=platform_covered,
            parse_error=f"Core record charge invalid: {error.detail}",
        )

    wallet_debit_micros: int | None = None
    try:
        if "wallet_debit" in raw and raw["wallet_debit"] is not None:
            wallet_debit_micros = _parse_money_field(raw["wallet_debit"], field_name="wallet_debit")
        elif "wallet_debit_usd" in raw and raw["wallet_debit_usd"] is not None:
            wallet_debit_micros = usd_to_micros_ceil(raw["wallet_debit_usd"])
        elif "debit_usd" in raw and raw["debit_usd"] is not None:
            wallet_debit_micros = usd_to_micros_ceil(raw["debit_usd"])
        elif "wallet_debit_micros" in raw and raw["wallet_debit_micros"] is not None:
            wallet_debit_micros = _require_non_negative_int(raw["wallet_debit_micros"], "wallet_debit_micros")
    except SpendCapError as error:
        return _ParsedCoreRecord(
            record_id=record_id,
            response_id=response_id,
            charge_micros=charge_micros,
            wallet_debit_micros=None,
            platform_covered=platform_covered,
            parse_error=f"Core record wallet_debit invalid: {error.detail}",
        )

    return _ParsedCoreRecord(
        record_id=record_id,
        response_id=response_id,
        charge_micros=charge_micros,
        wallet_debit_micros=wallet_debit_micros,
        platform_covered=platform_covered,
        parse_error=None,
    )


def _invoke_binding_check(
    check: Callable[..., bool], *, binding_id: str, run_id: str, generation: int
) -> bool:
    try:
        sig = inspect.signature(check)
        positional = [
            param
            for param in sig.parameters.values()
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(param.kind is inspect.Parameter.VAR_POSITIONAL for param in sig.parameters.values())
    except (TypeError, ValueError):
        positional = []
        has_varargs = False
    if not positional and not has_varargs:
        return bool(check())
    return bool(check(binding_id, run_id, generation))


class SpendCapLedger:
    """Durable, thread-safe integer micro-USD spend-cap ledger for one bound advisor run."""

    def __init__(
        self,
        path: Path | str,
        *,
        binding_id: str,
        run_id: str,
        generation: int,
        spend_cap_usd_micros: int,
        overall_envelope_micros: int | None = None,
        allow_unpriced_subscription: bool = False,
    ) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._binding_id = _require_non_empty_str(binding_id, "binding_id")
        self._run_id = _require_non_empty_str(run_id, "run_id")
        self._generation = _require_non_negative_int(generation, "generation")
        self._spend_cap_usd_micros = _require_non_negative_int(spend_cap_usd_micros, "spend_cap_usd_micros")
        self._overall_envelope_micros = (
            None
            if overall_envelope_micros is None
            else _require_non_negative_int(overall_envelope_micros, "overall_envelope_micros")
        )
        if type(allow_unpriced_subscription) is not bool:
            raise SpendCapError("allow_unpriced_subscription must be a boolean")
        self._allow_unpriced_subscription = allow_unpriced_subscription
        self._steps: dict[str, StepRecord] = {}
        self._lease_renewals: list[LeaseRenewalRecord] = []

        with self._lock:
            existing = _read_regular_file(self._path)
            if existing is None:
                self._persist_unlocked(self._steps, self._lease_renewals)
            else:
                loaded_cfg, loaded_steps, loaded_renewals = self._decode_file_bytes(existing)
                expected_cfg = (
                    self._binding_id,
                    self._run_id,
                    self._generation,
                    self._spend_cap_usd_micros,
                    self._overall_envelope_micros,
                    self._allow_unpriced_subscription,
                )
                if loaded_cfg != expected_cfg:
                    raise BindingMismatchError(
                        "existing spend-cap ledger binding/cap configuration does not match"
                    )
                self._steps = loaded_steps
                self._lease_renewals = loaded_renewals

    @classmethod
    def load(cls, path: Path | str) -> SpendCapLedger:
        """Load an existing persisted spend-cap ledger directly from disk."""
        resolved = Path(path)
        raw = _read_regular_file(resolved)
        if raw is None:
            raise LedgerCorruptError(f"spend-cap ledger file does not exist: {resolved}")
        cfg, steps, renewals = cls._decode_file_bytes(raw)
        binding_id, run_id, generation, cap_micros, overall_micros, allow_unpriced = cfg
        instance = cls.__new__(cls)
        instance._path = resolved
        instance._lock = threading.Lock()
        instance._binding_id = binding_id
        instance._run_id = run_id
        instance._generation = generation
        instance._spend_cap_usd_micros = cap_micros
        instance._overall_envelope_micros = overall_micros
        instance._allow_unpriced_subscription = allow_unpriced
        instance._steps = steps
        instance._lease_renewals = renewals
        return instance

    @staticmethod
    def _decode_file_bytes(
        raw: bytes,
    ) -> tuple[
        tuple[str, str, int, int, int | None, bool],
        dict[str, StepRecord],
        list[LeaseRenewalRecord],
    ]:
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except LedgerCorruptError:
            raise
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise LedgerCorruptError(f"invalid spend-cap ledger JSON: {error}") from error
        if not isinstance(data, Mapping):
            raise LedgerCorruptError("spend-cap ledger root must be an object")
        if data.get("schema") != LEDGER_SCHEMA:
            raise LedgerCorruptError(f"unsupported spend-cap ledger schema: {data.get('schema')!r}")
        binding_id = _require_non_empty_str(data.get("binding_id"), "binding_id", exc_cls=LedgerCorruptError)
        run_id = _require_non_empty_str(data.get("run_id"), "run_id", exc_cls=LedgerCorruptError)
        generation = _require_non_negative_int(data.get("generation"), "generation", exc_cls=LedgerCorruptError)
        cap_micros = _require_non_negative_int(
            data.get("spend_cap_usd_micros"), "spend_cap_usd_micros", exc_cls=LedgerCorruptError
        )
        overall_raw = data.get("overall_envelope_micros")
        overall_micros = (
            None
            if overall_raw is None
            else _require_non_negative_int(overall_raw, "overall_envelope_micros", exc_cls=LedgerCorruptError)
        )
        allow_unpriced = data.get("allow_unpriced_subscription")
        if type(allow_unpriced) is not bool:
            raise LedgerCorruptError("allow_unpriced_subscription must be a boolean")
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise LedgerCorruptError("steps must be a list")
        steps: dict[str, StepRecord] = {}
        for item in raw_steps:
            record = StepRecord.from_payload(item)
            key = _step_key(record.turn_id, record.step_id)
            if key in steps:
                raise LedgerCorruptError(f"duplicate step entry for ({record.turn_id!r}, {record.step_id!r})")
            steps[key] = record
        raw_renewals = data.get("lease_renewals", [])
        if not isinstance(raw_renewals, list):
            raise LedgerCorruptError("lease_renewals must be a list")
        renewals = [LeaseRenewalRecord.from_payload(item) for item in raw_renewals]
        return (binding_id, run_id, generation, cap_micros, overall_micros, allow_unpriced), steps, renewals

    def _serialize_payload(
        self, steps: Mapping[str, StepRecord], renewals: list[LeaseRenewalRecord]
    ) -> dict[str, Any]:
        return {
            "schema": LEDGER_SCHEMA,
            "binding_id": self._binding_id,
            "run_id": self._run_id,
            "generation": self._generation,
            "spend_cap_usd_micros": self._spend_cap_usd_micros,
            "overall_envelope_micros": self._overall_envelope_micros,
            "allow_unpriced_subscription": self._allow_unpriced_subscription,
            "steps": [step.to_payload() for step in steps.values()],
            "lease_renewals": [renewal.to_payload() for renewal in renewals],
        }

    def _persist_unlocked(
        self, steps: Mapping[str, StepRecord], renewals: list[LeaseRenewalRecord]
    ) -> None:
        _atomic_write_json(self._path, self._serialize_payload(steps, renewals))

    @property
    def path(self) -> Path:
        return self._path

    @property
    def binding_id(self) -> str:
        return self._binding_id

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def spend_cap_usd_micros(self) -> int:
        return self._spend_cap_usd_micros

    @property
    def overall_envelope_micros(self) -> int | None:
        return self._overall_envelope_micros

    @property
    def allow_unpriced_subscription(self) -> bool:
        return self._allow_unpriced_subscription

    def _effective_cap_unlocked(self) -> int:
        if self._overall_envelope_micros is None:
            return self._spend_cap_usd_micros
        return min(self._spend_cap_usd_micros, self._overall_envelope_micros)

    def _totals_unlocked(
        self, steps: Mapping[str, StepRecord]
    ) -> tuple[int, int, int, int, dict[str, int]]:
        settled = 0
        reserved = 0
        unresolved_count = 0
        by_basis: dict[str, int] = {}
        for step in steps.values():
            if step.status is StepStatus.SETTLED:
                amount = step.active_settled_micros()
                settled += amount
                basis_key = (
                    step.funding_basis.value
                    if step.funding_basis is not None
                    else FundingBasis.UNREPORTED.value
                )
                by_basis[basis_key] = by_basis.get(basis_key, 0) + amount
            elif step.status is StepStatus.RESERVED:
                reserved += step.held_micros()
            elif step.status is StepStatus.UNRESOLVED:
                reserved += step.held_micros()
                unresolved_count += 1
        cap_remaining = self._spend_cap_usd_micros - settled - reserved
        if self._overall_envelope_micros is not None:
            overall_remaining = self._overall_envelope_micros - settled - reserved
            raw_available = min(cap_remaining, overall_remaining)
        else:
            raw_available = cap_remaining
        available = max(0, raw_available)
        return settled, reserved, available, unresolved_count, by_basis

    @property
    def effective_cap_micros(self) -> int:
        with self._lock:
            return self._effective_cap_unlocked()

    @property
    def settled_micros(self) -> int:
        with self._lock:
            settled, _, _, _, _ = self._totals_unlocked(self._steps)
            return settled

    @property
    def reserved_micros(self) -> int:
        with self._lock:
            _, reserved, _, _, _ = self._totals_unlocked(self._steps)
            return reserved

    @property
    def available_micros(self) -> int:
        with self._lock:
            _, _, available, _, _ = self._totals_unlocked(self._steps)
            return available

    @property
    def unresolved_count(self) -> int:
        with self._lock:
            _, _, _, unresolved_count, _ = self._totals_unlocked(self._steps)
            return unresolved_count

    @property
    def lease_renewals(self) -> tuple[LeaseRenewalRecord, ...]:
        with self._lock:
            return tuple(self._lease_renewals)

    def get_step(self, turn_id: str, step_id: str) -> StepRecord | None:
        t_id = _require_non_empty_str(turn_id, "turn_id")
        s_id = _require_non_empty_str(step_id, "step_id")
        with self._lock:
            return self._steps.get(_step_key(t_id, s_id))

    def steps(self) -> tuple[StepRecord, ...]:
        with self._lock:
            return tuple(self._steps.values())

    def summary(self) -> dict[str, Any]:
        """Export exact integer totals and funding-basis breakdown for the bound run."""
        with self._lock:
            settled, reserved, available, unresolved_count, by_basis = self._totals_unlocked(self._steps)
            return {
                "binding_id": self._binding_id,
                "run_id": self._run_id,
                "generation": self._generation,
                "cap_micros": self._spend_cap_usd_micros,
                "overall_envelope_micros": self._overall_envelope_micros,
                "effective_cap_micros": self._effective_cap_unlocked(),
                "allow_unpriced_subscription": self._allow_unpriced_subscription,
                "settled_micros": settled,
                "reserved_micros": reserved,
                "available_micros": available,
                "unresolved_count": unresolved_count,
                "by_funding_basis": dict(sorted(by_basis.items())),
                "step_count": len(self._steps),
                "lease_renewal_count": len(self._lease_renewals),
            }

    def record_lease_renewal(
        self, lease_id: str, *, renewed_at: str | None = None
    ) -> LeaseRenewalRecord:
        """Record a session lease renewal; renewing a lease NEVER replenishes spend_cap_usd_micros."""
        validated_lease = _require_non_empty_str(lease_id, "lease_id")
        timestamp = _utc_now() if renewed_at is None else _require_non_empty_str(renewed_at, "renewed_at")
        with self._lock:
            entry = LeaseRenewalRecord(
                lease_id=validated_lease,
                renewed_at=timestamp,
                cap_micros_unchanged=self._spend_cap_usd_micros,
            )
            next_renewals = [*self._lease_renewals, entry]
            self._persist_unlocked(self._steps, next_renewals)
            self._lease_renewals = next_renewals
            return entry

    def reserve_step(
        self,
        turn_id: str,
        step_id: str,
        generation: int,
        *,
        requested_micros: int,
        is_unpriced_route: bool = False,
        active_binding_check: Callable[..., bool] | None = None,
        overall_remaining_micros: int | None = None,
    ) -> StepReservation:
        """Atomically serialize and persist a step reservation against the run's spend cap."""
        t_id = _require_non_empty_str(turn_id, "turn_id")
        s_id = _require_non_empty_str(step_id, "step_id")
        gen = _require_non_negative_int(generation, "generation")
        req_units = _require_non_negative_int(requested_micros, "requested_micros")
        if type(is_unpriced_route) is not bool:
            raise SpendCapError("is_unpriced_route must be a boolean")
        if overall_remaining_micros is not None:
            _require_non_negative_int(overall_remaining_micros, "overall_remaining_micros")

        with self._lock:
            if gen != self._generation:
                raise BindingMismatchError(
                    f"generation mismatch: expected {self._generation}, got {gen}"
                )
            if active_binding_check is not None and not _invoke_binding_check(
                active_binding_check,
                binding_id=self._binding_id,
                run_id=self._run_id,
                generation=self._generation,
            ):
                raise BindingMismatchError("active binding check failed")

            if is_unpriced_route and not self._allow_unpriced_subscription:
                raise UnpricedFallbackRefusedError(
                    "USD-only spend cap never authorizes an unpriced subscription fallback"
                )

            key = _step_key(t_id, s_id)
            existing = self._steps.get(key)
            if existing is not None:
                if existing.status is StepStatus.RESERVED:
                    if (
                        existing.generation == gen
                        and existing.requested_micros == req_units
                        and existing.is_unpriced_route == is_unpriced_route
                    ):
                        return existing.to_reservation(
                            binding_id=self._binding_id, run_id=self._run_id
                        )
                    raise SettlementConflictError(
                        f"step ({t_id!r}, {s_id!r}) is already reserved with conflicting parameters"
                    )
                if existing.status is StepStatus.UNRESOLVED:
                    raise UnresolvedSpendHoldError(
                        f"step ({t_id!r}, {s_id!r}) is unresolved and holding its reservation"
                    )
                raise SettlementConflictError(
                    f"step ({t_id!r}, {s_id!r}) is already {existing.status.value}"
                )

            _, _, available, unresolved_count, _ = self._totals_unlocked(self._steps)
            if unresolved_count > 0:
                raise UnresolvedSpendHoldError(
                    f"further spend halted while {unresolved_count} prior step(s) remain unresolved"
                )

            if is_unpriced_route:
                if req_units != 0:
                    raise SpendCapError("unpriced route reservation must request 0 USD micro-units")
                reserved_units = 0
            else:
                effective_available = (
                    available
                    if overall_remaining_micros is None
                    else min(available, overall_remaining_micros)
                )
                if effective_available <= 0 or req_units > effective_available:
                    raise SpendCapExceededError(
                        f"requested {req_units} exceeds available budget {effective_available}"
                    )
                if req_units == 0:
                    raise SpendCapError("metered step reservation must request a positive amount")
                reserved_units = req_units

            now = _utc_now()
            record = StepRecord(
                turn_id=t_id,
                step_id=s_id,
                generation=gen,
                status=StepStatus.RESERVED,
                is_unpriced_route=is_unpriced_route,
                requested_micros=req_units,
                reserved_micros=reserved_units,
                shoal_max_charge_usd=format_shoal_max_charge_usd(reserved_units),
                created_at=now,
            )
            next_steps = dict(self._steps)
            next_steps[key] = record
            self._persist_unlocked(next_steps, self._lease_renewals)
            self._steps = next_steps
            return record.to_reservation(binding_id=self._binding_id, run_id=self._run_id)

    def settle_step(
        self,
        turn_id: str,
        step_id: str,
        *,
        raw_charge_usd: Decimal | str,
        funding_basis: FundingBasis | str,
        role: str,
        model: str,
        checkpoint: str | None,
        input_tokens: int,
        output_tokens: int,
        receipt_id: str,
        response_id: str | None = None,
        usage_record_id: str | None = None,
        wallet_debit_usd: Decimal | str | None = None,
    ) -> StepRecord:
        """Settle a reserved (or previously unresolved) step once, idempotently."""
        t_id = _require_non_empty_str(turn_id, "turn_id")
        s_id = _require_non_empty_str(step_id, "step_id")
        parsed_charge = _parse_non_negative_decimal(raw_charge_usd, name="raw_charge_usd")
        canonical_charge = _canonical_decimal_str(parsed_charge)
        settled_units = usd_to_micros_ceil(parsed_charge)
        basis = _parse_funding_basis(funding_basis)
        validated_role = _require_non_empty_str(role, "role")
        validated_model = _require_non_empty_str(model, "model")
        validated_checkpoint = _require_optional_non_empty_str(checkpoint, "checkpoint")
        in_tok = _require_non_negative_int(input_tokens, "input_tokens")
        out_tok = _require_non_negative_int(output_tokens, "output_tokens")
        validated_receipt = _require_non_empty_str(receipt_id, "receipt_id")
        validated_response = _require_optional_non_empty_str(response_id, "response_id")
        validated_usage_record = _require_optional_non_empty_str(usage_record_id, "usage_record_id")

        wallet_debit_units: int | None
        if wallet_debit_usd is not None:
            wallet_debit_units = usd_to_micros_ceil(wallet_debit_usd)
        elif basis is FundingBasis.COVERED_ZERO:
            wallet_debit_units = 0
        else:
            wallet_debit_units = None

        if basis is FundingBasis.COVERED_ZERO and wallet_debit_units not in (None, 0):
            raise SettlementConflictError("covered_zero funding basis requires zero wallet debit")

        with self._lock:
            key = _step_key(t_id, s_id)
            existing = self._steps.get(key)
            if existing is None:
                raise StepNotFoundError(f"unknown step ({t_id!r}, {s_id!r})")

            if basis is FundingBasis.UNPRICED:
                if not existing.is_unpriced_route or not self._allow_unpriced_subscription:
                    raise UnpricedFallbackRefusedError(
                        "cannot settle a metered step with unpriced funding basis"
                    )
                if settled_units != 0:
                    raise SettlementConflictError("unpriced funding basis cannot carry a positive charge")
            elif existing.is_unpriced_route:
                raise SettlementConflictError("unpriced route must settle with unpriced funding basis")

            if existing.status is StepStatus.RELEASED:
                raise SettlementConflictError(
                    f"step ({t_id!r}, {s_id!r}) was already released as a no-effect refusal"
                )

            if existing.status is StepStatus.SETTLED:
                existing_sig = (
                    existing.raw_charge_usd,
                    existing.settled_micros,
                    existing.wallet_debit_micros,
                    existing.funding_basis,
                    existing.role,
                    existing.model,
                    existing.checkpoint,
                    existing.input_tokens,
                    existing.output_tokens,
                    existing.receipt_id,
                    existing.response_id,
                    existing.usage_record_id,
                )
                incoming_sig = (
                    canonical_charge,
                    settled_units,
                    wallet_debit_units,
                    basis,
                    validated_role,
                    validated_model,
                    validated_checkpoint,
                    in_tok,
                    out_tok,
                    validated_receipt,
                    validated_response,
                    validated_usage_record,
                )
                if existing_sig == incoming_sig:
                    return existing
                raise SettlementConflictError(
                    f"conflicting settlement payload for already-settled step ({t_id!r}, {s_id!r})"
                )

            now = _utc_now()
            updated = replace(
                existing,
                status=StepStatus.SETTLED,
                raw_charge_usd=canonical_charge,
                settled_micros=settled_units,
                wallet_debit_micros=wallet_debit_units,
                funding_basis=basis,
                role=validated_role,
                model=validated_model,
                checkpoint=validated_checkpoint,
                input_tokens=in_tok,
                output_tokens=out_tok,
                receipt_id=validated_receipt,
                response_id=validated_response if validated_response is not None else existing.response_id,
                usage_record_id=(
                    validated_usage_record if validated_usage_record is not None else existing.usage_record_id
                ),
                settled_at=now,
                unresolved_reason=None,
                unresolved_at=None,
            )
            next_steps = dict(self._steps)
            next_steps[key] = updated
            self._persist_unlocked(next_steps, self._lease_renewals)
            self._steps = next_steps
            return updated

    def release_no_effect_refusal(
        self, turn_id: str, step_id: str, reason: NoEffectRefusalReason | str
    ) -> StepRecord:
        """Release a step reservation ONLY on a proven no-effect refusal."""
        t_id = _require_non_empty_str(turn_id, "turn_id")
        s_id = _require_non_empty_str(step_id, "step_id")
        parsed_reason = _parse_refusal_reason(reason)

        with self._lock:
            key = _step_key(t_id, s_id)
            existing = self._steps.get(key)
            if existing is None:
                raise StepNotFoundError(f"unknown step ({t_id!r}, {s_id!r})")
            if existing.status is StepStatus.RELEASED:
                if existing.release_reason is parsed_reason:
                    return existing
                raise SettlementConflictError(
                    f"step ({t_id!r}, {s_id!r}) was already released with reason {existing.release_reason}"
                )
            if existing.status is not StepStatus.RESERVED:
                raise SettlementConflictError(
                    f"cannot release step ({t_id!r}, {s_id!r}) in status {existing.status.value}"
                )
            updated = replace(
                existing,
                status=StepStatus.RELEASED,
                release_reason=parsed_reason,
                released_at=_utc_now(),
            )
            next_steps = dict(self._steps)
            next_steps[key] = updated
            self._persist_unlocked(next_steps, self._lease_renewals)
            self._steps = next_steps
            return updated

    def mark_step_unresolved(
        self,
        turn_id: str,
        step_id: str,
        reason: str,
        *,
        response_id: str | None = None,
        usage_record_id: str | None = None,
    ) -> StepRecord:
        """Mark a step unresolved, retaining its reservation and halting further metered spend."""
        t_id = _require_non_empty_str(turn_id, "turn_id")
        s_id = _require_non_empty_str(step_id, "step_id")
        validated_reason = _require_non_empty_str(reason, "reason")
        validated_response = _require_optional_non_empty_str(response_id, "response_id")
        validated_usage_record = _require_optional_non_empty_str(usage_record_id, "usage_record_id")

        with self._lock:
            key = _step_key(t_id, s_id)
            existing = self._steps.get(key)
            if existing is None:
                raise StepNotFoundError(f"unknown step ({t_id!r}, {s_id!r})")
            if existing.status is StepStatus.RELEASED:
                raise SettlementConflictError(
                    f"cannot mark released step ({t_id!r}, {s_id!r}) unresolved"
                )
            next_response = validated_response if validated_response is not None else existing.response_id
            next_usage = validated_usage_record if validated_usage_record is not None else existing.usage_record_id
            if (
                existing.status is StepStatus.UNRESOLVED
                and existing.unresolved_reason == validated_reason
                and existing.response_id == next_response
                and existing.usage_record_id == next_usage
            ):
                return existing
            updated = replace(
                existing,
                status=StepStatus.UNRESOLVED,
                response_id=next_response,
                usage_record_id=next_usage,
                unresolved_reason=validated_reason,
                unresolved_at=_utc_now(),
                reconciliation_status=ReconciliationStatus.UNRESOLVED,
            )
            next_steps = dict(self._steps)
            next_steps[key] = updated
            self._persist_unlocked(next_steps, self._lease_renewals)
            self._steps = next_steps
            return updated

    def reconcile_core_usage_records(
        self, core_records: Iterable[Mapping[str, Any]]
    ) -> ReconciliationReport:
        """Join settled/unresolved metered steps strictly against Core /v1/usage/records.

        Joins strictly by ``usage_record_id == record_id`` (cross-checking ``response_id``
        when present) or uniquely matched ``response_id`` for delayed records. Never
        substitutes a Shoal receipt ID or an account-wide delta. Retains reservation and
        marks any missing or conflicting step as ``unresolved``.
        """
        by_record_id: dict[str, list[_ParsedCoreRecord]] = {}
        by_response_id: dict[str, list[_ParsedCoreRecord]] = {}
        seen_exact_by_record: dict[str, set[_ParsedCoreRecord]] = {}

        for raw in core_records:
            if not isinstance(raw, Mapping):
                continue
            parsed = _parse_core_record(raw)
            if parsed is None:
                continue
            seen = seen_exact_by_record.setdefault(parsed.record_id, set())
            if parsed in seen:
                continue
            seen.add(parsed)
            by_record_id.setdefault(parsed.record_id, []).append(parsed)
            if parsed.response_id is not None:
                by_response_id.setdefault(parsed.response_id, []).append(parsed)

        with self._lock:
            next_steps = dict(self._steps)
            now = _utc_now()
            verified: list[tuple[str, str]] = []
            unresolved: list[tuple[str, str]] = []
            conflicts: list[tuple[str, str]] = []
            details: dict[str, str] = {}

            candidate_keys: list[str] = [
                key
                for key, step in self._steps.items()
                if not step.is_unpriced_route and step.status in (StepStatus.SETTLED, StepStatus.UNRESOLVED)
            ]

            # Detect duplicate Core identity claims across distinct steps in this ledger.
            record_claims: dict[str, list[str]] = {}
            response_claims: dict[str, list[str]] = {}
            for key in candidate_keys:
                step = self._steps[key]
                if step.usage_record_id is not None:
                    record_claims.setdefault(step.usage_record_id, []).append(key)
                elif step.response_id is not None:
                    response_claims.setdefault(step.response_id, []).append(key)

            claimed_record_owner: dict[str, str] = {}
            matched_core_sum = 0
            verified_ledger_sum = 0

            for key in candidate_keys:
                step = self._steps[key]
                label = f"{step.turn_id}:{step.step_id}"
                pair = (step.turn_id, step.step_id)

                matched: _ParsedCoreRecord | None = None
                failure_kind: ReconciliationStatus | None = None
                failure_reason: str | None = None

                if step.usage_record_id is not None:
                    if len(record_claims.get(step.usage_record_id, ())) > 1:
                        failure_kind = ReconciliationStatus.CONFLICT
                        failure_reason = f"duplicate usage_record_id claim across steps: {step.usage_record_id}"
                    else:
                        rows = by_record_id.get(step.usage_record_id, [])
                        if not rows:
                            failure_kind = ReconciliationStatus.UNRESOLVED
                            failure_reason = f"Core record not found for usage_record_id={step.usage_record_id}"
                        elif len(rows) > 1:
                            failure_kind = ReconciliationStatus.CONFLICT
                            failure_reason = f"conflicting Core records for record_id={step.usage_record_id}"
                        else:
                            candidate = rows[0]
                            if (
                                step.response_id is not None
                                and candidate.response_id is not None
                                and step.response_id != candidate.response_id
                            ):
                                failure_kind = ReconciliationStatus.CONFLICT
                                failure_reason = (
                                    f"response_id mismatch for record_id={step.usage_record_id}: "
                                    f"step={step.response_id} core={candidate.response_id}"
                                )
                            else:
                                matched = candidate
                elif step.response_id is not None:
                    if len(response_claims.get(step.response_id, ())) > 1:
                        failure_kind = ReconciliationStatus.CONFLICT
                        failure_reason = f"ambiguous response_id shared by multiple steps: {step.response_id}"
                    else:
                        rows = by_response_id.get(step.response_id, [])
                        if not rows:
                            failure_kind = ReconciliationStatus.UNRESOLVED
                            failure_reason = f"Core record not found for response_id={step.response_id}"
                        elif len(rows) > 1:
                            failure_kind = ReconciliationStatus.CONFLICT
                            failure_reason = f"ambiguous Core records ({len(rows)}) for response_id={step.response_id}"
                        else:
                            matched = rows[0]
                else:
                    failure_kind = ReconciliationStatus.UNRESOLVED
                    failure_reason = (
                        "missing usage_record_id and response_id; Shoal receipt_id is never substituted"
                    )

                if matched is not None:
                    prior_owner = claimed_record_owner.get(matched.record_id)
                    if prior_owner is not None and prior_owner != key:
                        failure_kind = ReconciliationStatus.CONFLICT
                        failure_reason = f"Core record {matched.record_id} already matched to another step"
                        matched = None
                    else:
                        claimed_record_owner[matched.record_id] = key

                if matched is not None:
                    if matched.parse_error is not None or matched.charge_micros is None:
                        failure_kind = ReconciliationStatus.CONFLICT
                        failure_reason = matched.parse_error or "Core record charge could not be verified"
                    elif step.settled_micros is not None and matched.charge_micros != step.settled_micros:
                        failure_kind = ReconciliationStatus.CONFLICT
                        failure_reason = (
                            f"rounded charge mismatch: ledger={step.settled_micros} "
                            f"core={matched.charge_micros}"
                        )
                    else:
                        covered = (
                            matched.platform_covered is True
                            or step.funding_basis is FundingBasis.COVERED_ZERO
                        )
                        if (
                            matched.wallet_debit_micros is not None
                            and not covered
                            and matched.wallet_debit_micros != matched.charge_micros
                        ):
                            failure_kind = ReconciliationStatus.CONFLICT
                            failure_reason = (
                                f"non-covered wallet debit mismatch: debit={matched.wallet_debit_micros} "
                                f"charge={matched.charge_micros}"
                            )
                        elif (
                            step.funding_basis is FundingBasis.COVERED_ZERO
                            and matched.wallet_debit_micros not in (None, 0)
                        ):
                            failure_kind = ReconciliationStatus.CONFLICT
                            failure_reason = (
                                f"covered_zero step has non-zero Core wallet debit: {matched.wallet_debit_micros}"
                            )

                if failure_kind is not None:
                    assert failure_reason is not None
                    next_steps[key] = replace(
                        step,
                        status=StepStatus.UNRESOLVED,
                        unresolved_reason=failure_reason,
                        unresolved_at=now,
                        reconciliation_status=failure_kind,
                        reconciliation_detail=failure_reason,
                    )
                    details[label] = failure_reason
                    if failure_kind is ReconciliationStatus.CONFLICT:
                        conflicts.append(pair)
                    else:
                        unresolved.append(pair)
                    continue

                assert matched is not None and matched.charge_micros is not None
                inferred_basis = step.funding_basis
                if inferred_basis is None:
                    if matched.platform_covered is True and matched.wallet_debit_micros == 0:
                        inferred_basis = FundingBasis.COVERED_ZERO
                    elif matched.platform_covered is True:
                        inferred_basis = FundingBasis.INCLUDED
                    elif matched.platform_covered is False:
                        inferred_basis = FundingBasis.PURCHASED
                    else:
                        inferred_basis = FundingBasis.UNREPORTED
                next_wallet_debit = (
                    step.wallet_debit_micros
                    if step.wallet_debit_micros is not None
                    else matched.wallet_debit_micros
                )
                settled_amount = (
                    step.settled_micros if step.settled_micros is not None else matched.charge_micros
                )
                next_steps[key] = replace(
                    step,
                    status=StepStatus.SETTLED,
                    settled_micros=settled_amount,
                    raw_charge_usd=(
                        step.raw_charge_usd
                        if step.raw_charge_usd is not None
                        else format_shoal_max_charge_usd(settled_amount)
                    ),
                    wallet_debit_micros=next_wallet_debit,
                    funding_basis=inferred_basis,
                    response_id=step.response_id if step.response_id is not None else matched.response_id,
                    usage_record_id=matched.record_id,
                    settled_at=step.settled_at if step.settled_at is not None else now,
                    unresolved_reason=None,
                    unresolved_at=None,
                    reconciliation_status=ReconciliationStatus.VERIFIED,
                    reconciled_record_id=matched.record_id,
                    reconciled_charge_micros=matched.charge_micros,
                    reconciled_at=now,
                    reconciliation_detail=f"verified against Core record {matched.record_id}",
                )
                verified.append(pair)
                verified_ledger_sum += settled_amount
                matched_core_sum += matched.charge_micros
                details[label] = f"verified against Core record {matched.record_id}"

            self._persist_unlocked(next_steps, self._lease_renewals)
            self._steps = next_steps

            scoped_sum_matches = (
                not unresolved
                and not conflicts
                and verified_ledger_sum == matched_core_sum
            )
            return ReconciliationReport(
                verified_steps=tuple(verified),
                unresolved_steps=tuple(unresolved),
                conflict_steps=tuple(conflicts),
                ledger_settled_micros=verified_ledger_sum,
                core_matched_micros=matched_core_sum,
                scoped_sum_matches=scoped_sum_matches,
                all_reconciled=not unresolved and not conflicts,
                details=details,
            )
