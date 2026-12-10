"""Pure versioned contracts, validators, and SYN-6592 gap mapping for Rex Lua lab actions.

Zero filesystem or subprocess I/O; imported by `synth_code.rex_lab` and
`synth_code.rex_lab_lua`. Capability gap codes mirror
`scripts/eval_rex_surface_contracts.py` verbatim.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .limits import LIMITS
from .rex_lua import _LINK, RexLuaRefused, _scope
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
    "PaneRecord",
    "PaneStatus",
    "RexLabRefused",
    "RunKind",
    "UpstreamGapCode",
    "audit_rex_capabilities",
    "default_capability_snapshot",
    "deny_unknown_fields",
    "derive_idempotency_key",
    "format_trial_uri",
    "pane_osc7501_marker",
    "parse_trial_uri",
    "validate_idempotency_key",
    "validate_identifier",
    "validate_label",
    "validate_revision",
    "validate_width",
    "verify_compare_parity",
    "verify_target_parity",
]

REX_LAB_CONTRACT_SCHEMA = "synth-code.rex-lab-action.v1"
REX_LAB_STATE_SCHEMA = "synth-code.rex-lab-state.v1"
CAPABILITY_AUDIT_SCHEMA = "synth-code.rex-capabilities.v1"

# Strict allowlist matching `rex_lua._KEY`: rejects whitespace, quotes, slashes,
# traversal, NUL, control characters, and shell/Lua metacharacters.
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_REVISION_MAX = 2**63 - 1 if LIMITS.rex_lua_request_bytes_max else 0
_DIGEST_HEX_CHARS = len(hashlib.sha256(b"").hexdigest())
_MAX_LABEL_CHARS = LIMITS.rex_pick_choice_chars_max
_MAX_URI_CHARS = LIMITS.activity_row_chars
_FOLLOW_MODES = frozenset({"candidate", "trace_step"})
_VALID_WIDTH_BOUNDS = (20, 512)
_DUMMY_SESSION = "session:00000000-0000-0000-0000-000000000000"


class LabAction(StrEnum):
    OPEN = "lab_open"
    FOLLOW = "lab_follow"
    COMPARE = "lab_compare"
    PIN = "lab_pin"
    ATTENTION = "lab_attention"
    CLOSE_PANE = "lab_close_pane"
    OPEN_WEBVIEW = "lab_open_webview"
    CLICK_OSC8 = "lab_click_osc8"
    SYNC_CURSOR = "lab_sync_cursor"
    PANE_CLOSED = "lab_pane_closed"
    REATTACH = "lab_reattach"
    SAVE_ARRANGEMENT = "lab_save_arrangement"
    LOAD_ARRANGEMENT = "lab_load_arrangement"
    SWARM_WORKER = "lab_swarm_worker"


LAB_BRIDGE_ACTIONS: frozenset[str] = frozenset(item.value for item in LabAction)

# Direct execution, spend, approval, and terminal writes must go through Synth Code's
# approval path and are refused unconditionally at the Lua bridge boundary.
FORBIDDEN_PRIVILEGED_ACTIONS: frozenset[str] = frozenset(
    {
        "approve",
        "approve_request",
        "deny_request",
        "dispatch_job",
        "exec_shell",
        "launch_job",
        "raw_rex_do",
        "set_budget",
        "spend",
        "start_job",
        "terminal_write",
    }
)


class RunKind(StrEnum):
    RESEARCH = "research"
    TRAINING = "training"
    CODE_POLICY_EVAL = "code_policy_eval"
    SWARM = "swarm"


class PaneStatus(StrEnum):
    WORKING = "working"
    WAITING = "waiting"
    ENDED = "ended"


class UpstreamGapCode(StrEnum):
    """Exact SYN-6592 gap codes matching `scripts/eval_rex_surface_contracts.py`."""

    CLOSE_CAPABILITY_UNSUPPORTED = "close_capability_unsupported"
    PHYSICAL_CMD_CLICK_OSC8_UNEMITTED = "physical_cmd_click_osc8_unemitted"
    IN_MUX_WEBVIEW_BLOCK_UNSUPPORTED = "in_mux_webview_block_unsupported"


PHYSICAL_CMD_CLICK_GAP: Mapping[str, str] = {
    "code": UpstreamGapCode.PHYSICAL_CMD_CLICK_OSC8_UNEMITTED.value,
    "status": "upstream_gap_unverified",
    "tracking_issue": "SYN-6592",
    "pressure_record": "b3c6e365-8858-4c7b-a26e-b17b32d83868",
    "detail": (
        "macOS Rex routes physical Cmd-click on OSC 8 URIs to custom URL scheme "
        "handling without emitting terminal.url_clicked; only API-injected mouse "
        "events emit it."
    ),
}


class RexLabRefused(RexLuaRefused):
    """Typed refusal separating semantic failure authority from display text."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        kind: str = "rex_lab_refusal",
        tracking_issue: str | None = None,
        pressure_record: str | None = None,
        expected: Mapping[str, Any] | None = None,
        observed: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code, stage, detail)
        self.kind = kind
        self.tracking_issue = tracking_issue
        self.pressure_record = pressure_record
        self.expected = dict(expected) if expected is not None else None
        self.observed = dict(observed) if observed is not None else None

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "service": "rex",
            "kind": self.kind,
            "stage": self.stage,
            "code": self.code,
            "detail": str(self),
        }
        if self.tracking_issue is not None:
            body["tracking_issue"] = self.tracking_issue
        if self.pressure_record is not None:
            body["pressure_record"] = self.pressure_record
        if self.expected is not None:
            body["expected"] = self.expected
        if self.observed is not None:
            body["observed"] = self.observed
        return body


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def validate_identifier(value: object, field: str, *, stage: str = "validate") -> str:
    """Validate an allowlisted identifier containing zero shell/Lua metacharacters."""
    if not isinstance(value, str) or ".." in value or _IDENT_RE.fullmatch(value) is None:
        raise RexLabRefused(
            f"invalid_{field}",
            stage,
            f"Field {field!r} must match [A-Za-z0-9][A-Za-z0-9_.:-]{{0,127}} without '..'",
        )
    return value


