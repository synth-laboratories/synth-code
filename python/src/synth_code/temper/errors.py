"""Shared typed errors, limits, validation, and canonical hashing for project-local DAGs."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, TypeVar

__all__ = [
    "TEMPER_LIMITS",
    "TemperDagError",
    "TemperError",
    "TemperLimits",
    "TemperValidationError",
    "canonical_json_bytes",
    "freeze_json_value",
    "normalize_enum",
    "sha256_digest",
    "thaw_json_value",
    "validate_non_empty_text",
    "validate_non_negative_int",
    "validate_positive_int",
    "validate_semantic_id",
    "validate_sha256",
    "validate_timestamp_ms",
]

_EnumT = TypeVar("_EnumT", bound=StrEnum)

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


@dataclass(frozen=True, slots=True)
class TemperLimits:
    """Single authoritative resource and complexity budget for project-local DAGs."""

    id_chars_max: int = 128
    label_chars_max: int = 160
    summary_chars_max: int = 512
    dag_nodes_max: int = 128
    dag_edges_max: int = 512
    dag_node_attempts_max: int = 16
    dag_concurrent_nodes_max: int = 32


TEMPER_LIMITS: Final[TemperLimits] = TemperLimits()


class TemperError(RuntimeError):
    """Base typed error for all Temper automation operations."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail
        self.context: Mapping[str, Any] = (
            MappingProxyType(dict(context)) if context is not None else MappingProxyType({})
        )

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "service": "temper",
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
        }
        if self.context:
            body["context"] = thaw_json_value(self.context)
        return body


class TemperValidationError(TemperError, ValueError):
    """Raised when an automation spec, guard, action, or payload fails validation."""


class TemperDagError(TemperError):
    """Raised when DAG validation, execution, or receipt-backed recovery fails."""


def _has_control_chars(value: str) -> bool:
    return bool(_CONTROL_CHAR_RE.search(value))


def normalize_enum(value: object, enum_cls: type[_EnumT], field_name: str) -> _EnumT:
    """Strictly parse a closed StrEnum without implicit coercion or fallback."""
    if isinstance(value, enum_cls):
        return value
    valid = [member.value for member in enum_cls]
    if type(value) is str:
        try:
            return enum_cls(value)
        except ValueError as exc:
            raise TemperValidationError(
                f"invalid_{field_name}",
                "validation",
                f"{field_name} must be one of {valid} (got {value!r}).",
                context={"field": field_name, "valid": valid},
            ) from exc
    raise TemperValidationError(
        f"invalid_{field_name}",
        "validation",
        f"{field_name} must be one of {valid} (got {value!r}).",
        context={"field": field_name, "valid": valid},
    )


def validate_semantic_id(
    value: object,
    field_name: str,
    *,
    max_chars: int = TEMPER_LIMITS.id_chars_max,
) -> str:
    """Validate a non-empty identifier without whitespace or control characters."""
    if type(value) is not str:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a non-empty string (got {type(value).__name__}).",
        )
    if not value or any(ch.isspace() for ch in value) or _has_control_chars(value):
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be non-empty without whitespace or control characters.",
        )
    if len(value) > max_chars:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds maximum length of {max_chars} characters.",
        )
    return value


def validate_non_empty_text(
    value: object,
    field_name: str,
    *,
    allow_empty: bool = False,
    max_chars: int = TEMPER_LIMITS.summary_chars_max,
) -> str:
    """Validate human-readable text without control characters."""
    if type(value) is not str:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a string (got {type(value).__name__}).",
        )
    if _has_control_chars(value):
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must not contain control characters.",
        )
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must not be empty.",
        )
    if len(cleaned) > max_chars:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds maximum length of {max_chars} characters.",
        )
    return cleaned


def validate_sha256(value: object, field_name: str = "sha256") -> str:
    """Validate a 64-character lowercase hexadecimal SHA-256 digest."""
    if type(value) is not str or not _SHA256_RE.fullmatch(value):
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be a 64-character lowercase hex SHA-256 digest.",
        )
    return value


def validate_positive_int(
    value: object,
    field_name: str,
    *,
    maximum: int | None = None,
) -> int:
    """Validate a strict int >= 1 (rejecting bools)."""
    if type(value) is not int or value < 1:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be an integer >= 1 (got {value!r}).",
        )
    if maximum is not None and value > maximum:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds ceiling {maximum} (got {value}).",
        )
    return value


def validate_non_negative_int(
    value: object,
    field_name: str,
    *,
    maximum: int | None = None,
) -> int:
    """Validate a strict int >= 0 (rejecting bools)."""
    if type(value) is not int or value < 0:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} must be an integer >= 0 (got {value!r}).",
        )
    if maximum is not None and value > maximum:
        raise TemperValidationError(
            f"invalid_{field_name}",
            "validation",
            f"{field_name} exceeds ceiling {maximum} (got {value}).",
        )
    return value


def validate_timestamp_ms(value: object, field_name: str = "timestamp_ms") -> int:
    """Validate an observed epoch millisecond timestamp (strict non-negative int)."""
    return validate_non_negative_int(value, field_name)


def freeze_json_value(value: Any, *, field_name: str = "payload") -> Any:
    """Validate JSON-compatibility and deeply freeze mappings and sequences."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TemperValidationError(
                f"invalid_{field_name}",
                "validation",
                f"{field_name} must contain only finite JSON numbers.",
            )
        return value
    if isinstance(value, str):
        if _has_control_chars(value):
            raise TemperValidationError(
                f"invalid_{field_name}",
                "validation",
                f"{field_name} strings must not contain control characters.",
            )
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str or not key or _has_control_chars(key):
                raise TemperValidationError(
                    f"invalid_{field_name}",
                    "validation",
                    f"{field_name} mapping keys must be non-empty clean strings.",
                )
            frozen[key] = freeze_json_value(item, field_name=f"{field_name}.{key}")
        return MappingProxyType(frozen)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return tuple(freeze_json_value(item, field_name=field_name) for item in value)
    raise TemperValidationError(
        f"invalid_{field_name}",
        "validation",
        f"Unsupported JSON value type for {field_name}: {type(value).__name__}.",
    )


def thaw_json_value(value: Any) -> Any:
    """Convert frozen mappings/tuples back into plain JSON-serializable structures."""
    if isinstance(value, Mapping):
        return {k: thaw_json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [thaw_json_value(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    return value


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize a value into canonical UTF-8 JSON bytes for deterministic hashing."""
    plain = thaw_json_value(value)
    return json.dumps(
        plain,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def sha256_digest(value: Any) -> str:
    """Return the lowercase 64-char SHA-256 hex digest of a canonical JSON structure."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()
