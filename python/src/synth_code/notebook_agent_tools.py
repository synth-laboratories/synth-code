"""Tool use inside one approved notebook turn (SUB-1144).

The two halves never meet. A provider child has the network, and receives only messages and
tool definitions. This process has the notebook and no network: it runs each requested call
through ``notebook_mcp`` under grants minted for the turn, journals it, then sends the result
with the next model step. Nothing a note, a file or a model says can change what a grant names.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeAlias
from uuid import uuid4

from . import notebook_access as access
from . import notebook_mcp as mcp
from . import notebook_model_providers as providers
from . import notebook_threads as threads
from . import notebook_tool_journal as journal
from .limits import LIMITS
from .notebook_grant_binding import NotebookGrantBinding, NotebookMCPError
from .notebook_limited import cut_text
from .notebook_tool_journal import ToolCallRecord, ToolOutcome
from .notebook_tool_proposal import (
    ApprovedExcerpt,
    EditProposer,
    Project,
    ToolRefusal,
    TurnToolRefused,
)
from .notebook_tool_scope import ReadScope, TurnTool
from .notebook_tool_shape import ArgumentsInvalid, JsonValue, Shape, arguments_shape

__all__ = (
    "ApprovedExcerpt",
    "ApprovedTurn",
    "ModelStep",
    "StepRequest",
    "StepResult",
    "TokenUsage",
    "ToolRefusal",
    "ToolRequest",
    "TurnToolRefused",
    "TurnTools",
    "provider_step",
    "read_grant",
    "revoke_read_grant",
)

# Results go back to the provider child, whose whole request is capped at 512 KiB of JSON.
RESULT_BYTES_MAX = LIMITS.notebook_agent_tools_result_bytes_max
CALLS_MAX = LIMITS.notebook_agent_tools_calls_max
_REQUEST_TEXT_MAX = LIMITS.notebook_agent_tools_request_text_max
_READ_GRANT_SECONDS = int(providers.TURN_TIMEOUT_SECONDS) + 30

# Values this host supplies. A model is never asked for them and cannot send them.
_HOST_OWNED: Mapping[TurnTool, frozenset[str]] = {
    TurnTool.SEARCH: frozenset({"revision"}),
    TurnTool.READ: frozenset({"revision"}),
    TurnTool.BACKLINKS: frozenset(),
    TurnTool.SCRATCH_READ: frozenset(),
    TurnTool.PROPOSE: frozenset({"base_revision", "author"}),
    TurnTool.INSPECT: frozenset(),
}


@dataclass(frozen=True, slots=True)
class ToolRequest:
    call_id: str
    name: str
    arguments: str

    @classmethod
    def from_wire(cls, value: object) -> ToolRequest:
        if not isinstance(value, dict) or set(value) != {"call_id", "name", "arguments"}:
            raise _malformed_step("tool request fields")
        if not all(isinstance(item, str) for item in value.values()):
            raise _malformed_step("tool request values")
        return cls(**value)

    def item(self) -> dict[str, str]:
        return {
            "type": "function_call", "call_id": self.call_id, "name": self.name, "arguments": self.arguments,
        }


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int

    def plus(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)


@dataclass(frozen=True, slots=True)
class StepRequest:
    messages: tuple[Mapping[str, object], ...]
    tools: tuple[Mapping[str, object], ...]
    # Shared by the turn's steps, so the provider can reuse its cache.
    conversation: str
    index: int
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class StepResult:
    text: str
    requests: tuple[ToolRequest, ...]
    # None when the provider did not report usage. Never zero.
    usage: TokenUsage | None
    # Provider, model and destination fields for the turn's receipt.
    receipt: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ApprovedTurn:
    """The part of a reviewed plan that running it needs."""

    turn_id: str
    # The folder whose rule decides which models get the words.
    project: Path
    revision: str
    analyst: str
    provider: str
    model_id: str
    offline: bool
    limit: int
    messages: tuple[Mapping[str, object], ...]
    scope: ReadScope
    # None when the turn may only read.
    edit: ApprovedExcerpt | None
    # Files whose content the researcher approved by digest.
    pinned_files: Mapping[str, str]
    expected_codex_binding: str | None = None
    reasoning_effort: str | None = None

    @property
    def tools(self) -> tuple[TurnTool, ...]:
        return self.scope.tools(may_propose=self.edit is not None)


ModelStep: TypeAlias = Callable[[ApprovedTurn, StepRequest, Callable[[], None]], StepResult]


def _malformed_step(detail: str) -> providers.ModelProviderError:
    return providers.ModelProviderError(providers.ProviderErrorCode.MALFORMED_STEP, detail)


def provider_step(turn: ApprovedTurn, request: StepRequest, check: Callable[[], None]) -> StepResult:
    """Run one model step on the approved provider and decode its receipt."""
    receipt = providers.generate_with_provider(
        request.messages, project=turn.project, provider=turn.provider, model_id=turn.model_id, limit=turn.limit, check=check,
        timeout_seconds=request.timeout_seconds, offline=turn.offline, tools=request.tools,
        conversation=request.conversation, step_index=request.index, expected_codex_binding=turn.expected_codex_binding,
        reasoning_effort=turn.reasoning_effort,
    )
    # A step offered no tools has none to request.
    requested = receipt["function_calls"] if request.tools else []
    counts = receipt["input_tokens"], receipt["output_tokens"]
    return StepResult(
        text=receipt["answer"],
        requests=tuple(ToolRequest.from_wire(item) for item in requested),
        usage=None if None in counts else TokenUsage(*counts),
        receipt={key: receipt[key] for key in ("provider", "model", "destination", "identity", "network")},
    )


@contextmanager
def read_grant(project: Project, owner: Path, agent_id: str, turn: ApprovedTurn) -> Iterator[NotebookGrantBinding]:
    """Hold read access to the approved targets for exactly as long as the turn runs."""
    grant = access.handle(project, owner, "grant/create", {
        "agent_id": agent_id, "targets": list(turn.scope.targets), "permissions": ["read"],
        "duration_seconds": _READ_GRANT_SECONDS,
    })
    try:
        if grant["revision"] != turn.revision:
            raise TurnToolRefused(ToolRefusal.PROJECT_CHANGED, "project changed since approval")
        with threads._database(owner, project) as db:
            journal.hold_grant(db, turn.turn_id, grant["grant_id"])
        yield NotebookGrantBinding(project.root, owner, grant["grant_id"], agent_id)
    finally:
        access.handle(project, owner, "grant/revoke", {"grant_id": grant["grant_id"]})


def revoke_read_grant(project: Project, owner: Path, turn_id: str) -> None:
    """End a running turn's reads from another process. A turn without tools holds nothing."""
    with threads._database(owner, project) as db:
        grant_id = journal.held_grant(db, turn_id)
    if grant_id is not None:
        access.handle(project, owner, "grant/revoke", {"grant_id": grant_id})


