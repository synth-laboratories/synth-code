"""Eval-mode trace bundle: every role's trace, folded from a committed journal prefix.

The journal is the source of truth, so the bundle is a pure fold over it: a crash
loses nothing the journal committed, and any prefix folds into a valid bundle.

Layout under the destination directory (created atomically, never overwritten):

- ``manifest.json``                 versions, cursor, roles, per-class counts
- ``traces/<role>.atif.json``       one ATIF trajectory per role (core, subagents, side)
- ``traces/model-io/<role>/<turn>-<step>.json``  journaled request facts + response
- ``facts/timeline.jsonl``          wakes, steers, approvals, effects, nodes, inputs
- ``facts/unclassified.jsonl``      journal kinds this folder does not know yet
- ``screen/``                       copied ``ui_trace`` frames, when one is given

New journal kinds are added as rows in ``_EXACT`` / ``_PREFIX``; a kind in neither
becomes an ``unclassified`` row, never a silent drop.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .history import events
from .history_wire import input_text
from .native import product_version
from .redact import redact, redact_value
from .trajectory_export import _cursor, _run_id, sync_parent

__all__ = [
    "BUNDLE_SCHEMA",
    "BundleInvalid",
    "EventClass",
    "classify",
    "fold",
    "validate_bundle",
    "write_bundle",
]

BUNDLE_SCHEMA = "synth-code.trace-bundle/v1"
ATIF_SCHEMA = "ATIF-v1.8"


class EventClass(Enum):
    """Closed set of timeline rows. ``UNCLASSIFIED`` is the named home of unknown kinds."""

    RUN = "run"
    CONFIG = "config"
    INPUT = "input"
    STEER = "steer"
    TURN = "turn"
    STEP = "step"
    MESSAGE = "message"
    TOOL = "tool"
    NODE = "node"
    WAKE = "wake"
    MONITOR = "monitor"
    APPROVAL = "approval"
    EFFECT = "effect"
    AGENT_MESSAGE = "agent_message"
    ADVICE = "advice"
    PANEL = "panel"
    UNCLASSIFIED = "unclassified"


# Add a new journal kind here (one row) when its lane lands.
_EXACT: dict[str, EventClass] = {
    "panel.updated": EventClass.PANEL,
    "agent.message": EventClass.AGENT_MESSAGE,
    "agent.message_refused": EventClass.AGENT_MESSAGE,
    "message.completed": EventClass.MESSAGE,
}
_PREFIX: tuple[tuple[str, EventClass], ...] = (
    ("run.", EventClass.RUN),
    ("config.", EventClass.CONFIG),
    ("input.steer", EventClass.STEER),
    ("steer.", EventClass.STEER),
    ("input.", EventClass.INPUT),
    ("turn.", EventClass.TURN),
    ("step.", EventClass.STEP),
    ("tool.", EventClass.TOOL),
    ("node.", EventClass.NODE),
    ("wake.", EventClass.WAKE),
    ("monitor.", EventClass.MONITOR),
    ("approval.", EventClass.APPROVAL),
    ("effect.", EventClass.EFFECT),
    ("advice.", EventClass.ADVICE),
)
# Rows kept out of the timeline because they live in per-role traces instead.
_TRACE_ONLY = frozenset({EventClass.STEP, EventClass.MESSAGE})


def classify(kind: str) -> EventClass:
    if kind in _EXACT:
        return _EXACT[kind]
    for prefix, cls in _PREFIX:
        if kind.startswith(prefix):
            return cls
    return EventClass.UNCLASSIFIED


class BundleInvalid(ValueError):
    """A bundle failed its schema check; ``code`` names the broken invariant."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass
class _Role:
    name: str
    steps: list[dict] = field(default_factory=list)
    model_io: list[tuple[str, dict]] = field(default_factory=list)


@dataclass
class Fold:
    cursor: int
    roles: dict[str, _Role]
    timeline: list[dict]
    unclassified: list[dict]
    profile_revision: str | None
    profile_version: dict
    counts: dict[str, int]


def _profile_version(change: dict) -> dict:
    """Typed absence until the profile lane journals a version on the profile."""
    version = change.get("version") if isinstance(change, dict) else None
    if isinstance(version, (str, int)) and not isinstance(version, bool):
        return {"kind": "versioned", "value": version}
    return {"kind": "unversioned", "reason": "profile_carries_no_version"}


def _receipt_messages(receipt: dict) -> str:
    messages = receipt.get("messages") if isinstance(receipt, dict) else None
    if not isinstance(messages, list):
        return ""
    return "\n".join(m["text"] for m in messages if isinstance(m, dict) and isinstance(m.get("text"), str))