def validate_idempotency_key(value: object, *, stage: str = "validate") -> str:
    return validate_identifier(value, "idempotency_key", stage=stage)


def validate_revision(value: object, *, stage: str = "validate") -> int:
    """Validate a positive signed-int64 event revision."""
    if type(value) is not int or value < 1 or value > _REVISION_MAX:
        raise RexLabRefused("invalid_revision", stage, "Revision must be a positive 64-bit integer")
    return value


def validate_label(value: object, field: str, *, stage: str = "validate") -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > _MAX_LABEL_CHARS
        or _has_control_chars(value)
    ):
        raise RexLabRefused(
            f"invalid_{field}", stage, f"Field {field!r} must be concise printable text"
        )
    return value


def validate_width(value: object, *, stage: str = "validate") -> int:
    low, high = _VALID_WIDTH_BOUNDS
    if type(value) is not int or value < low or value > high:
        raise RexLabRefused(
            "invalid_width_cols", stage, f"width_cols must be an integer between {low} and {high}"
        )
    return value


def deny_unknown_fields(payload: Mapping[str, Any], allowed: frozenset[str], *, stage: str) -> None:
    unknown = sorted(str(key) for key in payload if key not in allowed)
    if unknown:
        raise RexLabRefused("unknown_fields", stage, f"Unexpected fields: {', '.join(unknown)}")


