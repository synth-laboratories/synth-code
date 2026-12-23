"""The one live recorder: add each model call to the trace as it ends.

``record`` is durable when it returns, so a run that is killed keeps every call that ended before.
Until ``finish`` the manifest says that the run is open. A call is recorded once: the same call
again changes nothing, and different bytes under the same id are refused.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

from .synth_econ_trace import (
    CallStatus,
    Coverage,
    EconTraceStore,
    GapKind,
    GapRecord,
    PartOrigin,
    PartRole,
    TraceCall,
    TraceParent,
    TracePart,
    TraceRun,
    Visibility,
    event_gap_object,
)
from .synth_econ_trace_codex import (
    CodexRequest,
    PassEnding,
    read_pass_end,
    stream_usage,
    tool_facts,
)
from .synth_econ_trace_events import TokenUsage, read_event_stream
from .synth_econ_trace_lineage import Lineage, Root, lineage_receipt

__all__ = [
    "EndedCall",
    "RecordOutcome",
    "RecordRefusal",
    "RecordRefusedError",
    "RunIdentity",
    "RunRecorder",
    "ended_pass",
]

MAX_PASS_FILE_BYTES = 256 * 1024 * 1024


class RecordOutcome(StrEnum):
    RECORDED = "recorded"
    ALREADY_RECORDED = "already_recorded"


class RecordRefusal(StrEnum):
    CALL_CHANGED = "recorded_call_changed"
    CALL_NOT_ENDED = "call_not_ended"
    CALL_HAS_NO_OUTCOME = "call_has_no_outcome"
    RUN_CHANGED = "recorded_run_changed"
    RUN_FINISHED = "run_already_finished"
    RUN_NOT_STARTED = "run_not_started"
    PASS_UNREADABLE = "pass_unreadable"


class RecordRefusedError(ValueError):
    def __init__(self, code: RecordRefusal, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class RunIdentity:
    problem: str
    question: bytes
    run_id: str
    stage: str
    runner: str
    lineage: Lineage = field(default_factory=Root)
    directions: bytes | None = None


@dataclass(frozen=True, slots=True)
class EndedCall:
    """One call that has ended. ``None`` means the runner did not keep that part."""

    id: str
    model: str
    status: CallStatus
    request: bytes | None
    config: bytes | None
    events: bytes | None
    answer: bytes | None
    failure: bytes | None
    usage: TokenUsage | None
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: float | None = None
    tool_calls: tuple[Mapping[str, object], ...] = ()
    tool_outputs: tuple[Mapping[str, object], ...] = ()
    missing: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.answer is None and self.failure is None:
            raise RecordRefusedError(
                RecordRefusal.CALL_HAS_NO_OUTCOME, f"call {self.id!r} has no answer and no failure"
            )


def _open_gap(run_id: str, stage: str) -> GapRecord:
    return GapRecord(
        kind=GapKind.MISSING.value,
        description=f"Run {run_id} is not finished. The trace holds the calls that ended.",
        affected_stage=stage,
        run_id=run_id,
    )


class RunRecorder:
    """Records the calls of one run into one bundle. Several processes may share the bundle."""

    def __init__(self, bundle: Path, identity: RunIdentity) -> None:
        self.bundle = bundle
        self.identity = identity

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.bundle.parent.mkdir(parents=True, exist_ok=True)
        lock = self.bundle.parent / f".{self.bundle.name}.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _store(self) -> EconTraceStore:
        if (self.bundle / "manifest.json").exists():
            store = EconTraceStore.open(self.bundle)
            question = store.objects.get_bytes(store.question)
            if store.problem != self.identity.problem or question != self.identity.question:
                raise RecordRefusedError(
                    RecordRefusal.RUN_CHANGED, "the bundle holds another problem or question"
                )
            return store
        return EconTraceStore.create(
            self.bundle,
            problem=self.identity.problem,
            question=self.identity.question,
            coverage=Coverage.PARTIAL.value,
            visibility=Visibility.PRIVATE.value,
        )

    def _shell(self, store: EconTraceStore) -> TraceRun:
        """The run without its calls, as this identity describes it."""
        lineage = self.identity.lineage
        evidence: list[str] = []
        if not isinstance(lineage, Root):
            evidence.append(store.put_json(lineage_receipt(lineage, question=store.question)))
        if lineage.directions is not None:
            if self.identity.directions is not None:
                store.put_bytes(self.identity.directions)
            store.objects.verify(lineage.directions)
            evidence.append(lineage.directions)
        return TraceRun(
            id=self.identity.run_id,
            runner=self.identity.runner,
            stage=self.identity.stage,
            kind=lineage.kind.value,
            parents=tuple(TraceParent(**parent.to_dict()) for parent in lineage.parents),
            evidence=tuple(evidence),
        )

    def _position(self, store: EconTraceStore, shell: TraceRun) -> int | None:
        for index, run in enumerate(store.runs):
            if run.id != shell.id:
                continue
            same = (run.runner, run.stage, run.kind, run.parents) == (
                shell.runner,
                shell.stage,
                shell.kind,
                shell.parents,
            )
            if not same or run.evidence[: len(shell.evidence)] != shell.evidence:
                raise RecordRefusedError(
                    RecordRefusal.RUN_CHANGED, f"run {run.id!r} was started with other lineage"
                )
            return index
        return None

    def record(self, call: EndedCall) -> RecordOutcome:
        """Add ``call`` and write the manifest before returning."""
        with self._locked():
            store = self._store()
            shell = self._shell(store)
            traced, evidence, gaps = self._traced(store, call)
            position = self._position(store, shell)
            open_gap = _open_gap(shell.id, shell.stage)
            if position is None:
                store.record_gap(open_gap, persist=False)
                for gap in gaps:
                    store.record_gap(gap, persist=False)
                outputs = _outputs((), traced)
                store.append_run(
                    replace(shell, calls=(traced,), evidence=(*shell.evidence, *evidence), outputs=outputs),
                    select_artifact=outputs[-1],
                )
                return RecordOutcome.RECORDED
            run = store.runs[position]
            for earlier in run.calls:
                if earlier.id == traced.id:
                    if earlier.to_manifest_dict() != traced.to_manifest_dict():
                        raise RecordRefusedError(
                            RecordRefusal.CALL_CHANGED, f"call {call.id!r} was recorded differently"
                        )
                    return RecordOutcome.ALREADY_RECORDED
            if open_gap.to_manifest_gap() not in store.gaps:
                raise RecordRefusedError(RecordRefusal.RUN_FINISHED, f"run {run.id!r} is finished")
            if any(earlier.id == traced.id for other in store.runs for earlier in other.calls):
                raise RecordRefusedError(
                    RecordRefusal.CALL_CHANGED, f"call {call.id!r} belongs to another run"
                )
            for gap in gaps:
                store.record_gap(gap, persist=False)
            store.runs[position] = replace(
                run,
                calls=(*run.calls, replace(traced, dispatch_seq=len(run.calls) + 1)),
                evidence=_union(run.evidence, evidence),
                outputs=_outputs(run.outputs, traced),
            )
            self._select(store, position)
            store.persist()
            return RecordOutcome.RECORDED

    def finish(self, *, outputs: Sequence[bytes] = (), evidence: Sequence[bytes] = ()) -> str:
        """Close the run and return the manifest digest. Coverage is complete only without gaps."""
        with self._locked():
            if not (self.bundle / "manifest.json").exists():
                raise RecordRefusedError(RecordRefusal.RUN_NOT_STARTED, "no call was recorded")
            store = self._store()
            shell = self._shell(store)
            position = self._position(store, shell)
            if position is None:
                raise RecordRefusedError(RecordRefusal.RUN_NOT_STARTED, "no call was recorded")
            open_gap = _open_gap(shell.id, shell.stage)
            if open_gap.to_manifest_gap() not in store.gaps:
                raise RecordRefusedError(RecordRefusal.RUN_FINISHED, f"run {shell.id!r} is finished")
            run = store.runs[position]
            store.runs[position] = replace(
                run,
                outputs=_union(run.outputs, [store.put_bytes(item) for item in outputs]),
                evidence=_union(run.evidence, [store.put_bytes(item) for item in evidence]),
            )
            store.gaps.remove(open_gap.to_manifest_gap())
            store.gap_records.remove(open_gap)
            if not store.gaps and all(item.evidence for item in store.runs):
                store.coverage = Coverage.COMPLETE.value
            elif not store.gaps:
                store.record_gap(f"Run {run.id} kept no evidence besides its calls", persist=False)
            self._select(store, position)
            return store.persist()

    @staticmethod
    def _select(store: EconTraceStore, position: int) -> None:
        run = store.runs[position]
        store.selected = {"run": run.id, "artifact": run.outputs[-1]}

    def _traced(
        self, store: EconTraceStore, call: EndedCall
    ) -> tuple[TraceCall, list[str], list[GapRecord]]:
        def put(value: bytes | None) -> str | None:
            return store.put_bytes(value) if value is not None else None

        request, events = put(call.request), put(call.events)
        evidence: list[str] = []
        missing = list(call.missing)
        parts = {"prompt": request, "configuration": put(call.config), "event log": events}
        missing += [f"The {name} of call {call.id}" for name, sha in parts.items() if sha is None]
        if call.usage is None:
            missing.append(f"Token usage is unknown for call {call.id}")
        if call.events is not None and events is not None:
            stream = read_event_stream(call.events)
            if not stream.complete:
                gap = event_gap_object(stream, call_id=call.id, digest=events)
                evidence.append(store.put_bytes(gap))
                missing.append(stream.describe_gaps(call.id))
        gaps = [
            GapRecord(
                kind=GapKind.MISSING.value,
                description=text,
                affected_stage=self.identity.stage,
                run_id=self.identity.run_id,
            )
            for text in missing
        ]
        prompt = TracePart(PartRole.USER.value, PartOrigin.RUNNER.value, request)
        traced = TraceCall(
            id=call.id,
            model=call.model,
            parts=(prompt,) if request is not None else (),
            request=request,
            config=parts["configuration"],
            events=events,
            answer=put(call.answer),
            failure=put(call.failure),
            status=call.status.value,
            usage=call.usage.known() if call.usage is not None else None,
            dispatch_seq=1,
            started_at=call.started_at,
            ended_at=call.ended_at,
            duration_ms=call.duration_ms,
            tool_calls=tuple(dict(item) for item in call.tool_calls),
            tool_outputs=tuple(dict(item) for item in call.tool_outputs),
        )
        return traced, evidence, gaps


def _union(first: Sequence[str], second: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys([*first, *second]))


def _outputs(earlier: Sequence[str], call: TraceCall) -> tuple[str, ...]:
    """A completed answer is an output. Before the first one, a failure stands as the result."""
    outcome = call.answer if call.status == CallStatus.COMPLETED.value else None
    if outcome is not None:
        return _union([item for item in earlier if item != outcome], [outcome])
    if earlier:
        return tuple(earlier)
    return (call.failure or call.answer,)


def _pass_file(folder: Path, name: str) -> bytes | None:
    """Read one file of the pass, without following a link."""
    try:
        fd = os.open(folder / name, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecordRefusedError(RecordRefusal.PASS_UNREADABLE, f"{name}: {type(exc).__name__}") from exc
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_PASS_FILE_BYTES + 1)
    if len(raw) > MAX_PASS_FILE_BYTES:
        raise RecordRefusedError(RecordRefusal.PASS_UNREADABLE, f"{name} is too large")
    return raw


_STATUS = {
    PassEnding.COMPLETED: CallStatus.COMPLETED,
    PassEnding.FAILED: CallStatus.FAILED,
    PassEnding.INTERRUPTED: CallStatus.INTERRUPTED,
}


def ended_pass(folder: Path) -> EndedCall:
    """Read one finished ``agent/codex-pass-*`` folder. A pass with no recorded end is refused."""
    config = _pass_file(folder, "request.json")
    if config is None:
        raise RecordRefusedError(RecordRefusal.PASS_UNREADABLE, "request.json is missing")
    request = CodexRequest.from_bytes(config)
    completed, failure = _pass_file(folder, "completed.json"), _pass_file(folder, "failure.json")
    end = read_pass_end(completed, failure)
    if end.ending is PassEnding.NOT_RECORDED:
        raise RecordRefusedError(RecordRefusal.CALL_NOT_ENDED, f"{folder.name} has no recorded end")
    events = _pass_file(folder, "events.jsonl.gz")
    events = events if events is not None else _pass_file(folder, "events.jsonl")
    stream = read_event_stream(events) if events is not None else None
    facts = tool_facts(stream) if stream is not None else ()
    results = [fact.result() for fact in facts]
    return EndedCall(
        id=folder.name,
        model=request.model,
        status=_STATUS[end.ending],
        request=_pass_file(folder, "prompt.md"),
        config=config,
        events=events,
        answer=_pass_file(folder, "answer.json") or None,
        failure=failure,
        usage=stream_usage(stream) if stream is not None else None,
        started_at=request.started_at,
        ended_at=end.ended_at,
        duration_ms=end.duration_ms(request.started_at),
        tool_calls=tuple(fact.call() for fact in facts),
        tool_outputs=tuple(result for result in results if result is not None),
        missing=tuple(
            f"No result for tool call {fact.id} of call {folder.name}" for fact in facts if not fact.settled
        ),
    )