class TurnTools:
    """Runs one turn. Holds the grants, so no message or argument can name one."""

    def __init__(
        self, project: Project, owner: Path, turn: ApprovedTurn, *, reads: NotebookGrantBinding,
        edits: NotebookGrantBinding | None, authorized: Callable[[], None],
    ) -> None:
        """``authorized`` raises once the turn is stopped or loses its own grant. That ends the turn."""
        if (edits is None) != (turn.edit is None):
            raise ValueError("an edit turn, and only that, has an edit grant")
        self._project, self._owner, self._turn = project, owner, turn
        self._authorized = authorized
        self._proposer = (
            EditProposer(project, edits, turn.edit, turn.revision, turn.analyst, turn.turn_id)
            if edits is not None and turn.edit is not None else None
        )
        self.call_count = 0
        self._result_bytes = 0
        bound = {tool.name: tool for tool in mcp.bound_notebook_tools(reads, project=project)}
        if self._proposer is not None:
            bound[TurnTool.PROPOSE] = self._proposer.tool()
        self._tools = {tool: bound[tool] for tool in turn.tools}
        self._shapes: dict[TurnTool, Shape] = {
            tool: arguments_shape(bound[tool].call, host_owned=_HOST_OWNED[tool]) for tool in turn.tools
        }

    @property
    def proposal_id(self) -> str | None:
        return self._proposer.proposal_id if self._proposer is not None else None

    def definitions(self) -> tuple[Mapping[str, object], ...]:
        return tuple(
            {
                "type": "function", "name": str(tool), "description": self._tools[tool].call.__doc__,
                "strict": True, "parameters": shape.wire(),
            }
            for tool, shape in self._shapes.items()
        )

    def run(self, step: ModelStep) -> dict[str, object]:
        """Alternate model steps and tool calls until the model answers or the turn deadline passes."""
        started = time.monotonic()
        messages: list[Mapping[str, object]] = list(self._turn.messages)
        request = StepRequest((), (), uuid4().hex, 0, providers.TURN_TIMEOUT_SECONDS)
        usage: TokenUsage | None = TokenUsage(0, 0)
        while True:
            remaining = started + providers.TURN_TIMEOUT_SECONDS - time.monotonic()
            if remaining <= 0:
                raise providers.ModelProviderError(providers.ProviderErrorCode.TIMEOUT, "turn deadline passed")
            # At the call limit a step has no tools, so the model answers from what it has read.
            offered = self.definitions() if self.call_count < CALLS_MAX else ()
            request = replace(request, messages=tuple(messages), tools=offered, timeout_seconds=remaining)
            result = step(self._turn, request, self._authorized)
            usage = usage.plus(result.usage) if usage and result.usage else None
            if not result.requests:
                return {
                    **result.receipt, "answer": result.text, "steps": request.index + 1,
                    "input_tokens": usage.input_tokens if usage else None,
                    "output_tokens": usage.output_tokens if usage else None,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                }
            if result.text.strip():
                messages.append({"role": "assistant", "content": result.text})
            for call in result.requests:
                output = self.call(call)
                messages.append(call.item())
                messages.append({"type": "function_call_output", "call_id": call.call_id, "output": output})
            request = replace(request, index=request.index + 1)

    def call(self, request: ToolRequest) -> str:
        """Run one requested call and journal it. A refusal is an answer to the model, not a failure."""
        self._authorized()
        self.call_count += 1
        query, targets, proposal_id = None, (), None
        refusal: NotebookMCPError | TurnToolRefused | None = None
        try:
            tool, arguments = self._decode(request)
            query, targets = _asked_about(arguments)
            if tool is TurnTool.PROPOSE and self._proposer is not None:
                data = self._proposer.propose(arguments)
                targets, proposal_id = (self._proposer.excerpt.target,), self._proposer.proposal_id
            else:
                data = self._read(tool, arguments)
                targets = _returned(tool, data, targets)
            output = _json({"status": "ok", "data": {k: v for k, v in data.items() if k != "grant_id"}})
            if proposal_id is None and self._result_bytes + len(output.encode()) > RESULT_BYTES_MAX:
                raise TurnToolRefused(ToolRefusal.READ_LIMIT, "this turn has read as much as it can")
        except (NotebookMCPError, TurnToolRefused) as exc:
            refusal = exc
            output = _json({"status": "refused", "code": str(exc.code), "detail": exc.detail})
        encoded = output.encode()
        self._result_bytes += len(encoded)
        record = ToolCallRecord(
            tool=cut_text(request.name, LIMITS.notebook_label_chars),
            outcome=ToolOutcome.REFUSED if refusal else ToolOutcome.PROPOSED if proposal_id else ToolOutcome.READ,
            revision=self._turn.revision, result_bytes=len(encoded),
            result_sha256=hashlib.sha256(encoded).hexdigest(), query=query, targets=targets,
            code=str(refusal.code) if refusal else None, detail=cut_text(refusal.detail, LIMITS.notebook_agent_refusal_chars) if refusal else None,
            proposal_id=proposal_id,
        )
        # Journal first. A turn stopped after this point still shows what it read.
        with threads._database(self._owner, self._project) as db:
            journal.record(db, self._turn.turn_id, record)
        self._authorized()
        return output

    def _decode(self, request: ToolRequest) -> tuple[TurnTool, dict[str, JsonValue]]:
        tool = next((tool for tool in self._tools if tool == request.name), None)
        if tool is None:
            raise TurnToolRefused(ToolRefusal.NOT_OFFERED, "tool is not offered in this turn")
        try:
            arguments = self._shapes[tool].decode_object(json.loads(request.arguments))
        except json.JSONDecodeError as exc:
            raise TurnToolRefused(ToolRefusal.ARGUMENTS_INVALID, "arguments are not JSON") from exc
        except ArgumentsInvalid as exc:
            raise TurnToolRefused(ToolRefusal.ARGUMENTS_INVALID, str(exc)) from exc
        return tool, arguments

    def _read(self, tool: TurnTool, arguments: Mapping[str, JsonValue]) -> dict[str, object]:
        """Return only material from the approved revision, even while the researcher keeps editing."""
        target = arguments.get("target")
        if tool is TurnTool.SEARCH or (tool is TurnTool.READ and target in self._turn.scope.blocks):
            return self._tools[tool].call(**arguments, revision=self._turn.revision)
        data = self._tools[tool].call(**arguments)
        if self._project.read().revision != self._turn.revision:
            raise TurnToolRefused(ToolRefusal.PROJECT_CHANGED, "project changed since approval")
        if tool is TurnTool.READ and self._turn.pinned_files.get(str(target), data["digest"]) != data["digest"]:
            raise TurnToolRefused(ToolRefusal.FILE_CHANGED, "file changed since approval")
        return data


def _json(value: Mapping[str, object]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _asked_about(arguments: Mapping[str, JsonValue]) -> tuple[str | None, tuple[str, ...]]:
    query = arguments.get("query")
    names = ("target", "scratch_id", "evidence_revision", "receipt_id", "action_id")
    return (
        cut_text(query, _REQUEST_TEXT_MAX) if isinstance(query, str) else None,
        tuple(cut_text(value, _REQUEST_TEXT_MAX) for name in names if isinstance(value := arguments.get(name), str)),
    )


def _returned(tool: TurnTool, data: Mapping[str, object], asked: tuple[str, ...]) -> tuple[str, ...]:
    """A search or backlink call discloses its hits, so those are what the turn read."""
    if tool not in (TurnTool.SEARCH, TurnTool.BACKLINKS):
        return asked
    return tuple(hit["target"] for hit in data["hits"])