@dataclass(frozen=True, slots=True)
class Coordinate:
    """Immutable `(run_id, trial_id, revision)` shared across terminal, receipt, and Rex."""

    run_id: str
    trial_id: str
    revision: int

    def __post_init__(self) -> None:
        validate_identifier(self.run_id, "run_id")
        validate_identifier(self.trial_id, "trial_id")
        validate_revision(self.revision)

    @property
    def uri(self) -> str:
        return format_trial_uri(self.run_id, self.trial_id, self.revision)

    @property
    def digest(self) -> str:
        raw = json.dumps([self.run_id, self.trial_id, self.revision], separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "revision": self.revision,
            "uri": self.uri,
            "digest": self.digest,
        }

    @classmethod
    def from_payload(cls, raw: object, *, stage: str = "decode") -> Coordinate:
        if not isinstance(raw, Mapping):
            raise RexLabRefused("invalid_coordinate", stage, "Coordinate must be an object")
        deny_unknown_fields(
            raw, frozenset({"run_id", "trial_id", "revision", "uri", "digest"}), stage=stage
        )
        coord = cls(
            run_id=validate_identifier(raw.get("run_id"), "run_id", stage=stage),
            trial_id=validate_identifier(raw.get("trial_id"), "trial_id", stage=stage),
            revision=validate_revision(raw.get("revision"), stage=stage),
        )
        if "uri" in raw and raw["uri"] != coord.uri:
            raise RexLabRefused("coordinate_uri_mismatch", stage, "Coordinate URI disagrees")
        if "digest" in raw and raw["digest"] != coord.digest:
            raise RexLabRefused("coordinate_digest_mismatch", stage, "Coordinate digest disagrees")
        return coord


def format_trial_uri(run_id: str, trial_id: str, revision: int) -> str:
    clean_run = validate_identifier(run_id, "run_id", stage="link")
    clean_trial = validate_identifier(trial_id, "trial_id", stage="link")
    clean_rev = validate_revision(revision, stage="link")
    uri = f"synth://trial/{clean_run}/{clean_trial}@rev={clean_rev}"
    if len(uri) > _MAX_URI_CHARS:
        raise RexLabRefused("malformed_trial_uri", "link", "Trial URI exceeds byte limit")
    return uri


def parse_trial_uri(uri: object, *, stage: str = "link") -> Coordinate:
    if not isinstance(uri, str) or len(uri) > _MAX_URI_CHARS:
        raise RexLabRefused("malformed_trial_uri", stage, "Expected a bounded trial URI string")
    match = _LINK.fullmatch(uri)
    if match is None:
        raise RexLabRefused("malformed_trial_uri", stage, f"Malformed trial URI: {uri!r}")
    run_id, trial_id, rev_raw = match.groups()
    return Coordinate(
        run_id=validate_identifier(run_id, "run_id", stage=stage),
        trial_id=validate_identifier(trial_id, "trial_id", stage=stage),
        revision=validate_revision(int(rev_raw), stage=stage),
    )


def pane_osc7501_marker(
    pane_status: PaneStatus, identity: str, *, title: str | None = None, permission: bool = False
) -> str:
    wire_state = {
        PaneStatus.WORKING: "working",
        PaneStatus.WAITING: "blocked",
        PaneStatus.ENDED: "done",
    }[pane_status]
    return osc7501_status(
        wire_state, identity, title=title, permission=permission and pane_status is PaneStatus.WAITING
    )


def verify_target_parity(
    terminal: Coordinate, panel: Coordinate, *, stage: str = "parity", label: str = "panel"
) -> dict[str, Any]:
    """Fail closed if `panel` disagrees with `terminal` on run_id, trial_id, or revision."""
    if panel.run_id != terminal.run_id:
        raise RexLabRefused(
            "target_run_mismatch",
            stage,
            f"{label} run_id {panel.run_id!r} != terminal {terminal.run_id!r}",
            expected=terminal.to_dict(),
            observed=panel.to_dict(),
        )
    if panel.trial_id != terminal.trial_id:
        raise RexLabRefused(
            "target_trial_mismatch",
            stage,
            f"{label} trial_id {panel.trial_id!r} != terminal {terminal.trial_id!r}",
            expected=terminal.to_dict(),
            observed=panel.to_dict(),
        )
    if panel.revision != terminal.revision:
        code = "stale_revision" if panel.revision < terminal.revision else "target_revision_mismatch"
        raise RexLabRefused(
            code,
            stage,
            f"{label} revision {panel.revision} != terminal {terminal.revision}",
            expected=terminal.to_dict(),
            observed=panel.to_dict(),
        )
    return {
        "verified": True,
        "run_id": terminal.run_id,
        "trial_id": terminal.trial_id,
        "revision": terminal.revision,
        "digest": terminal.digest,
    }


