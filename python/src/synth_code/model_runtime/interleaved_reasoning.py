"""Interleaved opaque/encrypted reasoning store scoped to (run, conversation, model) (SUB-633)."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

__all__ = [
    "InterleavedItem",
    "InterleavedReasoningStore",
    "PersistentReasoningError",
    "ReasoningContextKind",
    "ReasoningItemKind",
    "ReasoningScope",
    "ReasoningScopeMismatchError",
    "build_encrypted_reasoning_params",
]

_OPAQUE_REDACTED_PLACEHOLDER = "<redacted:opaque_reasoning>"


class ReasoningContextKind(StrEnum):
    """Distinct reasoning context categories (SUB-633)."""

    CURRENT_TURN_REPLAY = "current_turn_replay"
    CROSS_TURN_CONTEXT = "cross_turn_context"
    VISIBLE_SUMMARY = "visible_summary"
    PERSISTENT_MODE = "persistent_mode"


class ReasoningItemKind(StrEnum):
    """Item kinds stored in exact order inside ``InterleavedReasoningStore``."""

    OPAQUE_ENCRYPTED_REASONING = "opaque_encrypted_reasoning"
    VISIBLE_SUMMARY = "visible_summary"
    TOOL_CALL = "tool_call"
    TOOL_OUTPUT = "tool_output"


class PersistentReasoningError(RuntimeError):
    """Typed base error for persistent and interleaved reasoning state failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ReasoningScopeMismatchError(PersistentReasoningError):
    """Raised when opaque reasoning items are accessed or restored under a different scope."""

    def __init__(self, expected: ReasoningScope, actual: ReasoningScope) -> None:
        super().__init__(
            "reasoning_scope_mismatch",
            f"Interleaved reasoning scope mismatch: expected "
            f"(run={expected.run_id!r}, conv={expected.conversation_id!r}, model={expected.model_identity!r}), "
            f"got (run={actual.run_id!r}, conv={actual.conversation_id!r}, model={actual.model_identity!r})",
        )
        self.expected = expected
        self.actual = actual


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PersistentReasoningError("invalid_identifier", f"{name} must be a non-empty string")
    return value


def build_encrypted_reasoning_params(
    *, stateless_responses: bool, route_supports_encrypted: bool
) -> dict[str, Any]:
    """Request encrypted reasoning content for stateless Responses only when verified supported."""
    if stateless_responses and route_supports_encrypted:
        return {"store": False, "include": ["reasoning.encrypted_content"]}
    if stateless_responses:
        return {"store": False}
    return {}


@dataclass(frozen=True, slots=True)
class ReasoningScope:
    """Strict isolation scope for opaque/encrypted interleaved reasoning items."""

    run_id: str
    conversation_id: str
    model_identity: str

    def __post_init__(self) -> None:
        _require_non_empty("run_id", self.run_id)
        _require_non_empty("conversation_id", self.conversation_id)
        _require_non_empty("model_identity", self.model_identity)

    def to_dict(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "conversation_id": self.conversation_id,
            "model_identity": self.model_identity,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ReasoningScope:
        return cls(
            run_id=str(payload["run_id"]),
            conversation_id=str(payload["conversation_id"]),
            model_identity=str(payload["model_identity"]),
        )


@dataclass(frozen=True, slots=True)
class InterleavedItem:
    """One ordered entry in an interleaved reasoning + tool execution sequence.

    ``__repr__`` and ``__str__`` strictly redact opaque encrypted reasoning payloads
    so encrypted reasoning blobs never leak into logs or tracebacks.
    """

    item_id: str
    turn_id: str
    sequence: int
    kind: ReasoningItemKind
    context_kind: ReasoningContextKind
    payload: Mapping[str, Any]
    call_id: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty("item_id", self.item_id)
        _require_non_empty("turn_id", self.turn_id)
        if self.sequence < 0:
            raise PersistentReasoningError("invalid_sequence", "sequence must be non-negative")

    def __repr__(self) -> str:
        safe_payload = (
            _OPAQUE_REDACTED_PLACEHOLDER
            if self.kind == ReasoningItemKind.OPAQUE_ENCRYPTED_REASONING
            else f"keys={sorted(self.payload.keys())}"
        )
        return (
            f"InterleavedItem(item_id={self.item_id!r}, turn_id={self.turn_id!r}, "
            f"sequence={self.sequence}, kind={self.kind!r}, "
            f"context_kind={self.context_kind!r}, call_id={self.call_id!r}, "
            f"payload={safe_payload})"
        )

    __str__ = __repr__

    def to_wire(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self.payload))


