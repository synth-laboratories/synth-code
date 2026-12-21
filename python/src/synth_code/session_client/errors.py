"""Typed errors for the shared Synth Code session client."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = [
    "CursorDiscontinuityError",
    "DeliveryReconciliationError",
    "HistoryCursorMismatchError",
    "OperationConflictError",
    "SessionAttachError",
    "SessionClientError",
    "SessionNotFoundError",
    "StaleAttachmentError",
    "TargetResolutionError",
    "TurnControlError",
]


def _freeze_ids(ids: Mapping[str, object] | None) -> Mapping[str, object]:
    if not ids:
        return MappingProxyType({})
    return MappingProxyType(dict(ids))


class SessionClientError(Exception):
    """Base typed refusal for shared session-client boundaries."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        retryable: bool = False,
        in_doubt: bool = False,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        if not isinstance(code, str) or not code:
            raise ValueError("SessionClientError.code must be a non-empty string")
        if not isinstance(stage, str) or not stage:
            raise ValueError("SessionClientError.stage must be a non-empty string")
        if not isinstance(detail, str) or not detail:
            raise ValueError("SessionClientError.detail must be a non-empty string")
        super().__init__(f"{code} [{stage}]: {detail}")
        self.code = code
        self.stage = stage
        self.detail = detail
        self.retryable = retryable
        self.in_doubt = in_doubt
        self.ids = _freeze_ids(ids)

    def to_payload(self) -> dict[str, object]:
        return {
            "code": self.code,
            "stage": self.stage,
            "detail": self.detail,
            "retryable": self.retryable,
            "in_doubt": self.in_doubt,
            "ids": dict(self.ids),
        }


class SessionNotFoundError(SessionClientError):
    """The requested run does not exist or is not present in the bound state directory."""

    def __init__(self, detail: str, *, ids: Mapping[str, object] | None = None) -> None:
        super().__init__("session_not_found", "attach", detail, retryable=False, ids=ids)


class SessionAttachError(SessionClientError):
    """Attaching to or reopening an existing session failed validation or transport setup."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(code, "attach", detail, retryable=retryable, ids=ids)


class StaleAttachmentError(SessionClientError):
    """A command or callback referenced a detached or superseded attachment generation."""

    def __init__(self, detail: str, *, ids: Mapping[str, object] | None = None) -> None:
        super().__init__("stale_attachment", "attachment", detail, retryable=False, ids=ids)


class TargetResolutionError(SessionClientError):
    """A requested target role, node, or companion host could not be resolved safely."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(code, "target_resolution", detail, retryable=False, ids=ids)


class CursorDiscontinuityError(SessionClientError):
    """A live change batch had a gap or partial overlap relative to the reducer cursor."""

    def __init__(
        self,
        detail: str,
        *,
        expected_after: int,
        actual_after: int,
        actual_through: int,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        merged = {
            "expected_after": expected_after,
            "actual_after": actual_after,
            "actual_through": actual_through,
            **(dict(ids) if ids else {}),
        }
        super().__init__(
            "cursor_discontinuity",
            "reducer",
            detail,
            retryable=True,
            ids=merged,
        )
        self.expected_after = expected_after
        self.actual_after = actual_after
        self.actual_through = actual_through


class HistoryCursorMismatchError(SessionClientError):
    """An older history page violated the original history anchor or pagination monotonicity."""

    def __init__(self, detail: str, *, ids: Mapping[str, object] | None = None) -> None:
        super().__init__("history_cursor_mismatch", "history", detail, retryable=False, ids=ids)


class OperationConflictError(SessionClientError):
    """An authored operation ID was reused with conflicting content or unsafe replay."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        in_doubt: bool = False,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(
            code,
            "delivery",
            detail,
            retryable=False,
            in_doubt=in_doubt,
            ids=ids,
        )


class DeliveryReconciliationError(SessionClientError):
    """Delivery outcome could not be confirmed and requires explicit read-back reconciliation."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = True,
        in_doubt: bool = True,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(
            code,
            "delivery",
            detail,
            retryable=retryable,
            in_doubt=in_doubt,
            ids=ids,
        )


class TurnControlError(SessionClientError):
    """A Stop, Steer, or Queue control failed active-turn fencing or validation."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
        in_doubt: bool = False,
        ids: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(
            code,
            "turn_control",
            detail,
            retryable=retryable,
            in_doubt=in_doubt,
            ids=ids,
        )