def verify_compare_parity(
    terminal_active: Coordinate,
    terminal_pinned: Coordinate,
    panel_active: Coordinate,
    panel_baseline: Coordinate,
    *,
    stage: str = "compare",
) -> dict[str, Any]:
    return {
        "verified": True,
        "active": verify_target_parity(terminal_active, panel_active, stage=stage, label="active_panel"),
        "baseline": verify_target_parity(terminal_pinned, panel_baseline, stage=stage, label="baseline_panel"),
    }


@dataclass(frozen=True, slots=True)
class CapabilitySnapshot:
    """Honest Rex API capability audit preserving SYN-6592 upstream gaps."""

    rex_version: str
    api_revision: int
    instance_id: str
    atomic_compare_label_close_supported: bool
    webview_block_supported: bool
    block_close_properties: tuple[str, ...]
    block_creator_flavors: tuple[str, ...]
    upstream_gaps: tuple[Mapping[str, str], ...]

    def __post_init__(self) -> None:
        if not self.rex_version or not self.instance_id:
            raise ValueError("rex_version and instance_id must be non-empty")
        if type(self.api_revision) is not int or self.api_revision < 0:
            raise ValueError("api_revision must be a non-negative integer")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CAPABILITY_AUDIT_SCHEMA,
            "rex_version": self.rex_version,
            "api_revision": self.api_revision,
            "instance_id": self.instance_id,
            "atomic_compare_label_close_supported": self.atomic_compare_label_close_supported,
            "webview_block_supported": self.webview_block_supported,
            "physical_cmd_click_osc8_status": PHYSICAL_CMD_CLICK_GAP["status"],
            "block_close_properties": list(self.block_close_properties),
            "block_creator_flavors": list(self.block_creator_flavors),
            "upstream_gaps": [dict(gap) for gap in self.upstream_gaps],
        }

    def require_atomic_close(self, *, stage: str) -> None:
        if not self.atomic_compare_label_close_supported:
            raise RexLabRefused(
                UpstreamGapCode.CLOSE_CAPABILITY_UNSUPPORTED.value,
                stage,
                "Installed Rex block.close lacks atomic expected_label support.",
                kind="upstream_rex_gap",
                tracking_issue="SYN-6592",
            )

    def require_webview(self, *, stage: str) -> None:
        if not self.webview_block_supported:
            raise RexLabRefused(
                UpstreamGapCode.IN_MUX_WEBVIEW_BLOCK_UNSUPPORTED.value,
                stage,
                "Installed Rex block_creator.list exposes no in-mux WebView/browser flavor.",
                kind="upstream_rex_gap",
                tracking_issue="SYN-6592",
                pressure_record="35c6e3a5-befd-47f0-bf0e-f259d1d5d14b",
            )