class InterleavedReasoningStore:
    """Scoped store for ordered opaque/encrypted reasoning items, tool calls, and outputs."""

    def __init__(self, scope: ReasoningScope) -> None:
        self._scope = scope
        self._items: list[InterleavedItem] = []
        self._next_seq: int = 0
        self._compaction_generation: int = 0

    @property
    def scope(self) -> ReasoningScope:
        return self._scope

    @property
    def compaction_generation(self) -> int:
        return self._compaction_generation

    def __len__(self) -> int:
        return len(self._items)

    def _require_scope(self, scope: ReasoningScope) -> None:
        if scope != self._scope:
            raise ReasoningScopeMismatchError(self._scope, scope)

    def append_opaque_reasoning(
        self,
        scope: ReasoningScope,
        *,
        item_id: str,
        turn_id: str,
        encrypted_content: str,
        context_kind: ReasoningContextKind = ReasoningContextKind.CURRENT_TURN_REPLAY,
        summary_text: str | None = None,
    ) -> InterleavedItem:
        """Append an opaque encrypted reasoning item in exact sequence order."""
        self._require_scope(scope)
        _require_non_empty("encrypted_content", encrypted_content)
        payload: dict[str, Any] = {
            "id": item_id,
            "type": "reasoning",
            "encrypted_content": encrypted_content,
        }
        if summary_text is not None:
            payload["summary"] = [{"type": "summary_text", "text": summary_text}]
        item = InterleavedItem(
            item_id=item_id,
            turn_id=turn_id,
            sequence=self._next_seq,
            kind=ReasoningItemKind.OPAQUE_ENCRYPTED_REASONING,
            context_kind=context_kind,
            payload=payload,
        )
        self._next_seq += 1
        self._items.append(item)
        return item

    def append_visible_summary(
        self,
        scope: ReasoningScope,
        *,
        item_id: str,
        turn_id: str,
        text: str,
    ) -> InterleavedItem:
        """Append a user-visible reasoning summary distinct from opaque replay content."""
        self._require_scope(scope)
        item = InterleavedItem(
            item_id=item_id,
            turn_id=turn_id,
            sequence=self._next_seq,
            kind=ReasoningItemKind.VISIBLE_SUMMARY,
            context_kind=ReasoningContextKind.VISIBLE_SUMMARY,
            payload={"id": item_id, "type": "reasoning_summary", "text": text},
        )
        self._next_seq += 1
        self._items.append(item)
        return item

    def append_tool_call(
        self,
        scope: ReasoningScope,
        *,
        item_id: str,
        turn_id: str,
        call_id: str,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> InterleavedItem:
        self._require_scope(scope)
        _require_non_empty("call_id", call_id)
        _require_non_empty("tool_name", tool_name)
        item = InterleavedItem(
            item_id=item_id,
            turn_id=turn_id,
            sequence=self._next_seq,
            kind=ReasoningItemKind.TOOL_CALL,
            context_kind=ReasoningContextKind.CURRENT_TURN_REPLAY,
            payload={
                "id": item_id,
                "type": "function_call",
                "call_id": call_id,
                "name": tool_name,
                "arguments": copy.deepcopy(dict(arguments)),
            },
            call_id=call_id,
        )
        self._next_seq += 1
        self._items.append(item)
        return item

    def append_tool_output(
        self,
        scope: ReasoningScope,
        *,
        item_id: str,
        turn_id: str,
        call_id: str,
        output: Any,
    ) -> InterleavedItem:
        self._require_scope(scope)
        _require_non_empty("call_id", call_id)
        item = InterleavedItem(
            item_id=item_id,
            turn_id=turn_id,
            sequence=self._next_seq,
            kind=ReasoningItemKind.TOOL_OUTPUT,
            context_kind=ReasoningContextKind.CURRENT_TURN_REPLAY,
            payload={
                "id": item_id,
                "type": "function_call_output",
                "call_id": call_id,
                "output": copy.deepcopy(output),
            },
            call_id=call_id,
        )
        self._next_seq += 1
        self._items.append(item)
        return item

    def replay_items(
        self,
        scope: ReasoningScope,
        *,
        turn_id: str | None = None,
        include_cross_turn: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        """Return ordered wire items for provider replay strictly within the owning scope."""
        self._require_scope(scope)
        result: list[dict[str, Any]] = []
        for item in self._items:
            if item.kind == ReasoningItemKind.VISIBLE_SUMMARY:
                continue
            if turn_id is not None and item.turn_id != turn_id:
                if not include_cross_turn or item.context_kind != ReasoningContextKind.CROSS_TURN_CONTEXT:
                    continue
            result.append(item.to_wire())
        return tuple(result)

    def project_for_ui(self, scope: ReasoningScope) -> tuple[dict[str, Any], ...]:
        """Project safe items for UI rendering; strictly excludes opaque encrypted content."""
        self._require_scope(scope)
        projected: list[dict[str, Any]] = []
        for item in self._items:
            if item.kind == ReasoningItemKind.OPAQUE_ENCRYPTED_REASONING:
                # Never project opaque encrypted_content to UI; expose visible summary text only if present.
                summary_blocks = item.payload.get("summary")
                if isinstance(summary_blocks, list) and summary_blocks:
                    texts = [
                        str(block["text"])
                        for block in summary_blocks
                        if isinstance(block, Mapping) and "text" in block
                    ]
                    if texts:
                        projected.append(
                            {
                                "item_id": item.item_id,
                                "turn_id": item.turn_id,
                                "kind": str(ReasoningItemKind.VISIBLE_SUMMARY),
                                "text": "\n".join(texts),
                            }
                        )
                continue
            if item.kind == ReasoningItemKind.VISIBLE_SUMMARY:
                projected.append(
                    {
                        "item_id": item.item_id,
                        "turn_id": item.turn_id,
                        "kind": str(item.kind),
                        "text": str(item.payload.get("text", "")),
                    }
                )
            elif item.kind == ReasoningItemKind.TOOL_CALL:
                projected.append(
                    {
                        "item_id": item.item_id,
                        "turn_id": item.turn_id,
                        "kind": str(item.kind),
                        "call_id": item.call_id,
                        "tool_name": item.payload.get("name"),
                    }
                )
            elif item.kind == ReasoningItemKind.TOOL_OUTPUT:
                projected.append(
                    {
                        "item_id": item.item_id,
                        "turn_id": item.turn_id,
                        "kind": str(item.kind),
                        "call_id": item.call_id,
                    }
                )
        return tuple(projected)

    def project_for_logs(self, scope: ReasoningScope) -> tuple[dict[str, Any], ...]:
        """Project structured audit entries for logs; strictly omits opaque encrypted blobs."""
        self._require_scope(scope)
        entries: list[dict[str, Any]] = []
        for item in self._items:
            if item.kind == ReasoningItemKind.OPAQUE_ENCRYPTED_REASONING:
                entries.append(
                    {
                        "item_id": item.item_id,
                        "turn_id": item.turn_id,
                        "sequence": item.sequence,
                        "kind": str(item.kind),
                        "context_kind": str(item.context_kind),
                        "encrypted_content": _OPAQUE_REDACTED_PLACEHOLDER,
                    }
                )
            else:
                entries.append(
                    {
                        "item_id": item.item_id,
                        "turn_id": item.turn_id,
                        "sequence": item.sequence,
                        "kind": str(item.kind),
                        "context_kind": str(item.context_kind),
                        "call_id": item.call_id,
                    }
                )
        return tuple(entries)

    def clear_at_compaction_boundary(
        self, scope: ReasoningScope, *, keep_visible_summaries: bool = False
    ) -> int:
        """Clear opaque reasoning and pre-compaction items at a compaction boundary."""
        self._require_scope(scope)
        before = len(self._items)
        if keep_visible_summaries:
            self._items = [
                item for item in self._items if item.kind == ReasoningItemKind.VISIBLE_SUMMARY
            ]
        else:
            self._items.clear()
        self._compaction_generation += 1
        return before - len(self._items)

    def export_state(self, scope: ReasoningScope) -> dict[str, Any]:
        """Serialize scoped store state for durable reconnect recovery."""
        self._require_scope(scope)
        return {
            "scope": self._scope.to_dict(),
            "next_seq": self._next_seq,
            "compaction_generation": self._compaction_generation,
            "items": [
                {
                    "item_id": item.item_id,
                    "turn_id": item.turn_id,
                    "sequence": item.sequence,
                    "kind": str(item.kind),
                    "context_kind": str(item.context_kind),
                    "call_id": item.call_id,
                    "payload": copy.deepcopy(dict(item.payload)),
                }
                for item in self._items
            ],
        }

    @classmethod
    def restore_state(
        cls, payload: Mapping[str, Any], expected_scope: ReasoningScope
    ) -> InterleavedReasoningStore:
        """Restore persisted interleaved reasoning strictly if scope matches."""
        stored_scope = ReasoningScope.from_dict(payload["scope"])
        if stored_scope != expected_scope:
            raise ReasoningScopeMismatchError(expected_scope, stored_scope)
        store = cls(stored_scope)
        store._next_seq = int(payload["next_seq"])
        store._compaction_generation = int(payload.get("compaction_generation", 0))
        for raw in payload.get("items", ()):
            store._items.append(
                InterleavedItem(
                    item_id=str(raw["item_id"]),
                    turn_id=str(raw["turn_id"]),
                    sequence=int(raw["sequence"]),
                    kind=ReasoningItemKind(str(raw["kind"])),
                    context_kind=ReasoningContextKind(str(raw["context_kind"])),
                    payload=copy.deepcopy(dict(raw["payload"])),
                    call_id=None if raw.get("call_id") is None else str(raw["call_id"]),
                )
            )
        return store