def _tool_calls(calls: object) -> list[dict]:
    if not isinstance(calls, list):
        return []
    out = []
    for call in calls:
        arguments = call.get("arguments")
        try:
            parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        except json.JSONDecodeError:
            parsed = {"unparsed": arguments}
        out.append({"tool_call_id": call.get("call_id"), "function_name": call.get("name"), "arguments": parsed})
    return out


def fold(client) -> Fold:
    """Fold the committed journal prefix into per-role traces and a timeline."""
    cursor = _cursor(client)
    turn_role: dict[str, str] = {}
    turn_context: dict[str, dict] = {}
    requested: dict[tuple[str, int], dict] = {}
    roles: dict[str, _Role] = {}
    timeline: list[dict] = []
    unclassified: list[dict] = []
    counts: dict[str, int] = {cls.value: 0 for cls in EventClass}
    profile_revision: str | None = None
    profile_version = _profile_version({})

    def role_of(name: str) -> _Role:
        return roles.setdefault(name, _Role(name))

    for event in events(client, until=cursor):
        kind, payload, turn, seq = event["kind"], event["payload"], event["turn"], event["seq"]
        cls = classify(kind)
        counts[cls.value] += 1
        if cls is EventClass.UNCLASSIFIED:
            unclassified.append({"class": cls.value, "seq": seq, "kind": kind, "turn": turn, "at": event["at"], "payload": payload})
            continue
        if kind == "config.changed" and payload.get("field") == "profile":
            to = payload.get("to") or {}
            profile_revision = to.get("revision")
            profile_version = _profile_version(to)
        if kind == "turn.reserved":
            name = payload.get("display_name")
            if not isinstance(name, str) or not name:
                raise ValueError(f"trace_bundle_turn_role_missing: turn.reserved #{seq}")
            turn_role[turn] = name
            turn_context[turn] = payload.get("context_ref")
            role_of(name)
        elif kind == "input.received":
            target = payload.get("target")
            if isinstance(target, str):
                role_of(target).steps.append(
                    {"source": "user", "timestamp": event["at"], "message": input_text(payload["parts"]),
                     "extra": {"journal_sequence": seq, "input_id": payload.get("id")}}
                )
        elif kind == "step.requested":
            requested[(turn, payload["step"])] = {"seq": seq, "payload": payload}
        elif kind == "step.answered":
            if turn not in turn_role:
                raise ValueError(f"trace_bundle_step_without_turn: step.answered #{seq} turn={turn}")
            role = role_of(turn_role[turn])
            step_index = _answered_step(payload, requested, turn)
            request = requested.get((turn, step_index))
            receipt = payload.get("receipt")
            role.steps.append(
                {"source": "agent", "timestamp": event["at"], "message": _receipt_messages(receipt),
                 "tool_calls": _tool_calls(payload.get("function_calls")),
                 "extra": {"journal_sequence": seq, "turn": turn, "step": step_index,
                           "request_sequence": request["seq"] if request else None}}
            )
            role.model_io.append((
                f"{turn}-{step_index}",
                {"turn": turn, "step": step_index, "role": role.name,
                 "request": {
                     "journal_sequence": request["seq"] if request else None,
                     "request_digest": request["payload"].get("request_digest") if request else None,
                     "idempotency_key": request["payload"].get("idempotency_key") if request else None,
                     "context_ref": turn_context.get(turn),
                     # The event carries the digest only. With profile `trace.capture = "full"`
                     # the exact body is a `step_model_io` blob, which `sim/eval_out.py` writes.
                     "body": {"kind": "not_in_event", "reason": "body_is_a_capture_blob_in_step_model_io"},
                 },
                 "response": {"journal_sequence": seq, "payload": payload}},
            ))
        if cls not in _TRACE_ONLY:
            timeline.append({"class": cls.value, "seq": seq, "kind": kind, "turn": turn,
                             "role": turn_role.get(turn), "at": event["at"], "payload": payload})
    return Fold(cursor, roles, timeline, unclassified, profile_revision, profile_version, counts)


def _answered_step(payload: dict, requested: dict, turn: str) -> int:
    step = payload.get("step")
    if isinstance(step, int) and not isinstance(step, bool):
        return step
    # step.answered omits the index: it answers the latest open request of its turn.
    open_steps = [index for (owner, index) in requested if owner == turn]
    if not open_steps:
        raise ValueError(f"trace_bundle_answer_without_request: turn={turn}")
    return max(open_steps)


def _atif(client, role: _Role, versions: dict) -> dict:
    steps = [{"step_id": index + 1, **step} for index, step in enumerate(role.steps)]
    return {
        "schema_version": ATIF_SCHEMA,
        "session_id": f"{_run_id(client)}/{role.name}",
        "agent": {"name": f"synth-code/{role.name}", "version": versions["product"]},
        "steps": steps,
        "extra": {"role": role.name},
    }


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(redact_value(value), allow_nan=False, sort_keys=True, indent=1))


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(redact_value(row), allow_nan=False, sort_keys=True) + "\n" for row in rows))