def audit_rex_capabilities(
    whoami: Mapping[str, Any],
    block_close_schema: Mapping[str, Any],
    creator_list: Mapping[str, Any],
) -> CapabilitySnapshot:
    props_raw = block_close_schema.get("input_schema", {}).get("properties", {})
    if not isinstance(props_raw, Mapping):
        raise TypeError("block.close input_schema.properties must be a mapping")
    close_props = tuple(sorted(str(key) for key in props_raw))
    atomic_close = "expected_label" in props_raw

    creators_raw = creator_list.get("creators", ())
    if not isinstance(creators_raw, list):
        raise TypeError("block_creator.list creators must be a list")
    flavors = tuple(
        sorted(
            {
                name
                for creator in creators_raw
                for flavor in creator.get("flavors", ())
                if isinstance((name := flavor.get("flavor")), str) and name
            }
        )
    )
    webview_supported = any("webview" in n.lower() or "browser" in n.lower() for n in flavors)
    gaps: list[dict[str, str]] = []
    if not atomic_close:
        gaps.append(
            {
                "code": UpstreamGapCode.CLOSE_CAPABILITY_UNSUPPORTED.value,
                "status": "upstream_gap_unsupported",
                "tracking_issue": "SYN-6592",
                "reference": "docs/engine-v2/05-visual-engine.md:51,108,137",
                "detail": "block.close schema has no atomic expected_label precondition.",
            }
        )
    gaps.append(dict(PHYSICAL_CMD_CLICK_GAP))
    if not webview_supported:
        gaps.append(
            {
                "code": UpstreamGapCode.IN_MUX_WEBVIEW_BLOCK_UNSUPPORTED.value,
                "status": "upstream_gap_unsupported",
                "tracking_issue": "SYN-6592",
                "pressure_record": "35c6e3a5-befd-47f0-bf0e-f259d1d5d14b",
                "detail": "block_creator.list exposes no in-multiplexer WebView/browser flavor.",
            }
        )
    return CapabilitySnapshot(
        rex_version=str(whoami["rex_version"]),
        api_revision=int(whoami["api_revision"]),
        instance_id=str(whoami["instance_id"]),
        atomic_compare_label_close_supported=atomic_close,
        webview_block_supported=webview_supported,
        block_close_properties=close_props,
        block_creator_flavors=flavors,
        upstream_gaps=tuple(gaps),
    )


def default_capability_snapshot(
    *,
    rex_version: str = "0.1.0-preview.25",
    api_revision: int = 24,
    instance_id: str = "unprobed-fail-closed",
) -> CapabilitySnapshot:
    return audit_rex_capabilities(
        {"rex_version": rex_version, "api_revision": api_revision, "instance_id": instance_id},
        {"input_schema": {"properties": {"block_id": {}, "session_id": {}}}},
        {"creators": [{"flavors": [{"flavor": "com.superlogical.terminal.shell"}]}]},
    )


