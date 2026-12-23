"""Fixture source validation and bounded, push-only in-memory projections."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .contracts import (
    ContractError,
    Health,
    JsonObject,
    Refusal,
    RefusalCode,
    SourceSpec,
    Transport,
)
from .schemas import SchemaCatalog

__all__ = ("SourceProjection", "SourceSnapshot")


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    registration: SourceSpec
    health: Health
    fact: JsonObject | None
    frame: JsonObject | None
    sequence: int | None
    tail: str | None
    tail_start: int | None
    next_offset: int | None
    refusal: Refusal | None


@dataclass(frozen=True, slots=True)
class SourceCapture:
    registration: SourceSpec
    health: Health
    fact: bytes | None
    frame: bytes | None
    sequence: int | None
    tail: bytes | None
    next_offset: int | None
    refusal: Refusal | None

    def snapshot(self) -> SourceSnapshot:
        tail_start = None
        if self.tail is not None and self.next_offset is not None:
            tail_start = self.next_offset - len(self.tail)
        return SourceSnapshot(
            self.registration,
            self.health,
            json.loads(self.fact) if self.fact is not None else None,
            json.loads(self.frame) if self.frame is not None else None,
            self.sequence,
            self.tail.decode("utf-8") if self.tail is not None else None,
            tail_start,
            self.next_offset,
            self.refusal,
        )


class SourceProjection:
    """Collect one fixture source. Snapshots expose copies of retained JSON."""

    def __init__(
        self,
        plugin: str,
        spec: SourceSpec,
        schemas: SchemaCatalog,
        active: Callable[[], bool],
    ) -> None:
        self.plugin = plugin
        self.spec = spec
        self._schemas = schemas
        self._active = active
        self._fact: bytes | None = None
        self._revision = 0
        self.reset_live()

    @property
    def refusal(self) -> Refusal | None:
        return self._refusal

    @property
    def revision(self) -> int:
        return self._revision

    def reset_live(self) -> None:
        self._revision += 1
        self._health = Health.UNAVAILABLE
        self._frame: bytes | None = None
        self._sequence: int | None = None
        self._tail: bytes | None = b"" if self.spec.transport is Transport.OFFSET_APPEND else None
        self._next_offset = 0 if self._tail is not None else None
        self._refusal: Refusal | None = None

    def snapshot(self) -> SourceSnapshot:
        return self.capture().snapshot()

    def capture(self) -> SourceCapture:
        """Capture retained bytes without decoding JSON on a paint loop."""
        return SourceCapture(
            self.spec,
            self._health,
            self._fact,
            self._frame,
            self._sequence,
            self._tail,
            self._next_offset,
            self._refusal,
        )

    def publish_health(self, health: Health) -> Refusal | None:
        if not self._active():
            return self._error(RefusalCode.INACTIVE, "publish requires an active plugin").refusal
        if not isinstance(health, Health):
            return self._degrade(
                self._error(RefusalCode.PAYLOAD_INVALID, "expected a typed source health")
            )
        self._revision += 1
        self._health = health
        if health is Health.CONNECTED:
            self._refusal = None
        return None

    def publish_fact(self, payload: JsonObject) -> Refusal | None:
        if not self._active():
            return self._error(RefusalCode.INACTIVE, "publish requires an active plugin").refusal
        try:
            encoded = self._encode(payload)
        except ContractError as error:
            return self._degrade(error)
        self._revision += 1
        self._fact = encoded
        return None

    def publish_latest(self, sequence: int, payload: JsonObject) -> Refusal | None:
        if not self._active():
            return self._error(RefusalCode.INACTIVE, "publish requires an active plugin").refusal
        try:
            if self.spec.transport is not Transport.LATEST_VALUE:
                raise self._error(
                    RefusalCode.PAYLOAD_INVALID, "source transport requires offset append"
                )
            if type(sequence) is not int or sequence < 0:
                raise self._error(
                    RefusalCode.PAYLOAD_INVALID, "expected a nonnegative integer sequence"
                )
            if self._sequence is not None and sequence <= self._sequence:
                raise self._error(
                    RefusalCode.SEQUENCE_STALE,
                    "live sequence must advance",
                    self._sequence + 1,
                    sequence,
                )
            encoded = self._encode(payload)
        except ContractError as error:
            return self._degrade(error)
        self._revision += 1
        self._frame = encoded
        self._sequence = sequence
        return None

    def publish_append(self, offset: int, payload: JsonObject) -> Refusal | None:
        if not self._active():
            return self._error(RefusalCode.INACTIVE, "publish requires an active plugin").refusal
        try:
            budget = self.spec.bounds.max_tail_bytes
            if self._tail is None or self._next_offset is None or budget is None:
                raise self._error(
                    RefusalCode.PAYLOAD_INVALID, "source transport requires latest value"
                )
            if type(offset) is not int or offset < 0:
                raise self._error(
                    RefusalCode.PAYLOAD_INVALID, "expected a nonnegative UTF-8 byte offset"
                )
            if offset != self._next_offset:
                raise self._error(
                    RefusalCode.OFFSET_MISMATCH,
                    "append offset must equal the next UTF-8 byte position",
                    self._next_offset,
                    offset,
                )
            encoded = self._encode(payload)
            text = json.loads(encoded).get("text")
            if not isinstance(text, str) or not text:
                raise self._error(
                    RefusalCode.PAYLOAD_INVALID, "append payload requires nonempty text"
                )
            chunk = text.encode("utf-8")
        except ContractError as error:
            return self._degrade(error)

        retained_tail = (self._tail + chunk)[-budget:]
        # A bounded byte cut may bisect the first UTF-8 code point.
        first_code_point = 0
        while (
            first_code_point < len(retained_tail) and retained_tail[first_code_point] & 0xC0 == 0x80
        ):
            first_code_point += 1
        self._tail = retained_tail[first_code_point:]
        self._next_offset += len(chunk)
        self._revision += 1
        self._frame = encoded
        return None

    def _encode(self, payload: JsonObject) -> bytes:
        return self._schemas.encode(
            self.spec.schema_ref,
            self.spec.id,
            payload,
            self.spec.bounds.max_payload_bytes,
        )

    def _error(
        self,
        code: RefusalCode,
        detail: str,
        expected: int | None = None,
        actual: int | None = None,
    ) -> ContractError:
        return ContractError(Refusal(code, self.plugin, self.spec.id, detail, expected, actual))

    def _degrade(self, error: ContractError) -> Refusal:
        self._revision += 1
        self._health = Health.ERROR
        self._refusal = error.refusal
        return error.refusal