def _copy_screen(source: Path, target: Path) -> None:
    """Copy one frame file, redacted when it is text. Links are left out: they can lead anywhere."""
    if source.is_symlink() or not source.is_file():
        return
    data = source.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        pass  # An image: nothing to match, copied as it is.
    else:
        data = redact(text)[0].encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _make_private(root: Path) -> None:
    """Only this user may open the bundle, whatever the umask or the copied files' modes."""
    for directory, _, files in os.walk(root):
        os.chmod(directory, 0o700)
        for name in files:
            os.chmod(os.path.join(directory, name), 0o600)


def write_bundle(client, destination: Path, *, ui_trace: Path | None = None) -> dict:
    """Write one sealed trace bundle; refuses to overwrite an existing destination."""
    destination = destination.absolute()
    if destination.exists():
        raise FileExistsError(f"trace_bundle_destination_exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    folded = fold(client)
    describe = client.send("describe")
    versions = {"product": product_version(), "runtime_sha256": describe.get("runtimeSha256")}
    with tempfile.TemporaryDirectory(prefix=".trace-bundle-", dir=destination.parent) as scratch:
        root = Path(scratch) / "bundle"
        for role in folded.roles.values():
            _write_json(root / "traces" / f"{role.name}.atif.json", _atif(client, role, versions))
            for name, record in role.model_io:
                _write_json(root / "traces" / "model-io" / role.name / f"{name}.json", record)
        _write_jsonl(root / "facts" / "timeline.jsonl", folded.timeline)
        _write_jsonl(root / "facts" / "unclassified.jsonl", folded.unclassified)
        screens = {"kind": "absent", "reason": "no_ui_trace"}
        if ui_trace is not None:
            (root / "screen").mkdir()
            if ui_trace.is_dir():
                for source in sorted(ui_trace.rglob("*")):
                    _copy_screen(source, root / "screen" / source.relative_to(ui_trace))
            else:
                _copy_screen(ui_trace, root / "screen" / ui_trace.name)
            screens = {"kind": "captured", "source": str(ui_trace)}
        manifest = {
            "schema": BUNDLE_SCHEMA,
            "run_id": str(_run_id(client)),
            "journal_cursor": folded.cursor,
            "versions": versions | {"profile_revision": folded.profile_revision, "profile": folded.profile_version},
            "roles": {r.name: {"steps": sum(s["source"] == "agent" for s in r.steps), "model_io": len(r.model_io)}
                      for r in folded.roles.values()},
            "counts": folded.counts,
            "screens": screens,
            "contents": "Full conversation: every model request, reply and tool result. Recognised secrets are masked.",
        }
        _write_json(root / "manifest.json", manifest)
        _make_private(root)
        os.rename(root, destination)
        sync_parent(destination)
    return {"path": str(destination), "journal_cursor": folded.cursor, "roles": sorted(folded.roles)}


def validate_bundle(path: Path) -> dict:
    """Schema check: manifest, one ATIF per role, model I/O for every agent step."""
    manifest_path = path / "manifest.json"
    if not manifest_path.is_file():
        raise BundleInvalid("manifest_missing", str(manifest_path))
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("schema") != BUNDLE_SCHEMA:
        raise BundleInvalid("schema_mismatch", repr(manifest.get("schema")))
    profile = manifest["versions"]["profile"]
    if profile.get("kind") not in {"versioned", "unversioned"}:
        raise BundleInvalid("profile_version_untyped", repr(profile))
    for name, summary in manifest["roles"].items():
        atif_path = path / "traces" / f"{name}.atif.json"
        if not atif_path.is_file():
            raise BundleInvalid("role_trace_missing", name)
        atif = json.loads(atif_path.read_text())
        if atif.get("schema_version") != ATIF_SCHEMA:
            raise BundleInvalid("atif_schema_mismatch", name)
        ids = [step["step_id"] for step in atif["steps"]]
        if ids != list(range(1, len(ids) + 1)):
            raise BundleInvalid("atif_step_ids_not_dense", name)
        for step in atif["steps"]:
            if step["source"] not in {"user", "agent"} or "journal_sequence" not in step["extra"]:
                raise BundleInvalid("atif_step_malformed", f"{name}#{step['step_id']}")
        agent = [s for s in atif["steps"] if s["source"] == "agent"]
        if len(agent) != summary["steps"]:
            raise BundleInvalid("role_step_count_mismatch", name)
        for step in agent:
            io = path / "traces" / "model-io" / name / f"{step['extra']['turn']}-{step['extra']['step']}.json"
            if not io.is_file():
                raise BundleInvalid("model_io_missing", str(io.relative_to(path)))
    for jsonl in ("timeline", "unclassified"):
        if not (path / "facts" / f"{jsonl}.jsonl").is_file():
            raise BundleInvalid("facts_missing", jsonl)
    return manifest