def derive_idempotency_key(
    action: LabAction,
    session_id: str,
    block_id: str,
    coordinate: Coordinate,
    *,
    extra: Sequence[object] = (),
) -> str:
    raw = json.dumps(
        [
            REX_LAB_CONTRACT_SCHEMA,
            action.value,
            session_id,
            block_id,
            coordinate.run_id,
            coordinate.trial_id,
            coordinate.revision,
            *extra,
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    assert len(digest) == _DIGEST_HEX_CHARS
    return f"rexlab-{digest}"


@dataclass(frozen=True, slots=True)
class PaneRecord:
    pane_id: str
    role: str
    label: str
    status: PaneStatus
    coordinate: Coordinate
    idempotency_key: str
    block_id: str | None = None
    reason: str | None = None
    worker_id: str | None = None

    def __post_init__(self) -> None:
        validate_identifier(self.pane_id, "pane_id")
        validate_identifier(self.role, "role")
        validate_label(self.label, "label")
        validate_idempotency_key(self.idempotency_key)
        if self.block_id is not None:
            _scope(_DUMMY_SESSION, self.block_id)
        if self.reason is not None:
            validate_identifier(self.reason, "reason")
        if self.worker_id is not None:
            validate_identifier(self.worker_id, "worker_id")

    @property
    def osc7501(self) -> str:
        return pane_osc7501_marker(
            self.status, f"rexlab/{self.role}", title=self.label, permission=self.reason == "approval"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pane_id": self.pane_id,
            "role": self.role,
            "label": self.label,
            "status": self.status.value,
            "coordinate": self.coordinate.to_dict(),
            "idempotency_key": self.idempotency_key,
            "block_id": self.block_id,
            "reason": self.reason,
            "worker_id": self.worker_id,
            "osc8_uri": self.coordinate.uri,
            "osc7501": self.osc7501,
        }

    @classmethod
    def from_payload(cls, raw: object) -> PaneRecord:
        if not isinstance(raw, Mapping):
            raise RexLabRefused("corrupt_state", "state", "Pane record must be an object")
        allowed = frozenset(
            {"pane_id", "role", "label", "status", "coordinate", "idempotency_key", "block_id", "reason", "worker_id", "osc8_uri", "osc7501"}
        )
        deny_unknown_fields(raw, allowed, stage="state")
        try:
            pstatus = PaneStatus(raw.get("status"))
        except ValueError as exc:
            raise RexLabRefused("corrupt_state", "state", "Invalid pane status") from exc
        block_id = raw.get("block_id")
        if block_id is not None and not isinstance(block_id, str):
            raise RexLabRefused("corrupt_state", "state", "Invalid pane block_id")
        return cls(
            pane_id=validate_identifier(raw.get("pane_id"), "pane_id", stage="state"),
            role=validate_identifier(raw.get("role"), "role", stage="state"),
            label=validate_label(raw.get("label"), "label", stage="state"),
            status=pstatus,
            coordinate=Coordinate.from_payload(raw.get("coordinate"), stage="state"),
            idempotency_key=validate_idempotency_key(raw.get("idempotency_key"), stage="state"),
            block_id=block_id,
            reason=raw.get("reason"),
            worker_id=raw.get("worker_id"),
        )


@dataclass(frozen=True, slots=True)
class FollowState:
    enabled: bool
    mode: str
    coordinate: Coordinate
    step_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise RexLabRefused("invalid_follow", "follow", "follow.enabled must be boolean")
        if self.mode not in _FOLLOW_MODES:
            raise RexLabRefused("invalid_follow_mode", "follow", f"Unsupported mode {self.mode!r}")
        if self.step_id is not None:
            validate_identifier(self.step_id, "step_id", stage="follow")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "coordinate": self.coordinate.to_dict(),
            "step_id": self.step_id,
            "osc8_uri": self.coordinate.uri,
            "osc7501": osc7501_status(
                "working" if self.enabled else "idle",
                "rexlab/follow",
                title=f"Follow · {self.coordinate.trial_id}",
            ),
        }

    @classmethod
    def from_payload(cls, raw: object) -> FollowState:
        if not isinstance(raw, Mapping):
            raise RexLabRefused("corrupt_state", "state", "follow must be an object")
        deny_unknown_fields(
            raw, frozenset({"enabled", "mode", "coordinate", "step_id", "osc8_uri", "osc7501"}), stage="state"
        )
        return cls(
            enabled=raw.get("enabled"),
            mode=str(raw.get("mode", "")),
            coordinate=Coordinate.from_payload(raw.get("coordinate"), stage="state"),
            step_id=raw.get("step_id"),
        )


@dataclass(frozen=True, slots=True)
class ArrangementPreset:
    workflow_id: str
    run_kind: RunKind
    width_cols: int
    actions: tuple[str, ...]

    def __post_init__(self) -> None:
        validate_identifier(self.workflow_id, "workflow_id", stage="arrangement")
        validate_width(self.width_cols, stage="arrangement")
        if not self.actions:
            raise RexLabRefused("invalid_arrangement", "arrangement", "actions cannot be empty")
        for action in self.actions:
            if action not in LAB_BRIDGE_ACTIONS:
                raise RexLabRefused("invalid_arrangement_action", "arrangement", f"Unsupported action {action!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "run_kind": self.run_kind.value,
            "width_cols": self.width_cols,
            "actions": list(self.actions),
        }

    @classmethod
    def from_payload(cls, raw: object) -> ArrangementPreset:
        if not isinstance(raw, Mapping):
            raise RexLabRefused("corrupt_state", "state", "Arrangement must be an object")
        deny_unknown_fields(raw, frozenset({"workflow_id", "run_kind", "width_cols", "actions"}), stage="state")
        try:
            kind = RunKind(raw.get("run_kind"))
        except ValueError as exc:
            raise RexLabRefused("corrupt_state", "state", "Invalid arrangement run_kind") from exc
        actions_raw = raw.get("actions")
        if not isinstance(actions_raw, list) or not all(isinstance(a, str) for a in actions_raw):
            raise RexLabRefused("corrupt_state", "state", "Arrangement actions must be strings")
        return cls(
            workflow_id=validate_identifier(raw.get("workflow_id"), "workflow_id", stage="state"),
            run_kind=kind,
            width_cols=validate_width(raw.get("width_cols"), stage="state"),
            actions=tuple(actions_raw),
        )


@dataclass(frozen=True, slots=True)
class LabState:
    active: Coordinate
    run_kind: RunKind = RunKind.RESEARCH
    width_cols: int = 96
    pinned: Coordinate | None = None
    follow: FollowState | None = None
    panes: tuple[PaneRecord, ...] = ()
    receipts: Mapping[str, Mapping[str, Any]] = ()  # type: ignore[assignment]
    arrangements: tuple[ArrangementPreset, ...] = ()
    generation: int = 1

    def __post_init__(self) -> None:
        validate_width(self.width_cols, stage="state")
        if type(self.generation) is not int or self.generation < 1:
            raise RexLabRefused("corrupt_state", "state", "generation must be >= 1")
        if not isinstance(self.receipts, Mapping):
            object.__setattr__(self, "receipts", {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REX_LAB_STATE_SCHEMA,
            "generation": self.generation,
            "run_kind": self.run_kind.value,
            "width_cols": self.width_cols,
            "active": self.active.to_dict(),
            "pinned": self.pinned.to_dict() if self.pinned is not None else None,
            "follow": self.follow.to_dict() if self.follow is not None else None,
            "panes": [pane.to_dict() for pane in self.panes],
            "receipts": {key: dict(val) for key, val in self.receipts.items()},
            "arrangements": [item.to_dict() for item in self.arrangements],
        }

    @classmethod
    def from_payload(cls, raw: object) -> LabState:
        if not isinstance(raw, Mapping):
            raise RexLabRefused("corrupt_state", "state", "State payload must be an object")
        allowed = frozenset(
            {"schema", "generation", "run_kind", "width_cols", "active", "pinned", "follow", "panes", "receipts", "arrangements"}
        )
        deny_unknown_fields(raw, allowed, stage="state")
        if raw.get("schema") != REX_LAB_STATE_SCHEMA:
            raise RexLabRefused("state_schema_mismatch", "state", "Unexpected lab state schema")
        try:
            kind = RunKind(raw.get("run_kind"))
        except ValueError as exc:
            raise RexLabRefused("corrupt_state", "state", "Invalid run_kind in state") from exc
        panes_raw, receipts_raw, arr_raw = raw.get("panes"), raw.get("receipts"), raw.get("arrangements")
        if not isinstance(panes_raw, list) or not isinstance(receipts_raw, Mapping) or not isinstance(arr_raw, list):
            raise RexLabRefused("corrupt_state", "state", "Malformed state collection field")
        pinned_raw, follow_raw = raw.get("pinned"), raw.get("follow")
        return cls(
            active=Coordinate.from_payload(raw.get("active"), stage="state"),
            run_kind=kind,
            width_cols=validate_width(raw.get("width_cols"), stage="state"),
            pinned=Coordinate.from_payload(pinned_raw, stage="state") if pinned_raw is not None else None,
            follow=FollowState.from_payload(follow_raw) if follow_raw is not None else None,
            panes=tuple(PaneRecord.from_payload(row) for row in panes_raw),
            receipts={str(k): dict(v) for k, v in receipts_raw.items() if isinstance(v, Mapping)},
            arrangements=tuple(ArrangementPreset.from_payload(row) for row in arr_raw),
            generation=raw.get("generation"),
        )
