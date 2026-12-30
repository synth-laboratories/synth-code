"""Typed Core accounting identities carried on an Inkling turn receipt.

Shoal can conditionally send a Core usage-record id and funding source on
`/v1/responses`. A bare `null` cannot say whether the service reported "none"
or never reported at all, so each field is either REPORTED with a value or
UNREPORTED with a typed reason. `shoal_receipt_id` stays the receipt key.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "AccountingField",
    "AccountingFieldStatus",
    "AccountingInvalid",
    "AccountingName",
    "UnreportedReason",
    "cut_without_count",
    "from_envelope",
    "from_receipt",
    "receipt_accounting",
]


class AccountingFieldStatus(StrEnum):
    REPORTED = "reported"
    UNREPORTED = "unreported"


class UnreportedReason(StrEnum):
    # The Shoal envelope carried no value for this field (production today).
    NOT_REPORTED_BY_SHOAL = "not_reported_by_shoal"
    # Shoal sent the key with a non-string or empty value; nothing was stored.
    INVALID_FROM_SHOAL = "invalid_from_shoal"
    # A receipt written before this marker existed recorded `null`.
    LEGACY_RECEIPT_NULL = "legacy_receipt_null"
    # ChatGPT subscription turns do not go through Shoal and have no Shoal usage record.
    INCLUDED_IN_CHATGPT_SUBSCRIPTION = "included_in_chatgpt_subscription"
    ON_DEVICE = "on_device"  # the model ran on this machine; nobody bills it
    BILLED_BY_PROVIDER = "billed_by_provider"  # the account behind the person's own key


class AccountingName(StrEnum):
    """Receipt key under `accounting`, and the flat Shoal/legacy key it came from."""

    USAGE_RECORD = "usage_record"
    FUNDING_SOURCE = "funding_source"

    @property
    def source_key(self) -> str:
        return "usage_record_id" if self is AccountingName.USAGE_RECORD else "funding_source"


class AccountingInvalid(ValueError):
    """A persisted accounting marker is not a shape this client wrote."""

    def __init__(self, name: AccountingName, cause: str) -> None:
        self.name = name
        self.cause = cause
        super().__init__(f"accounting.{name}: {cause}")


@dataclass(frozen=True, slots=True)
class AccountingField:
    status: AccountingFieldStatus
    value: str | None = None
    reason: UnreportedReason | None = None
    # For INVALID_FROM_SHOAL only: the JSON type Shoal sent, never the value.
    observed_type: str | None = None

    def __post_init__(self) -> None:
        reported = self.status is AccountingFieldStatus.REPORTED
        if reported != (self.value is not None) or reported == (self.reason is not None):
            raise ValueError("REPORTED carries a value only; UNREPORTED carries a reason only")
        if self.observed_type is not None and self.reason is not UnreportedReason.INVALID_FROM_SHOAL:
            raise ValueError("observed_type is only recorded for invalid Shoal values")

    @classmethod
    def reported(cls, value: str) -> AccountingField:
        return cls(AccountingFieldStatus.REPORTED, value=value)

    @classmethod
    def unreported(cls, reason: UnreportedReason, observed_type: str | None = None) -> AccountingField:
        return cls(AccountingFieldStatus.UNREPORTED, reason=reason, observed_type=observed_type)

    def to_json(self) -> dict[str, str]:
        if self.status is AccountingFieldStatus.REPORTED:
            return {"status": self.status.value, "value": self.value}
        marker = {"status": self.status.value, "reason": self.reason.value}
        if self.observed_type is not None:
            marker["observed_type"] = self.observed_type
        return marker


def _json_type(value: object) -> str:
    match value:
        case bool():
            return "boolean"
        case int() | float():
            return "number"
        case str():
            return "string"
        case list():
            return "array"
        case dict():
            return "object"
    return type(value).__name__


def from_envelope(envelope: Mapping[str, object], name: AccountingName) -> AccountingField:
    """Read one field from a Shoal response envelope without coercing it."""
    if name.source_key not in envelope or envelope[name.source_key] is None:
        return AccountingField.unreported(UnreportedReason.NOT_REPORTED_BY_SHOAL)
    value = envelope[name.source_key]
    if isinstance(value, str) and value:
        return AccountingField.reported(value)
    return AccountingField.unreported(UnreportedReason.INVALID_FROM_SHOAL, _json_type(value))


def receipt_accounting(envelope: Mapping[str, object]) -> dict[str, dict[str, str]]:
    return {name.value: from_envelope(envelope, name).to_json() for name in AccountingName}


def from_receipt(receipt: Mapping[str, object], name: AccountingName) -> AccountingField:
    """Read one field from a persisted turn receipt, new marker or legacy flat key."""
    accounting = receipt.get("accounting")
    if accounting is None:
        legacy = receipt.get(name.source_key)
        if legacy is None:
            return AccountingField.unreported(UnreportedReason.LEGACY_RECEIPT_NULL)
        if isinstance(legacy, str) and legacy:
            return AccountingField.reported(legacy)
        raise AccountingInvalid(name, f"legacy {name.source_key} is {_json_type(legacy)}, not a non-empty string")
    if not isinstance(accounting, Mapping) or not isinstance(marker := accounting.get(name.value), Mapping):
        raise AccountingInvalid(name, "marker missing or not an object")
    try:
        status = AccountingFieldStatus(marker.get("status"))
        if status is AccountingFieldStatus.REPORTED:
            value = marker.get("value")
            if not isinstance(value, str) or not value:
                raise AccountingInvalid(name, "reported value is not a non-empty string")
            return AccountingField.reported(value)
        observed = marker.get("observed_type")
        if observed is not None and not isinstance(observed, str):
            raise AccountingInvalid(name, "observed_type is not a string")
        return AccountingField.unreported(UnreportedReason(marker.get("reason")), observed)
    except AccountingInvalid:
        raise
    except ValueError as error:
        raise AccountingInvalid(name, str(error)) from error


def cut_without_count(finished: Mapping[str, Any]) -> bool:
    """Whether a turn ended before its answer did, and nobody reported what that answer used."""
    if (finished.get("outcome") or {}).get("kind") not in ("cancelled", "failed"):
        return False
    before = finished.get("completed_step_usage") or {}
    counted = finished.get("usage") is not None or finished.get("usage_ref") is not None
    return not counted and before.get("failed_attempt_usage") != "retained_in_completed_steps"
