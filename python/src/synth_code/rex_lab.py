"""Atomic shared cursor/pin store and bridge dispatcher for Rex Lua research-lab actions.

Pure contracts and SYN-6592 capability schemas live in `synth_code.rex_lab_contracts`
and are re-exported here for callers.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .rex_lab_contracts import (
    CAPABILITY_AUDIT_SCHEMA,
    FORBIDDEN_PRIVILEGED_ACTIONS,
    LAB_BRIDGE_ACTIONS,
    PHYSICAL_CMD_CLICK_GAP,
    REX_LAB_CONTRACT_SCHEMA,
    REX_LAB_STATE_SCHEMA,
    ArrangementPreset,
    CapabilitySnapshot,
    Coordinate,
    FollowState,
    LabAction,
    LabState,
    PaneRecord,
    PaneStatus,
    RexLabRefused,
    RunKind,
    UpstreamGapCode,
    audit_rex_capabilities,
    default_capability_snapshot,
    deny_unknown_fields,
    derive_idempotency_key,
    format_trial_uri,
    pane_osc7501_marker,
    parse_trial_uri,
    validate_idempotency_key,
    validate_identifier,
    validate_label,
    validate_revision,
    validate_width,
    verify_compare_parity,
    verify_target_parity,
)
from .rex_lua import _scope
from .rex_protocol import status as osc7501_status

__all__ = [
    "CAPABILITY_AUDIT_SCHEMA",
    "FORBIDDEN_PRIVILEGED_ACTIONS",
    "LAB_BRIDGE_ACTIONS",
    "PHYSICAL_CMD_CLICK_GAP",
    "REX_LAB_CONTRACT_SCHEMA",
    "REX_LAB_STATE_SCHEMA",
    "ArrangementPreset",
    "CapabilitySnapshot",
    "Coordinate",
    "FollowState",
    "LabAction",
    "LabState",
    "LabStateStore",
    "PaneRecord",
    "PaneStatus",
    "RexLabRefused",
    "RunKind",
    "UpstreamGapCode",
    "audit_rex_capabilities",
    "default_capability_snapshot",
    "derive_idempotency_key",
    "dispatch_lab_action",
    "format_trial_uri",
    "pane_osc7501_marker",
    "parse_trial_uri",
    "validate_identifier",
    "validate_revision",
    "verify_compare_parity",
    "verify_target_parity",
]

_MAX_STATE_BYTES = LIMITS.rex_selection_content_bytes_max
_MAX_WORKERS = LIMITS.rex_pick_choices_max
_FOLLOW_MODES = frozenset({"candidate", "trace_step"})
_PIN_MODES = frozenset({"set", "clear", "toggle"})
_CLICK_TRANSPORTS = frozenset({"api_injected_mouse", "physical_cmd_click"})
_SWARM_EVENTS = frozenset({"started", "settled"})


class LabStateStore:
    """Atomic, owner-private (`0o600`, `O_NOFOLLOW`, `flock`) JSON cursor/pin store."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock_path = path.with_name(path.name + ".lock")

    def _ensure_private_dir(self) -> None:
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise RexLabRefused("unsafe_state_dir", "state", "Lab state directory not owned by user")

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._ensure_private_dir()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def read(self) -> LabState:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError as exc:
            raise RexLabRefused("cursor_state_missing", "state", "No active lab cursor state") from exc
        except OSError as exc:
            raise RexLabRefused("state_unreadable", "state", f"Could not open state: {exc}") from exc
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(_MAX_STATE_BYTES + 1)
        if len(data) > _MAX_STATE_BYTES:
            raise RexLabRefused("state_too_large", "state", "Lab state exceeds byte limit")
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RexLabRefused("corrupt_state", "state", f"Invalid JSON state: {exc}") from exc
        return LabState.from_payload(parsed)

    def write(self, state: LabState) -> LabState:
        self._ensure_private_dir()
        encoded = (json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
        if len(encoded) > _MAX_STATE_BYTES:
            raise RexLabRefused("state_too_large", "state", "Serialized lab state exceeds byte limit")
        fd, tmp_name = tempfile.mkstemp(prefix=".rexlab-", dir=self.path.parent)
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, self.path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return state

    def initialize(
        self,
        active: Coordinate,
        *,
        run_kind: RunKind = RunKind.RESEARCH,
        width_cols: int = 96,
        pinned: Coordinate | None = None,
    ) -> LabState:
        with self.locked():
            return self.write(
                LabState(active=active, run_kind=run_kind, width_cols=width_cols, pinned=pinned)
            )


def _roles_for_run_kind(run_kind: RunKind, coord: Coordinate) -> list[tuple[str, str]]:
    if run_kind is RunKind.TRAINING:
        return [
            ("overview", f"Run · {coord.run_id}"),
            ("trial", f"Trial · {coord.trial_id} @r{coord.revision}"),
            ("trace", f"Trace · {coord.trial_id}"),
        ]
    if run_kind is RunKind.CODE_POLICY_EVAL:
        return [
            ("eval", f"Eval · {coord.run_id}"),
            ("trial", f"Trial · {coord.trial_id} @r{coord.revision}"),
            ("receipt", f"Receipt · @r{coord.revision}"),
        ]
    if run_kind is RunKind.SWARM:
        return [
            ("swarm", f"Swarm · {coord.run_id}"),
            ("trial", f"Trial · {coord.trial_id} @r{coord.revision}"),
        ]
    return [
        ("overview", f"Run · {coord.run_id}"),
        ("trial", f"Trial · {coord.trial_id} @r{coord.revision}"),
    ]


def _check_idempotency(
    state: LabState, key: str, fingerprint: str, *, stage: str
) -> dict[str, Any] | None:
    prior = state.receipts.get(key)
    if prior is None:
        return None
    if prior.get("fingerprint") != fingerprint:
        raise RexLabRefused(
            "idempotency_conflict",
            stage,
            f"idempotency_key {key!r} already committed for a different target",
            expected={"fingerprint": prior.get("fingerprint")},
            observed={"fingerprint": fingerprint},
        )
    return {**dict(prior["receipt"]), "idempotent_replay": True}


def _record_receipt(
    state: LabState, key: str, fingerprint: str, receipt: Mapping[str, Any]
) -> dict[str, Mapping[str, Any]]:
    return {**state.receipts, key: {"fingerprint": fingerprint, "receipt": dict(receipt)}}


def _resolve_target(
    state: LabState, request: Mapping[str, Any], *, stage: str
) -> tuple[Coordinate, dict[str, Any]]:
    raw_target = request.get("target")
    panel = Coordinate.from_payload(raw_target, stage=stage) if raw_target is not None else state.active
    if "expected_revision" in request:
        exp_rev = validate_revision(request["expected_revision"], stage=stage)
        panel = Coordinate(run_id=panel.run_id, trial_id=panel.trial_id, revision=exp_rev)
    return panel, verify_target_parity(state.active, panel, stage=stage)


def _handle_open(
    state: LabState, request: Mapping[str, Any], session_id: str, block_id: str, caps: CapabilitySnapshot
) -> tuple[LabState, dict[str, Any]]:
    allowed = frozenset(
        {"schema", "action", "token", "run_kind", "width_cols", "target", "expected_revision", "idempotency_key", "worker_ids"}
    )
    deny_unknown_fields(request, allowed, stage="open")
    kind_raw = request.get("run_kind", state.run_kind.value)
    try:
        run_kind = RunKind(kind_raw)
    except ValueError as exc:
        raise RexLabRefused("invalid_run_kind", "open", f"Unknown run_kind: {kind_raw!r}") from exc
    width_cols = validate_width(request.get("width_cols", state.width_cols), stage="open")
    target, parity = _resolve_target(state, request, stage="open")
    workers_raw = request.get("worker_ids", ())
    if not isinstance(workers_raw, (list, tuple)) or len(workers_raw) > _MAX_WORKERS:
        raise RexLabRefused("invalid_worker_ids", "open", "worker_ids must be a bounded list")
    worker_ids = tuple(validate_identifier(item, "worker_id", stage="open") for item in workers_raw)
    idem = (
        validate_idempotency_key(request["idempotency_key"], stage="open")
        if "idempotency_key" in request
        else derive_idempotency_key(
            LabAction.OPEN, session_id, block_id, target, extra=(run_kind.value, width_cols, *worker_ids)
        )
    )
    fingerprint = hashlib.sha256(
        json.dumps([target.digest, run_kind.value, width_cols, list(worker_ids)]).encode("utf-8")
    ).hexdigest()
    if (replayed := _check_idempotency(state, idem, fingerprint, stage="open")) is not None:
        return state, replayed

    panes = [
        PaneRecord(f"open.{role}", role, label, PaneStatus.WORKING, target, idem)
        for role, label in _roles_for_run_kind(run_kind, target)
    ]
    if run_kind is RunKind.SWARM:
        panes.extend(
            PaneRecord(f"worker.{wid}", "worker", f"Worker · {wid}", PaneStatus.WORKING, target, idem, worker_id=wid)
            for wid in worker_ids
        )
    kept = [p for p in state.panes if not p.pane_id.startswith(("open.", "worker."))]
    receipt = {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": LabAction.OPEN.value,
        "session_id": session_id,
        "block_id": block_id,
        "idempotency_key": idem,
        "idempotent_replay": False,
        "run_kind": run_kind.value,
        "width_cols": width_cols,
        "coordinate": target.to_dict(),
        "parity": parity,
        "panes": [pane.to_dict() for pane in panes],
        "capabilities": caps.to_dict(),
    }
    nxt = replace(
        state,
        run_kind=run_kind,
        width_cols=width_cols,
        panes=(*kept, *panes),
        receipts=_record_receipt(state, idem, fingerprint, receipt),
        generation=state.generation + 1,
    )
    return nxt, receipt


def _handle_follow(
    state: LabState, request: Mapping[str, Any], session_id: str, block_id: str, caps: CapabilitySnapshot
) -> tuple[LabState, dict[str, Any]]:
    allowed = frozenset(
        {"schema", "action", "token", "enabled", "mode", "step_id", "target", "expected_revision", "idempotency_key"}
    )
    deny_unknown_fields(request, allowed, stage="follow")
    target, parity = _resolve_target(state, request, stage="follow")
    raw_enabled = request.get("enabled", "toggle")
    if raw_enabled == "toggle":
        enabled = not (state.follow.enabled if state.follow is not None else False)
    elif type(raw_enabled) is bool:
        enabled = raw_enabled
    else:
        raise RexLabRefused("invalid_follow", "follow", "enabled must be bool or 'toggle'")
    mode = request.get("mode", state.follow.mode if state.follow is not None else "candidate")
    if not isinstance(mode, str) or mode not in _FOLLOW_MODES:
        raise RexLabRefused("invalid_follow_mode", "follow", f"Unsupported follow mode {mode!r}")
    step_id = request.get("step_id")
    if step_id is not None:
        step_id = validate_identifier(step_id, "step_id", stage="follow")
    idem = (
        validate_idempotency_key(request["idempotency_key"], stage="follow")
        if "idempotency_key" in request
        else derive_idempotency_key(
            LabAction.FOLLOW, session_id, block_id, target, extra=(enabled, mode, step_id)
        )
    )
    follow = FollowState(enabled=enabled, mode=mode, coordinate=target, step_id=step_id)
    updated = [
        replace(p, label=f"{p.role.title()} · {target.trial_id} @r{target.revision}", status=PaneStatus.WORKING, coordinate=target)
        if enabled and p.role in {"trial", "trace"}
        else p
        for p in state.panes
        if p.pane_id != "follow.active"
    ]
    follow_pane = PaneRecord(
        "follow.active",
        "follow",
        f"Follow · {target.trial_id}",
        PaneStatus.WORKING if enabled else PaneStatus.ENDED,
        target,
        idem,
    )
    updated.append(follow_pane)
    receipt = {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": LabAction.FOLLOW.value,
        "session_id": session_id,
        "block_id": block_id,
        "idempotency_key": idem,
        "coordinate": target.to_dict(),
        "parity": parity,
        "follow": follow.to_dict(),
        "pane": follow_pane.to_dict(),
        "capabilities": caps.to_dict(),
    }
    return replace(state, follow=follow, panes=tuple(updated), generation=state.generation + 1), receipt


def _handle_pin(
    state: LabState, request: Mapping[str, Any], session_id: str, block_id: str, caps: CapabilitySnapshot
) -> tuple[LabState, dict[str, Any]]:
    allowed = frozenset({"schema", "action", "token", "mode", "target", "expected_revision", "idempotency_key"})
    deny_unknown_fields(request, allowed, stage="pin")
    mode = request.get("mode", "toggle")
    if not isinstance(mode, str) or mode not in _PIN_MODES:
        raise RexLabRefused("invalid_pin_mode", "pin", f"Unsupported pin mode {mode!r}")
    target, parity = _resolve_target(state, request, stage="pin")
    if mode == "clear" or (mode == "toggle" and state.pinned == target):
        new_pin, pinned_flag = None, False
    else:
        new_pin, pinned_flag = target, True
    idem = (
        validate_idempotency_key(request["idempotency_key"], stage="pin")
        if "idempotency_key" in request
        else derive_idempotency_key(LabAction.PIN, session_id, block_id, target, extra=(mode, pinned_flag))
    )
    marker = osc7501_status(
        "working" if pinned_flag else "clear",
        "rexlab/pin",
        title=f"Pin · {target.trial_id} @r{target.revision}" if pinned_flag else None,
    )
    receipt = {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": LabAction.PIN.value,
        "session_id": session_id,
        "block_id": block_id,
        "idempotency_key": idem,
        "pinned_active": pinned_flag,
        "coordinate": target.to_dict(),
        "pinned": new_pin.to_dict() if new_pin is not None else None,
        "parity": parity,
        "osc8_uri": new_pin.uri if new_pin is not None else None,
        "osc7501": marker,
        "capabilities": caps.to_dict(),
    }
    return replace(state, pinned=new_pin, generation=state.generation + 1), receipt


def _handle_compare(
    state: LabState, request: Mapping[str, Any], session_id: str, block_id: str, caps: CapabilitySnapshot
) -> tuple[LabState, dict[str, Any]]:
    allowed = frozenset(
        {"schema", "action", "token", "target", "baseline", "expected_revision", "width_cols", "idempotency_key", "require_atomic_close"}
    )
    deny_unknown_fields(request, allowed, stage="compare")
    require_atomic = request.get("require_atomic_close", False)
    if type(require_atomic) is not bool:
        raise RexLabRefused("invalid_request", "compare", "require_atomic_close must be boolean")
    if require_atomic:
        caps.require_atomic_close(stage="compare")
    if state.pinned is None:
        raise RexLabRefused("missing_pin", "compare", "No pinned baseline coordinate exists.")
    active_target = (
        Coordinate.from_payload(request["target"], stage="compare") if "target" in request else state.active
    )
    if "expected_revision" in request:
        exp_rev = validate_revision(request["expected_revision"], stage="compare")
        active_target = Coordinate(active_target.run_id, active_target.trial_id, exp_rev)
    baseline_target = (
        Coordinate.from_payload(request["baseline"], stage="compare") if "baseline" in request else state.pinned
    )
    parity = verify_compare_parity(state.active, state.pinned, active_target, baseline_target, stage="compare")
    width_cols = validate_width(request.get("width_cols", state.width_cols), stage="compare")
    idem = (
        validate_idempotency_key(request["idempotency_key"], stage="compare")
        if "idempotency_key" in request
        else derive_idempotency_key(
            LabAction.COMPARE, session_id, block_id, active_target, extra=(baseline_target.digest, width_cols)
        )
    )
    fingerprint = hashlib.sha256(
        json.dumps([active_target.digest, baseline_target.digest, width_cols]).encode("utf-8")
    ).hexdigest()
    if (replayed := _check_idempotency(state, idem, fingerprint, stage="compare")) is not None:
        return state, replayed

    compare_panes = (
        PaneRecord("compare.active", "compare_active", f"Active · {active_target.trial_id} @r{active_target.revision}", PaneStatus.WORKING, active_target, idem),
        PaneRecord("compare.baseline", "compare_pin", f"Pin · {baseline_target.trial_id} @r{baseline_target.revision}", PaneStatus.WAITING, baseline_target, idem, reason="comparison"),
    )
    kept = [p for p in state.panes if not p.pane_id.startswith("compare.")]
    receipt = {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": LabAction.COMPARE.value,
        "session_id": session_id,
        "block_id": block_id,
        "idempotency_key": idem,
        "idempotent_replay": False,
        "width_cols": width_cols,
        "active": active_target.to_dict(),
        "baseline": baseline_target.to_dict(),
        "parity": parity,
        "panes": [pane.to_dict() for pane in compare_panes],
        "capabilities": caps.to_dict(),
    }
    nxt = replace(
        state,
        width_cols=width_cols,
        panes=(*kept, *compare_panes),
        receipts=_record_receipt(state, idem, fingerprint, receipt),
        generation=state.generation + 1,
    )
    return nxt, receipt


def _handle_sync_cursor(
    state: LabState, request: Mapping[str, Any], session_id: str, block_id: str, caps: CapabilitySnapshot
) -> tuple[LabState, dict[str, Any]]:
    deny_unknown_fields(request, frozenset({"schema", "action", "token", "coordinate"}), stage="sync")
    nxt_coord = Coordinate.from_payload(request.get("coordinate"), stage="sync")
    if nxt_coord.run_id != state.active.run_id:
        raise RexLabRefused(
            "target_run_mismatch",
            "sync",
            f"Cannot drift onto foreign run {nxt_coord.run_id!r} (active {state.active.run_id!r})",
            expected=state.active.to_dict(),
            observed=nxt_coord.to_dict(),
        )
    if nxt_coord.revision < state.active.revision:
        raise RexLabRefused(
            "stale_revision",
            "sync",
            f"Cursor revision {nxt_coord.revision} predates active {state.active.revision}",
            expected=state.active.to_dict(),
            observed=nxt_coord.to_dict(),
        )
    follow = state.follow
    panes = state.panes
    if follow is not None and follow.enabled:
        follow = replace(follow, coordinate=nxt_coord)
        panes = tuple(
            replace(
                p,
                label=f"Follow · {nxt_coord.trial_id}" if p.pane_id == "follow.active" else f"{p.role.title()} · {nxt_coord.trial_id} @r{nxt_coord.revision}",
                coordinate=nxt_coord,
            )
            if p.role in {"follow", "trial", "trace"}
            else p
            for p in state.panes
        )
    nxt = replace(state, active=nxt_coord, follow=follow, panes=panes, generation=state.generation + 1)
    return nxt, {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": LabAction.SYNC_CURSOR.value,
        "session_id": session_id,
        "block_id": block_id,
        "active": nxt_coord.to_dict(),
        "follow_updated": bool(follow and follow.enabled),
        "panes": [pane.to_dict() for pane in nxt.panes],
        "capabilities": caps.to_dict(),
    }


def _handle_secondary(
    action: LabAction,
    state: LabState,
    request: Mapping[str, Any],
    session_id: str,
    block_id: str,
    caps: CapabilitySnapshot,
) -> tuple[LabState, dict[str, Any]]:
    if action is LabAction.ATTENTION:
        deny_unknown_fields(request, frozenset({"schema", "action", "token"}), stage="attention")
        priority = {"approval": 0, "question": 1, "comparison": 2}
        waiting = [p for p in state.panes if p.status is PaneStatus.WAITING]
        if not waiting:
            raise RexLabRefused("no_waiting_pane", "attention", "No pane is waiting on operator")
        waiting.sort(key=lambda p: (priority.get(p.reason or "", 9), p.pane_id))
        return state, {
            "schema": REX_LAB_CONTRACT_SCHEMA,
            "action": action.value,
            "session_id": session_id,
            "block_id": block_id,
            "pane": waiting[0].to_dict(),
            "waiting_count": len(waiting),
        }
    if action is LabAction.CLOSE_PANE:
        deny_unknown_fields(
            request, frozenset({"schema", "action", "token", "pane_id", "expected_label"}), stage="close_pane"
        )
        pane_id = validate_identifier(request.get("pane_id"), "pane_id", stage="close_pane")
        expected_label = validate_label(request.get("expected_label"), "expected_label", stage="close_pane")
        caps.require_atomic_close(stage="close_pane")
        remaining = tuple(p for p in state.panes if not (p.pane_id == pane_id and p.label == expected_label))
        if len(remaining) == len(state.panes):
            raise RexLabRefused("pane_label_mismatch", "close_pane", "Pane or label mismatch")
        return replace(state, panes=remaining, generation=state.generation + 1), {
            "schema": REX_LAB_CONTRACT_SCHEMA,
            "action": action.value,
            "closed_pane_id": pane_id,
            "expected_label": expected_label,
        }
    if action is LabAction.OPEN_WEBVIEW:
        deny_unknown_fields(request, frozenset({"schema", "action", "token", "url"}), stage="webview")
        caps.require_webview(stage="webview")
        return state, {"schema": REX_LAB_CONTRACT_SCHEMA, "action": action.value, "supported": True, "url": str(request.get("url", ""))}
    if action is LabAction.CLICK_OSC8:
        deny_unknown_fields(request, frozenset({"schema", "action", "token", "url", "click_transport"}), stage="osc8")
        transport = request.get("click_transport", "api_injected_mouse")
        if transport not in _CLICK_TRANSPORTS:
            raise RexLabRefused("invalid_click_transport", "osc8", f"Unknown transport {transport!r}")
        if transport == "physical_cmd_click":
            raise RexLabRefused(
                UpstreamGapCode.PHYSICAL_CMD_CLICK_OSC8_UNEMITTED.value,
                "osc8",
                PHYSICAL_CMD_CLICK_GAP["detail"],
                kind="upstream_rex_gap",
                tracking_issue="SYN-6592",
                pressure_record=PHYSICAL_CMD_CLICK_GAP["pressure_record"],
            )
        coord = parse_trial_uri(request.get("url"), stage="osc8")
        nxt, synced = _handle_sync_cursor(state, {"coordinate": coord.to_dict()}, session_id, block_id, caps)
        return nxt, {**synced, "action": action.value, "click_transport": transport, "physical_cmd_click": dict(PHYSICAL_CMD_CLICK_GAP)}
    if action is LabAction.PANE_CLOSED:
        deny_unknown_fields(request, frozenset({"schema", "action", "token", "pane_id", "idempotency_key"}), stage="cleanup")
        pane_id = validate_identifier(request.get("pane_id"), "pane_id", stage="cleanup")
        effect = request.get("idempotency_key")
        if effect is not None:
            effect = validate_idempotency_key(effect, stage="cleanup")
        remaining = tuple(
            pane for pane in state.panes if
            (pane.pane_id != pane_id and pane.block_id != pane_id)
            or (effect is not None and pane.idempotency_key != effect)
        )
        removed = len(state.panes) - len(remaining)
        follow = state.follow
        if removed and not any(p.pane_id == "follow.active" for p in remaining):
            follow = None
        nxt = replace(state, panes=remaining, follow=follow, generation=state.generation + (1 if removed else 0))
        return nxt, {"schema": REX_LAB_CONTRACT_SCHEMA, "action": action.value, "pane_id": pane_id, "removed": removed, "remaining_panes": len(remaining)}
    if action is LabAction.REATTACH:
        deny_unknown_fields(request, frozenset({"schema", "action", "token"}), stage="reattach")
        return state, {"schema": REX_LAB_CONTRACT_SCHEMA, "action": action.value, "session_id": session_id, "block_id": block_id, "restored": state.to_dict(), "capabilities": caps.to_dict()}
    if action is LabAction.SAVE_ARRANGEMENT:
        deny_unknown_fields(request, frozenset({"schema", "action", "token", "workflow_id", "run_kind", "width_cols", "actions"}), stage="arrangement")
        kind_raw = request.get("run_kind", state.run_kind.value)
        try:
            arr_kind = RunKind(kind_raw)
        except ValueError as exc:
            raise RexLabRefused("invalid_run_kind", "arrangement", f"Unknown run_kind: {kind_raw!r}") from exc
        raw_actions = request.get("actions", [LabAction.OPEN.value, LabAction.FOLLOW.value, LabAction.COMPARE.value, LabAction.PIN.value])
        if not isinstance(raw_actions, (list, tuple)) or not all(isinstance(item, str) for item in raw_actions):
            raise RexLabRefused("invalid_arrangement", "arrangement", "actions must be a list of strings")
        preset = ArrangementPreset(
            workflow_id=validate_identifier(request.get("workflow_id"), "workflow_id", stage="arrangement"),
            run_kind=arr_kind,
            width_cols=validate_width(request.get("width_cols", state.width_cols), stage="arrangement"),
            actions=tuple(raw_actions),
        )
        kept = [item for item in state.arrangements if item.workflow_id != preset.workflow_id]
        return replace(state, arrangements=(*kept, preset), generation=state.generation + 1), {"schema": REX_LAB_CONTRACT_SCHEMA, "action": action.value, "arrangement": preset.to_dict()}
    if action is LabAction.LOAD_ARRANGEMENT:
        deny_unknown_fields(request, frozenset({"schema", "action", "token", "workflow_id"}), stage="arrangement")
        wid = validate_identifier(request.get("workflow_id"), "workflow_id", stage="arrangement")
        preset = next((item for item in state.arrangements if item.workflow_id == wid), None)
        if preset is None:
            raise RexLabRefused("arrangement_missing", "arrangement", f"Unknown workflow {wid!r}")
        return _handle_open(state, {"run_kind": preset.run_kind.value, "width_cols": preset.width_cols}, session_id, block_id, caps)
    deny_unknown_fields(request, frozenset({"schema", "action", "token", "worker_id", "event"}), stage="swarm")
    worker_id = validate_identifier(request.get("worker_id"), "worker_id", stage="swarm")
    event_kind = request.get("event")
    if event_kind not in _SWARM_EVENTS:
        raise RexLabRefused("invalid_swarm_event", "swarm", f"Unsupported event {event_kind!r}")
    pane_id = f"worker.{worker_id}"
    kept = [p for p in state.panes if p.pane_id != pane_id]
    if event_kind == "started":
        if sum(1 for p in kept if p.role == "worker") >= _MAX_WORKERS:
            raise RexLabRefused("worker_pane_limit", "swarm", "Maximum worker panes reached")
        idem = derive_idempotency_key(LabAction.SWARM_WORKER, session_id, block_id, state.active, extra=(worker_id,))
        kept.append(PaneRecord(pane_id, "worker", f"Worker · {worker_id}", PaneStatus.WORKING, state.active, idem, worker_id=worker_id))
    nxt = replace(state, run_kind=RunKind.SWARM if event_kind == "started" else state.run_kind, panes=tuple(kept), generation=state.generation + 1)
    return nxt, {"schema": REX_LAB_CONTRACT_SCHEMA, "action": action.value, "worker_id": worker_id, "event": event_kind, "worker_panes": [p.to_dict() for p in nxt.panes if p.role == "worker"]}


def dispatch_lab_action(
    store: LabStateStore,
    request: Mapping[str, Any],
    *,
    session_id: str,
    block_id: str,
    capabilities: CapabilitySnapshot | None = None,
    initial_active: Coordinate | None = None,
    expected_token: str | None = None,
) -> dict[str, Any]:
    """Validate and execute one versioned Rex Lua research-lab bridge request."""
    session_id, block_id = _scope(session_id, block_id)
    if not isinstance(request, Mapping):
        raise RexLabRefused("invalid_request", "decode", "Request must be a JSON object")
    if request.get("schema") != REX_LAB_CONTRACT_SCHEMA:
        raise RexLabRefused("invalid_contract_schema", "decode", f"Expected schema {REX_LAB_CONTRACT_SCHEMA!r}")
    if expected_token is not None and request.get("token") != expected_token:
        raise RexLabRefused("stale_listener", "scope", "Stale Rex listener binding")
    raw_action = request.get("action")
    if not isinstance(raw_action, str):
        raise RexLabRefused("invalid_action", "decode", "Action must be a string")
    if raw_action in FORBIDDEN_PRIVILEGED_ACTIONS:
        raise RexLabRefused(
            "approval_path_required",
            "policy",
            f"Rex Lua scripts cannot execute {raw_action!r}; use Synth Code's approval path.",
        )
    try:
        action = LabAction(raw_action)
    except ValueError as exc:
        raise RexLabRefused("unsupported_action", "decode", f"Unknown lab action {raw_action!r}") from exc
    caps = capabilities if capabilities is not None else default_capability_snapshot()
    with store.locked():
        try:
            state = store.read()
        except RexLabRefused as error:
            if error.code != "cursor_state_missing" or action is not LabAction.OPEN or initial_active is None:
                raise
            state = LabState(active=initial_active)
        if action is LabAction.OPEN:
            nxt, receipt = _handle_open(state, request, session_id, block_id, caps)
        elif action is LabAction.FOLLOW:
            nxt, receipt = _handle_follow(state, request, session_id, block_id, caps)
        elif action is LabAction.PIN:
            nxt, receipt = _handle_pin(state, request, session_id, block_id, caps)
        elif action is LabAction.COMPARE:
            nxt, receipt = _handle_compare(state, request, session_id, block_id, caps)
        elif action is LabAction.SYNC_CURSOR:
            nxt, receipt = _handle_sync_cursor(state, request, session_id, block_id, caps)
        else:
            nxt, receipt = _handle_secondary(action, state, request, session_id, block_id, caps)
        if nxt is not state:
            store.write(nxt)
        return receipt
