"""Containerized proof workflows: typed runs, stage pipeline, atomic ledger, and Desktop projections."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from . import owner_file
from .approval_marks import visible
from .plain_file import canonical, decode, read

__all__ = (
    "DEFAULT_SECURITY", "DIFF_CHARS_MAX", "LEDGER_FILENAME", "LEDGER_SCHEMA", "MAX_CHANGED_PATHS",
    "MAX_LEDGER_RUNS", "SAID_CHARS_MAX", "BoxWorkflowAgent", "BoxWorkflowError", "BoxWorkflowFile",
    "BoxWorkflowLedger", "BoxWorkflowRun", "BoxWorkflowStage", "BoxWorkflowState", "StageState",
    "build_stages", "from_runtime_state", "short_image_digest", "to_desktop_detail", "to_desktop_row",
    "workflow_id_for",
)

LEDGER_SCHEMA: Final = "synth.box-workflows.v1"
LEDGER_DIRNAME: Final = "agent-box"
LEDGER_FILENAME: Final = "workflows.json"
MAX_LEDGER_RUNS: Final = 64
MAX_CHANGED_PATHS: Final = 64
SAID_CHARS_MAX: Final = 1500
DIFF_CHARS_MAX: Final = 32768
_LEDGER_BYTES_BUDGET: Final = 240_000
_IMAGE_SHORT_HEX: Final = 8
_FAULT_CHARS_MAX: Final = 512

DEFAULT_SECURITY: Final[Mapping[str, str]] = MappingProxyType(
    {"network": "none", "rootfs": "read-only", "key_mode": "stand-in", "vendor_search": "refused"}
)


class BoxWorkflowError(ValueError):
    """Typed boundary refusal for invalid workflow contracts or unreadable ledger state."""


class BoxWorkflowAgent(StrEnum):
    """Closed set of boxed workflow executors."""

    MIRROR = "mirror"
    CODEX = "codex"
    GROK_BUILD = "grok-build"
    SHELL = "shell"

    @property
    def display_name(self) -> str:
        return _AGENT_DISPLAY[self]


_AGENT_DISPLAY: Final[Mapping[BoxWorkflowAgent, str]] = MappingProxyType({
    BoxWorkflowAgent.MIRROR: "Mirror", BoxWorkflowAgent.CODEX: "Codex",
    BoxWorkflowAgent.GROK_BUILD: "Grok Build", BoxWorkflowAgent.SHELL: "Box Shell",
})


class BoxWorkflowState(StrEnum):
    """Lifecycle states of a containerized proof workflow run."""

    PLANNED = "planned"
    WORKING = "working"
    FINISHED = "finished"
    FAILED = "failed"
    STOPPED = "stopped"
    COPIED = "copied"

    @property
    def status_word(self) -> str:
        return _STATE_WORDS[self]


_STATE_WORDS: Final[Mapping[BoxWorkflowState, str]] = MappingProxyType({
    BoxWorkflowState.PLANNED: "Planned", BoxWorkflowState.WORKING: "Running",
    BoxWorkflowState.FINISHED: "Done", BoxWorkflowState.FAILED: "Failed",
    BoxWorkflowState.STOPPED: "Stopped", BoxWorkflowState.COPIED: "Copied",
})


class StageState(StrEnum):
    """Visual state of a single stage in the 5-step workflow pipeline."""

    DONE = "done"
    ACTIVE = "active"
    PENDING = "pending"
    FAILED = "failed"
    STOPPED = "stopped"


_STAGE_SPEC: Final[tuple[tuple[str, str], ...]] = (
    ("planned", "Planned"),
    ("boxed", "Boxed"),
    ("running", "Running"),
    ("changes", "Changes"),
    ("copied", "Copied"),
)
_VALID_FILE_KINDS: Final = frozenset({"added", "changed", "deleted"})
_VALID_FILE_FITS: Final = frozenset({"ready", "blocked", "exists", "copied"})


def short_image_digest(image: str) -> str:
    """Format a pinned digest as `sha256:05d29dad…` while preserving short or empty values."""
    cleaned = image.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("sha256:"):
        digest = cleaned.removeprefix("sha256:")
        return f"sha256:{digest[:_IMAGE_SHORT_HEX]}…" if len(digest) > _IMAGE_SHORT_HEX else cleaned
    return f"{cleaned[:15]}…" if len(cleaned) > 16 else cleaned


def _parse_agent(raw: str) -> BoxWorkflowAgent:
    try:
        return BoxWorkflowAgent(raw)
    except ValueError as err:
        raise BoxWorkflowError(f"unknown_box_workflow_agent: {raw!r}") from err


def _parse_state(raw: str) -> BoxWorkflowState:
    try:
        return BoxWorkflowState(raw)
    except ValueError as err:
        raise BoxWorkflowError(f"unknown_box_workflow_state: {raw!r}") from err


def _parse_stage_state(raw: str) -> StageState:
    try:
        return StageState(raw)
    except ValueError as err:
        raise BoxWorkflowError(f"unknown_stage_state: {raw!r}") from err


def _bound_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _sanitize_multiline(text: str, limit: int) -> str:
    bounded = _bound_text(text, limit)
    return "\n".join(visible(line) for line in bounded.splitlines())


def _parse_timestamp(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _compute_elapsed(
    started_at: str | None,
    updated_at: str | None,
    state: BoxWorkflowState,
    now: datetime | None,
) -> float | None:
    """Measure elapsed seconds only from real timestamps; never coerce unknown duration to 0."""
    start = _parse_timestamp(started_at)
    if start is None:
        return None
    end = _parse_timestamp(updated_at)
    if state is BoxWorkflowState.WORKING and now is not None:
        current = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
        if end is None or current >= end:
            end = current
    if end is None:
        return None
    return max(0.0, round((end - start).total_seconds(), 2))


def build_stages(state: str | BoxWorkflowState, files_changed: int = 0) -> tuple[BoxWorkflowStage, ...]:
    """Derive the ordered 5-stage pipeline (`Planned` → `Boxed` → `Running` → `Changes` → `Copied`)."""
    parsed = state if isinstance(state, BoxWorkflowState) else _parse_state(state)
    has_changes = files_changed > 0
    if parsed is BoxWorkflowState.PLANNED:
        states = (StageState.ACTIVE, StageState.PENDING, StageState.PENDING, StageState.PENDING, StageState.PENDING)
    elif parsed is BoxWorkflowState.WORKING:
        states = (StageState.DONE, StageState.DONE, StageState.ACTIVE, StageState.PENDING, StageState.PENDING)
    elif parsed is BoxWorkflowState.FINISHED:
        changes_state = StageState.DONE if has_changes else StageState.PENDING
        states = (StageState.DONE, StageState.DONE, StageState.DONE, changes_state, StageState.PENDING)
    elif parsed is BoxWorkflowState.COPIED:
        states = (StageState.DONE, StageState.DONE, StageState.DONE, StageState.DONE, StageState.DONE)
    elif parsed is BoxWorkflowState.FAILED:
        changes_state = StageState.DONE if has_changes else StageState.PENDING
        states = (StageState.DONE, StageState.DONE, StageState.FAILED, changes_state, StageState.PENDING)
    else:  # BoxWorkflowState.STOPPED
        changes_state = StageState.DONE if has_changes else StageState.PENDING
        states = (StageState.DONE, StageState.DONE, StageState.STOPPED, changes_state, StageState.PENDING)
    return tuple(
        BoxWorkflowStage(id=stage_id, label=label, state=stage_state.value)
        for (stage_id, label), stage_state in zip(_STAGE_SPEC, states, strict=True)
    )


def workflow_id_for(
    *, run_id: str, kind: str, agent: str, model: str, workspace: str, seq: int | None = None, started_at: str | None = None
) -> str:
    """Deterministic unique workflow ID (`wf_box_<8hex>`)."""
    seed = {"run_id": run_id, "kind": kind, "agent": agent, "model": model, "workspace": workspace, "seq": seq, "started_at": started_at}
    return f"wf_box_{hashlib.sha256(canonical(seed)).hexdigest()[:8]}"


@dataclass(frozen=True, slots=True)
class BoxWorkflowStage:
    """One step in the containerized proof workflow stage pipeline."""

    id: str
    label: str
    state: str

    def __post_init__(self) -> None:
        if not self.id or not self.label:
            raise BoxWorkflowError("invalid_stage: id and label are required")
        _parse_stage_state(self.state)

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label, "state": self.state}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BoxWorkflowStage:
        if not isinstance(raw, Mapping):
            raise BoxWorkflowError("invalid_stage: mapping required")
        stage_id = raw.get("id")
        label = raw.get("label")
        state = raw.get("state")
        if not all(isinstance(v, str) and v for v in (stage_id, label, state)):
            raise BoxWorkflowError("invalid_stage: string id, label, and state required")
        return cls(id=str(stage_id), label=str(label), state=str(state))


@dataclass(frozen=True, slots=True)
class BoxWorkflowFile:
    """One file modified inside a containerized proof workflow."""

    path: str
    kind: str = "changed"
    bytes: int | None = None
    executable: bool = False
    fit: str = "ready"
    why: str | None = None

    def __post_init__(self) -> None:
        if not self.path or "\0" in self.path:
            raise BoxWorkflowError("invalid_workflow_file: path required")
        if self.kind not in _VALID_FILE_KINDS:
            raise BoxWorkflowError(f"invalid_workflow_file_kind: {self.kind!r}")
        if self.fit not in _VALID_FILE_FITS:
            raise BoxWorkflowError(f"invalid_workflow_file_fit: {self.fit!r}")
        if self.bytes is not None and (type(self.bytes) is not int or self.bytes < 0):
            raise BoxWorkflowError("invalid_workflow_file: bytes must be non-negative int or None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "bytes": self.bytes,
            "executable": self.executable,
            "fit": self.fit,
            "why": self.why,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BoxWorkflowFile:
        if not isinstance(raw, Mapping):
            raise BoxWorkflowError("invalid_workflow_file: mapping required")
        path = raw.get("path")
        if not isinstance(path, str) or not path:
            raise BoxWorkflowError("invalid_workflow_file: path required")
        kind = str(raw.get("kind") or "changed")
        raw_bytes = raw.get("bytes")
        size_val = raw_bytes if type(raw_bytes) is int else None
        executable = bool(raw.get("executable", False))
        fit = str(raw.get("fit") or "ready")
        why_raw = raw.get("why")
        why = str(why_raw) if isinstance(why_raw, str) and why_raw else None
        return cls(path=path, kind=kind, bytes=size_val, executable=executable, fit=fit, why=why)


@dataclass(frozen=True, slots=True)
class BoxWorkflowRun:
    """One unique containerized proof workflow run (`wf_box_<shortid>`)."""

    id: str
    kind: str = "proof_sandbox"
    agent: str = BoxWorkflowAgent.MIRROR.value
    model: str = ""
    image: str = ""
    image_short: str = ""
    state: str = BoxWorkflowState.PLANNED.value
    stages: tuple[BoxWorkflowStage, ...] = ()
    files_changed: int = 0
    changed_paths: tuple[str, ...] = ()
    said: str = ""
    fault: str | None = None
    security: Mapping[str, str] = field(default_factory=lambda: DEFAULT_SECURITY)
    workspace: str = ""
    started_at: str | None = None
    updated_at: str | None = None
    elapsed_s: float | None = None
    files: tuple[BoxWorkflowFile, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.startswith("wf_box_") or len(self.id) > 64:
            raise BoxWorkflowError(f"invalid_workflow_id: {self.id!r}")
        if not isinstance(self.kind, str) or not self.kind:
            raise BoxWorkflowError("invalid_workflow_kind")
        _parse_agent(self.agent)
        parsed_state = _parse_state(self.state)
        if type(self.files_changed) is not int or self.files_changed < 0:
            raise BoxWorkflowError("invalid_files_changed")
        if self.elapsed_s is not None and (isinstance(self.elapsed_s, bool) or self.elapsed_s < 0):
            raise BoxWorkflowError("invalid_elapsed_s")

        derived_short = self.image_short or short_image_digest(self.image)
        object.__setattr__(self, "image_short", derived_short)

        normalized_stages = tuple(self.stages) if self.stages else build_stages(parsed_state, self.files_changed)
        object.__setattr__(self, "stages", normalized_stages)

        bounded_files = tuple(self.files[:MAX_CHANGED_PATHS])
        object.__setattr__(self, "files", bounded_files)

        raw_paths = tuple(self.changed_paths) if self.changed_paths else tuple(f.path for f in bounded_files)
        object.__setattr__(self, "changed_paths", raw_paths[:MAX_CHANGED_PATHS])

        object.__setattr__(self, "said", _bound_text(self.said, SAID_CHARS_MAX))
        if self.fault is not None:
            cleaned_fault = _bound_text(self.fault, _FAULT_CHARS_MAX)
            object.__setattr__(self, "fault", cleaned_fault or None)

        merged_sec = {**DEFAULT_SECURITY, **{str(k): str(v) for k, v in self.security.items()}}
        object.__setattr__(self, "security", MappingProxyType(merged_sec))

    @property
    def running(self) -> bool:
        return self.state == BoxWorkflowState.WORKING.value

    @property
    def status_word(self) -> str:
        return _parse_state(self.state).status_word

    @property
    def display_name(self) -> str:
        agent_label = _parse_agent(self.agent).display_name
        model_label = visible(self.model).strip()
        return f"{agent_label} · {model_label}" if model_label else agent_label

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "agent": self.agent, "model": self.model,
            "image": self.image, "image_short": self.image_short, "state": self.state,
            "stages": [stage.to_dict() for stage in self.stages],
            "files_changed": self.files_changed, "changed_paths": list(self.changed_paths),
            "files": [entry.to_dict() for entry in self.files], "said": self.said, "fault": self.fault,
            "security": dict(self.security), "workspace": self.workspace,
            "started_at": self.started_at, "updated_at": self.updated_at, "elapsed_s": self.elapsed_s,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BoxWorkflowRun:
        if not isinstance(raw, Mapping):
            raise BoxWorkflowError("invalid_workflow_run: mapping required")
        raw_stages, raw_files, raw_paths, raw_sec = raw.get("stages"), raw.get("files"), raw.get("changed_paths"), raw.get("security")
        stages = tuple(BoxWorkflowStage.from_dict(item) for item in raw_stages) if isinstance(raw_stages, list) and raw_stages else ()
        files = tuple(BoxWorkflowFile.from_dict(item) for item in raw_files) if isinstance(raw_files, list) else ()
        changed_paths = tuple(str(p) for p in raw_paths if isinstance(p, str)) if isinstance(raw_paths, list) else ()
        security = {str(k): str(v) for k, v in raw_sec.items()} if isinstance(raw_sec, Mapping) else dict(DEFAULT_SECURITY)
        raw_elapsed, raw_fault = raw.get("elapsed_s"), raw.get("fault")
        elapsed_s = float(raw_elapsed) if isinstance(raw_elapsed, (int, float)) and not isinstance(raw_elapsed, bool) else None
        fault = str(raw_fault) if isinstance(raw_fault, str) and raw_fault else None
        return cls(
            id=str(raw.get("id") or ""), kind=str(raw.get("kind") or "proof_sandbox"),
            agent=str(raw.get("agent") or ""), model=str(raw.get("model") or ""),
            image=str(raw.get("image") or ""), image_short=str(raw.get("image_short") or ""),
            state=str(raw.get("state") or ""), stages=stages, files_changed=int(raw.get("files_changed", 0)),
            changed_paths=changed_paths, said=str(raw.get("said") or ""), fault=fault, security=security,
            workspace=str(raw.get("workspace") or ""),
            started_at=str(raw["started_at"]) if isinstance(raw.get("started_at"), str) else None,
            updated_at=str(raw["updated_at"]) if isinstance(raw.get("updated_at"), str) else None,
            elapsed_s=elapsed_s, files=files,
        )


def _normalize_agent_state(raw_state: str, fault: str | None) -> BoxWorkflowState:
    cleaned = raw_state.strip().lower()
    if cleaned == "failed" and (fault or "").strip().lower() == "stopped":
        return BoxWorkflowState.STOPPED
    return _parse_state(cleaned)


def _extract_files_from_changes(box_changes: Mapping[str, Any] | None) -> tuple[BoxWorkflowFile, ...]:
    if not isinstance(box_changes, Mapping):
        return ()
    raw_items = box_changes.get("changes")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return ()
    parsed: list[BoxWorkflowFile] = []
    for item in raw_items[:MAX_CHANGED_PATHS]:
        if isinstance(item, Mapping) and isinstance(item.get("path"), str) and item["path"]:
            parsed.append(BoxWorkflowFile.from_dict(item))
    return tuple(parsed)


def _unwrap_agent_state(agent_state: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not isinstance(agent_state, Mapping):
        return None
    if "result" in agent_state:
        if agent_state.get("result") != "done":
            return None
        inner = agent_state.get("agent")
        return inner if isinstance(inner, Mapping) else None
    if "agent" in agent_state and isinstance(agent_state["agent"], Mapping):
        return agent_state["agent"]
    if "agent" in agent_state and isinstance(agent_state["agent"], str):
        return agent_state
    return None


@dataclass
class _DraftRun:
    id: str
    kind: str
    agent: BoxWorkflowAgent
    model: str
    image: str
    state: BoxWorkflowState
    files_changed: int
    changed_paths: list[str]
    files: list[BoxWorkflowFile]
    said: str
    fault: str | None
    workspace: str
    started_at: str | None
    updated_at: str | None
    order: int


def _resolve_wf_id(
    payload: Mapping[str, Any], *, run_id: str, kind: str, agent: str, model: str, workspace: str, seq: int, at: str | None
) -> str:
    explicit = payload.get("workflow_id")
    if isinstance(explicit, str) and explicit.startswith("wf_box_"):
        return explicit
    return workflow_id_for(run_id=run_id, kind=kind, agent=agent, model=model, workspace=workspace, seq=seq, started_at=at)


def _new_draft(
    wf_id: str,
    *,
    kind: str,
    agent: BoxWorkflowAgent,
    model: str = "",
    image: str = "",
    state: BoxWorkflowState = BoxWorkflowState.WORKING,
    files_changed: int = 0,
    said: str = "",
    fault: str | None = None,
    workspace: str = "",
    started_at: str | None = None,
    updated_at: str | None = None,
    order: int = 0,
) -> _DraftRun:
    return _DraftRun(
        id=wf_id, kind=kind, agent=agent, model=model, image=image, state=state, files_changed=files_changed,
        changed_paths=[], files=[], said=said, fault=fault, workspace=workspace,
        started_at=started_at, updated_at=updated_at, order=order,
    )


def _apply_event(
    drafts: list[_DraftRun],
    event: Mapping[str, Any],
    *,
    index: int,
    run_id: str,
    workspace: str,
    image: str,
) -> None:
    kind, payload = event.get("kind"), event.get("payload")
    if not isinstance(kind, str) or not isinstance(payload, Mapping):
        return
    seq = event["seq"] if type(event.get("seq")) is int else index + 1
    at = event["at"] if isinstance(event.get("at"), str) else None

    def _find(*, agent: BoxWorkflowAgent | None = None, only_open: bool = False, exclude_shell: bool = False) -> _DraftRun | None:
        for draft in reversed(drafts):
            if exclude_shell and draft.agent is BoxWorkflowAgent.SHELL:
                continue
            if agent is not None and draft.agent is not agent:
                continue
            if only_open and draft.state is not BoxWorkflowState.WORKING:
                continue
            return draft
        return None

    if kind in {"box.started", "box.agent_started"}:
        agent = BoxWorkflowAgent.SHELL if kind == "box.started" else _parse_agent(str(payload.get("agent") or ""))
        model = "" if kind == "box.started" else str(payload.get("model") or "")
        pkg, ev_image, wf_kind = str(payload.get("package") or workspace), str(payload.get("image") or image), str(payload.get("kind") or "proof_sandbox")
        wf_id = _resolve_wf_id(payload, run_id=run_id, kind=wf_kind, agent=agent.value, model=model, workspace=pkg, seq=seq, at=at)
        drafts.append(_new_draft(wf_id, kind=wf_kind, agent=agent, model=model, image=ev_image, workspace=pkg, started_at=at, updated_at=at, order=seq))
        return

    if kind == "box.agent_finished":
        raw_agent = str(payload.get("agent") or "")
        if not raw_agent:
            return
        agent = _parse_agent(raw_agent)
        fault = str(payload["fault"]) if isinstance(payload.get("fault"), str) and payload["fault"] else None
        next_state = (
            BoxWorkflowState.STOPPED if fault and fault.strip().lower() == "stopped"
            else BoxWorkflowState.FAILED if fault else BoxWorkflowState.FINISHED
        )
        changes_n, said = int(payload.get("changes") or 0), str(payload.get("said") or "")
        target = _find(agent=agent, only_open=True) or _find(agent=agent)
        if target is None:
            wf_id = workflow_id_for(run_id=run_id, kind="proof_sandbox", agent=agent.value, model="", workspace=workspace, seq=seq, started_at=at)
            drafts.append(_new_draft(wf_id, kind="proof_sandbox", agent=agent, image=image, state=next_state, files_changed=changes_n, said=said, fault=fault, workspace=workspace, started_at=at, updated_at=at, order=seq))
        else:
            target.state, target.fault, target.said = next_state, fault, said or target.said
            target.files_changed = max(target.files_changed, changes_n)
            target.updated_at, target.order = at or target.updated_at, max(target.order, seq)
        return

    if kind in {"box.agent_copied_back", "box.copied_back"}:
        target = _find(exclude_shell=True) if kind == "box.agent_copied_back" else _find(agent=BoxWorkflowAgent.SHELL)
        if target is None:
            return
        paths = [str(p) for p in payload.get("paths", ()) if isinstance(p, str) and p]
        if paths:
            merged_paths = list(dict.fromkeys([*target.changed_paths, *paths]))[:MAX_CHANGED_PATHS]
            target.changed_paths = merged_paths
            target.files_changed = max(target.files_changed, len(merged_paths))
            copied_set = set(paths)
            target.files = (
                [BoxWorkflowFile(path=p, fit="copied") for p in merged_paths]
                if not target.files
                else [replace(e, fit="copied") if e.path in copied_set else e for e in target.files]
            )
        if not target.workspace and (folder := str(payload.get("folder") or workspace)):
            target.workspace = folder
        if int(payload.get("left") or 0) == 0 and not payload.get("stopped"):
            target.state = BoxWorkflowState.COPIED
        target.updated_at, target.order = at or target.updated_at, max(target.order, seq)


def from_runtime_state(
    agent_state: Mapping[str, Any] | None,
    box_changes: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] = (),
    *,
    run_id: str = "",
    workspace: str = "",
    image: str = "",
    now: datetime | None = None,
) -> list[BoxWorkflowRun]:
    """Project live + historical unique boxed workflow runs from runtime state and journal events."""
    drafts: list[_DraftRun] = []
    for index, event in enumerate(events):
        if isinstance(event, Mapping):
            _apply_event(drafts, event, index=index, run_id=run_id, workspace=workspace, image=image)

    live_agent = _unwrap_agent_state(agent_state)
    live_target: _DraftRun | None = None
    if live_agent is not None:
        agent = _parse_agent(str(live_agent["agent"]))
        model, pkg = str(live_agent.get("model") or ""), str(live_agent.get("package") or workspace)
        fault = str(live_agent["fault"]) if isinstance(live_agent.get("fault"), str) and live_agent["fault"] else None
        live_state = _normalize_agent_state(str(live_agent.get("state") or "working"), fault)
        said, live_image = str(live_agent.get("said") or ""), str(live_agent.get("image") or image)
        changes_summary = live_agent.get("changes") if isinstance(live_agent.get("changes"), Mapping) else {}
        files_n = int(changes_summary.get("files") or 0)

        live_target = next(
            (d for d in reversed(drafts) if d.agent is agent and (not model or not d.model or d.model == model)),
            None,
        )
        if live_target is None:
            wf_id = workflow_id_for(run_id=run_id, kind="proof_sandbox", agent=agent.value, model=model, workspace=pkg)
            live_target = _new_draft(
                wf_id, kind="proof_sandbox", agent=agent, model=model, image=live_image, state=live_state,
                files_changed=files_n, said=said, fault=fault, workspace=pkg, order=len(drafts) + 1_000_000,
            )
            drafts.append(live_target)
        else:
            if not (live_target.state is BoxWorkflowState.COPIED and live_state is BoxWorkflowState.FINISHED and files_n == 0):
                live_target.state = live_state
            live_target.model, live_target.workspace = model or live_target.model, pkg or live_target.workspace
            live_target.image, live_target.said = live_image or live_target.image, said or live_target.said
            live_target.fault = fault if fault is not None else live_target.fault
            live_target.files_changed = max(live_target.files_changed, files_n)

    if parsed_files := _extract_files_from_changes(box_changes):
        attach_to = live_target or next((d for d in reversed(drafts) if d.agent is not BoxWorkflowAgent.SHELL), None) or (drafts[-1] if drafts else None)
        if attach_to is not None:
            attach_to.files = list(parsed_files)
            attach_to.changed_paths = [entry.path for entry in parsed_files]
            attach_to.files_changed = max(attach_to.files_changed, len(parsed_files))
            if isinstance(box_changes, Mapping) and not attach_to.workspace and isinstance(box_changes.get("folder"), str):
                attach_to.workspace = box_changes["folder"]

    built = [
        (
            (draft.updated_at or draft.started_at or "", draft.order),
            BoxWorkflowRun(
                id=draft.id, kind=draft.kind, agent=draft.agent.value, model=draft.model,
                image=draft.image, image_short=short_image_digest(draft.image),
                state=draft.state.value, stages=build_stages(draft.state, draft.files_changed),
                files_changed=draft.files_changed, changed_paths=tuple(draft.changed_paths),
                said=draft.said, fault=draft.fault, security=DEFAULT_SECURITY, workspace=draft.workspace,
                started_at=draft.started_at, updated_at=draft.updated_at,
                elapsed_s=_compute_elapsed(draft.started_at, draft.updated_at, draft.state, now),
                files=tuple(draft.files),
            ),
        )
        for draft in drafts
    ]
    built.sort(key=lambda item: item[0], reverse=True)
    return [run for _, run in built]


def _merge_two(existing: BoxWorkflowRun, incoming: BoxWorkflowRun) -> BoxWorkflowRun:
    """Merge an incoming projection into an existing persisted run without losing richer fields."""
    files = incoming.files or existing.files
    changed_paths = incoming.changed_paths or existing.changed_paths
    files_changed = max(existing.files_changed, incoming.files_changed, len(files), len(changed_paths))
    image = incoming.image or existing.image
    started_at = existing.started_at or incoming.started_at
    updated_at = incoming.updated_at or existing.updated_at
    state = incoming.state
    # Preserve `copied` terminal state if an incoming snapshot only saw `finished` with no remaining changes.
    if (
        existing.state == BoxWorkflowState.COPIED.value
        and incoming.state == BoxWorkflowState.FINISHED.value
        and incoming.files_changed == 0
    ):
        state = BoxWorkflowState.COPIED.value
    elapsed_s = incoming.elapsed_s if incoming.elapsed_s is not None else existing.elapsed_s
    return BoxWorkflowRun(
        id=existing.id, kind=incoming.kind or existing.kind, agent=incoming.agent,
        model=incoming.model or existing.model, image=image, image_short=short_image_digest(image),
        state=state, stages=build_stages(state, files_changed), files_changed=files_changed,
        changed_paths=changed_paths, said=incoming.said or existing.said,
        fault=incoming.fault if incoming.fault is not None else existing.fault,
        security=incoming.security or existing.security, workspace=incoming.workspace or existing.workspace,
        started_at=started_at, updated_at=updated_at, elapsed_s=elapsed_s, files=files,
    )


class BoxWorkflowLedger:
    """Atomic, bounded persistence of containerized proof workflow runs under `agent-box/workflows.json`."""

    def __init__(self, state_dir: Path, *, max_runs: int = MAX_LEDGER_RUNS) -> None:
        if type(max_runs) is not int or max_runs < 1:
            raise BoxWorkflowError("invalid_max_runs")
        self._dir = Path(state_dir) / LEDGER_DIRNAME
        self._max_runs = max_runs

    @property
    def path(self) -> Path:
        return self._dir / LEDGER_FILENAME

    def _parse(self, raw: bytes | None) -> list[BoxWorkflowRun]:
        if raw is None:
            return []
        try:
            doc = decode(raw)
        except ValueError as err:
            raise BoxWorkflowError(f"box_workflow_ledger_corrupt: {self.path}") from err
        if doc.get("schema") != LEDGER_SCHEMA or not isinstance(doc.get("runs"), list):
            raise BoxWorkflowError(f"box_workflow_ledger_schema: {self.path}")
        return [BoxWorkflowRun.from_dict(item) for item in doc["runs"]]

    def _encode(self, runs: Sequence[BoxWorkflowRun]) -> bytes:
        bounded = list(runs[: self._max_runs])
        encoded = canonical({"schema": LEDGER_SCHEMA, "runs": [run.to_dict() for run in bounded]})
        while len(encoded) > _LEDGER_BYTES_BUDGET and len(bounded) > 1:
            bounded.pop()
            encoded = canonical({"schema": LEDGER_SCHEMA, "runs": [run.to_dict() for run in bounded]})
        return encoded

    def load(self) -> list[BoxWorkflowRun]:
        """Read persisted workflow runs newest-first. Returns `[]` if no ledger file exists yet."""
        return self._parse(read(self.path))

    def get(self, workflow_id: str) -> BoxWorkflowRun | None:
        """Return one persisted workflow run by ID, or `None` if absent."""
        return next((run for run in self.load() if run.id == workflow_id), None)

    def upsert(self, run: BoxWorkflowRun) -> BoxWorkflowRun:
        """Atomically insert or update a single workflow run with bounded retention."""
        merged = self.merge((run,))
        found = next((item for item in merged if item.id == run.id), None)
        return found if found is not None else run

    def merge(self, runs: Sequence[BoxWorkflowRun]) -> list[BoxWorkflowRun]:
        """Atomically merge incoming workflow runs into the ledger, newest-first, bounded to `max_runs`."""
        with owner_file.exclusive(self._dir, LEDGER_FILENAME):
            before = read(self.path)
            existing = self._parse(before)
            by_id: dict[str, BoxWorkflowRun] = {run.id: run for run in existing}
            order: list[str] = [run.id for run in existing]
            for incoming in runs:
                if incoming.id in by_id:
                    by_id[incoming.id] = _merge_two(by_id[incoming.id], incoming)
                    order.remove(incoming.id)
                else:
                    by_id[incoming.id] = incoming
                order.insert(0, incoming.id)

            combined = [by_id[wf_id] for wf_id in order]
            combined.sort(
                key=lambda item: (item.updated_at or item.started_at or "", -order.index(item.id)),
                reverse=True,
            )
            retained = combined[: self._max_runs]
            owner_file.replace(self.path, before, self._encode(retained))
            return retained


def _desktop_files(run: BoxWorkflowRun) -> list[dict[str, Any]]:
    if run.files:
        return [
            {"path": visible(e.path), "kind": e.kind, "bytes": e.bytes, "executable": e.executable, "fit": e.fit, "why": visible(e.why) if e.why else None}
            for e in run.files
        ]
    fit = "copied" if run.state == BoxWorkflowState.COPIED.value else "ready"
    return [{"path": visible(p), "kind": "changed", "bytes": None, "executable": False, "fit": fit, "why": None} for p in run.changed_paths]


def to_desktop_row(run: BoxWorkflowRun) -> dict[str, Any]:
    """Compact Desktop frame row matching `SwarmDetail` / Desktop frame conventions."""
    stages = [stage.to_dict() for stage in run.stages]
    stage_path = [stage.label for stage in run.stages if stage.state != StageState.PENDING.value]
    stages_done = sum(1 for stage in run.stages if stage.state == StageState.DONE.value)
    return {
        "id": run.id, "parent": "core", "group": "box_workflow", "kind": run.kind, "name": run.display_name,
        "agent": run.agent, "model": visible(run.model), "state": run.state, "status": run.status_word,
        "running": run.running, "image": visible(run.image), "image_short": visible(run.image_short),
        "stage_path": stage_path, "stages": stages,
        "figures": {"files_changed": run.files_changed, "elapsed_s": run.elapsed_s, "stages_done": stages_done, "stages_total": len(run.stages)},
        "security": dict(run.security), "files_changed": run.files_changed,
        "changed_paths": [visible(path) for path in run.changed_paths], "workspace": visible(run.workspace),
        "started_at": run.started_at, "updated_at": run.updated_at, "elapsed_s": run.elapsed_s,
        "fault": visible(run.fault) if run.fault else None,
        "settings": {
            "harness": run.agent, "model": visible(run.model) or "—", "kind": run.kind,
            "image": visible(run.image_short) or "—", "state": run.state,
        },
    }


def to_desktop_detail(run: BoxWorkflowRun, *, diff_text: str = "") -> dict[str, Any]:
    """Full single-workflow Desktop detail payload matching `SwarmDetail` conventions."""
    return {
        **to_desktop_row(run),
        "files": _desktop_files(run),
        "said": _sanitize_multiline(run.said, SAID_CHARS_MAX) if run.said else "",
        "diff": _sanitize_multiline(diff_text, DIFF_CHARS_MAX) if diff_text else "",
    }
