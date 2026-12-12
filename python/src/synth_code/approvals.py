"""First-class owner approvals for model file writes.

Every pending write is an approval card rebuilt from journal state; approving
re-reads the proposal and refuses when the digest differs from the one shown.
There is no auto-approve: each card needs an explicit owner decision.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
from hashlib import sha256
from pathlib import Path

from . import ui_trace
from .approval_errors import ApprovalFailed, DELIVERY_UNCERTAIN_LEAD, DecisionStage, DeliveryState
from .approval_marks import CardFault, has_hidden, visible
from .cells import cell_width, fit_cells, sanitize_text, wrap_cells
from .client import Rejected
from .edition import BUILD_EDITION, auto_approve_available
from .limits import LIMITS
from .redact import redact
from .wire import IDENTIFIER_MAX, WireError, WireFault, ident, opt_text

PREVIEW_LINES = LIMITS.approval_preview_lines
EVALUATOR_TIMEOUT_SECONDS = LIMITS.workspace_evaluator_timeout_seconds
DECISIONS_MAX = LIMITS.approval_decisions_shown
OWNER = "local owner"
YOLO_ACTOR = "yolo policy"
CARD_TITLE = "Approval required"
APPROVED_AWAITING_APPLY_TITLE = "Approved · awaiting apply"
DELIVERY_UNCERTAIN_TITLE = DELIVERY_UNCERTAIN_LEAD
_GLYPH_MOUNT = "glyph_mount"
_HILLCLIMB_LAUNCH = "hillclimb_launch"
_WORKSPACE_EVALUATE = "workspace_evaluate"
_WORKSPACE_COMPARE = "workspace_compare"
_ENABLE_PACK = "enable_pack"
_SCRIPT_LAUNCH = "script_launch"  # lane:scriptlaunch SYN-6629
_COMMAND_RUN = "command_run"  # SYN-6712: a flat card (src/command_run.rs CommandCard), not research arguments
COMMAND_RUN_LABEL = "run command"
_RESEARCH_APPROVALS = {
    _HILLCLIMB_LAUNCH: "paid spend",
    _GLYPH_MOUNT: "mount panel",
    _WORKSPACE_EVALUATE: "evaluate policy",
    _WORKSPACE_COMPARE: "compare local policies",
    _ENABLE_PACK: "enable pack",
    _SCRIPT_LAUNCH: "run script",
}
# The files a workspace evaluation pins, in the order the card lists them (src/approval_summary.rs).
_EVALUATE_INPUTS = (("policy.py", "policy_sha256"), ("evaluate.py", "evaluator_sha256"), ("task.json", "task_sha256"))
_GLYPH_MOUNT_INPUTS = (("view spec", "view_spec_sha256"), ("request", "request_sha256"))
# Synthetic temp filenames the runtime writes for non-file proposals; transcripts show the action.
_SYNTHETIC_TARGETS = {
    "glyph-mount": "Mount Glyph panel",
    "workspace-evaluate": "Evaluate policy",
    "hillclimb-launch": "Hillclimb launch",
    "mcp-call": "MCP write",
    "agent-profile": "Agent profile change",
    "monitor-probe": "Monitor probe",
    "script-launch": "Script launch",
    "command-run": "Command run",
}
_SYNTHETIC_TARGET_RE = re.compile(
    r"^(glyph-mount|workspace-evaluate|hillclimb-launch|mcp-call|agent-profile|monitor-probe|script-launch|command-run)-[0-9a-f]{16,64}\.json$"
)
# Hex digits of a pinned SHA-256 the preview shows; `v details` shows the whole value.
HASH_SHOWN = LIMITS.approval_hash_chars_shown
# Card keys, always on the card (SYN-6441 / SYN-6358): what `v` does next is in its label.
KEYS = "a approve · d deny"
# Pre-dispatch approved card: owner already approved; native deny remains valid before dispatch.
APPLY_KEYS = "a apply · d deny"
# SYN-6659: approve and keep approving for the rest of this runtime process. `t` names the
# card's tool; `!` approves every later card and says so. Neither sits next to `a` or `d`.
GRANT_ALL_LABEL = "session auto-approve-dangerously"
FAULT_KEYS = "d deny · approve disabled"
VIEW_DETAILS = "v details"
VIEW_NEXT = "v next page"
VIEW_BACK = "v back to summary"
_VIEW_SHORT = {VIEW_DETAILS: "v details", VIEW_NEXT: "v next", VIEW_BACK: "v back"}
# An approval-gated agent profile change (src/agent_tools/profile.rs `ProfileProposal`).
_AGENT_PROFILE = "agent_profile"
AGENT_PROFILE_LABEL = "Agent profile change"
AGENT_PROFILE_EFFECT = "Approving applies at the agent's next turn"
# An approval-gated probe monitor (src/monitors/probe.rs `ProbeProposal`).
_MONITOR_PROBE = "monitor_probe"
MONITOR_PROBE_LABEL = "Monitor probe"
MONITOR_PROBE_EFFECT = "Approving stores the monitor; probes are not run yet"
# An approval-gated MCP write (src/mcp_bridge.rs `WriteBody`, src/approval_summary.rs `McpCall`).
_MCP_CALL = "mcp_call"
MCP_CALL_LABEL = "MCP write"
# An approval-gated external file read/count (src/tool_registry.rs `ExternalReadBody`).
_READ_EXTERNAL = "read_external"
READ_EXTERNAL_LABEL = "read outside workspace"
# A file replace (src/files.rs `Action::Replace`): its preview leads with the changed lines.
_REPLACE = "replace"
# The row that stands for unchanged lines the preview leaves out (`v details` shows them).
UNCHANGED_MARK = "… +{count} more lines unchanged"
# A docstring/comment-only hunk ranked below the code hunks names where it sits in the file.
DOC_HUNK_MARK = "… docstring/comment only · line {line}"
# A code hunk shown right after another code hunk that is not its file neighbour.
CODE_HUNK_MARK = "… line {line}"
# A changed line past the tray width: `…` where the unchanged middle is cut, `↳` on a wrapped row.
CUT_MARK = "…"
WRAP_MARK = "↳"
# Cells of a long changed line's head kept before the cut, so the row still names its statement.
CHANGE_HEAD_CELLS = LIMITS.approval_change_head_cells
NO_CHANGE = "no change from the current file"
_DECISION_KINDS = {"effect.approved": "Approved", "effect.denied": "Denied"}
# `effect.denied` with `cancelled_by` (src/effect_delivery/store.rs) is the engine
# withdrawing a parked edit because its turn was cancelled, not a denial: say so.
CANCELLED_VERDICT = "Cancelled"
TURN_CANCELLED = "turn cancelled"
_LEGACY_KINDS = {
    "approval.requested": "Approval requested",
    "approval.resolved": "Approval resolved",
    "approval.closed": "Approval closed",
}

class OwnerDecision(Enum):
    """Owner's durable authorization decision, separate from delivery progress."""

    PROPOSED = "proposed"
    APPROVED = "approved"
    DENIED = "denied"


class DeliveryPhase(Enum):
    """Effect delivery progress projected independently of `OwnerDecision`."""

    AWAITING_DECISION = "awaiting_decision"
    AWAITING_APPLY = "awaiting_apply"
    DISPATCHING = "dispatching"
    IN_DOUBT = "in_doubt"
    SUCCEEDED = "succeeded"
    REFUSED = "refused"
    DENIED = "denied"


_PHASE_DECISION = {
    "proposed": OwnerDecision.PROPOSED,
    "approved": OwnerDecision.APPROVED,
    "claimed": OwnerDecision.APPROVED,
    "dispatching": OwnerDecision.APPROVED,
    "in_doubt": OwnerDecision.APPROVED,
    "succeeded": OwnerDecision.APPROVED,
    "refused": OwnerDecision.APPROVED,
    "denied": OwnerDecision.DENIED,
}
_PHASE_DELIVERY = {
    "proposed": DeliveryPhase.AWAITING_DECISION,
    "approved": DeliveryPhase.AWAITING_APPLY,
    "claimed": DeliveryPhase.AWAITING_APPLY,
    "dispatching": DeliveryPhase.DISPATCHING,
    "in_doubt": DeliveryPhase.IN_DOUBT,
    "succeeded": DeliveryPhase.SUCCEEDED,
    "refused": DeliveryPhase.REFUSED,
    "denied": DeliveryPhase.DENIED,
}
# Every phase the engine records (crates/engine-core/src/lifecycle/delivery.rs EffectPhase).
_DECIDABLE_PHASES = frozenset({"proposed", "approved"})
_UNCERTAIN_PHASES = frozenset({"dispatching", "in_doubt"})
_QUEUED_PHASES = _DECIDABLE_PHASES | {"claimed"} | _UNCERTAIN_PHASES
_KNOWN_PHASES = _QUEUED_PHASES | {"denied", "succeeded", "refused"}
_OUTCOME_STATES = {
    "complete": DeliveryState.SUCCEEDED.value,
    "unknown": DeliveryState.DELIVERY_UNCERTAIN.value,
    "approved": DeliveryState.APPROVED.value,
    "denied": DeliveryState.DENIED.value,
}


def _opt_nonempty(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _opt_nonneg_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
CONTROL_FLAG = "contains control characters"
# Named placeholders for preview fields of the wrong wire type: never `str()` a non-string.
UNREADABLE_NAME = "(unreadable file name)"
UNREADABLE_PHASE = "(unreadable phase)"


_FILE_ACTIONS = ("create", "replace")
_PLACEHOLDER_TOOL = "file"  # Older daemons sent `file` for every pending effect: no label.


@dataclass(frozen=True, slots=True)
class PendingEffect:
    """One `owner_view.pending_effects` entry, read through the typed wire readers.

    A bad `effect_id` makes the whole view unreadable (there is no id to decide on); a bad
    `tool`, `action` or `turn` keeps the card and marks it `CardFault.MALFORMED_SOURCE`.
    """

    effect: str
    tool: str | None
    action: str | None
    turn: str | None
    fault: CardFault | None
    operation: str | None = None


def _pending_entry(entry: object, at: str) -> PendingEffect:
    if isinstance(entry, str):  # legacy bare id
        return PendingEffect(ident({"effect_id": entry}, "effect_id", at), None, None, None, None)
    if not isinstance(entry, Mapping):
        raise WireError(WireFault.WRONG_TYPE, at)
    effect = ident(entry, "effect_id", f"{at}.effect_id")
    try:
        tool = opt_text(entry, "tool", f"{at}.tool")
        action = opt_text(entry, "action", f"{at}.action")
        turn = opt_text(entry, "turn", f"{at}.turn")
    except WireError:
        return PendingEffect(effect, None, None, None, CardFault.MALFORMED_SOURCE)
    operation = _opt_nonempty(entry.get("op_id")) or _opt_nonempty(entry.get("operation")) or _opt_nonempty(entry.get("operation_id"))
    return PendingEffect(
        effect,
        None if tool == _PLACEHOLDER_TOOL else tool,
        action
        if action in (
            *_FILE_ACTIONS, *_RESEARCH_APPROVALS, _AGENT_PROFILE, _MONITOR_PROBE,
            _MCP_CALL, _READ_EXTERNAL, _COMMAND_RUN,
        )
        else None,
        turn,
        None,
        operation,
    )


def read_pending(view: Mapping[str, object]) -> list[PendingEffect]:
    """Decode `owner_view.pending_effects`; raise `WireError` naming the bad path."""
    entries = view.get("pending_effects")
    if not isinstance(entries, list):
        fault = WireFault.MISSING if entries is None else WireFault.WRONG_TYPE
        raise WireError(fault, "pending_effects")
    return [_pending_entry(entry, f"pending_effects.{index}") for index, entry in enumerate(entries)]


def pending_ids(view: dict) -> list[str]:
    """Effect ids from `owner_view.pending_effects`, entries or legacy bare ids."""
    return [pending.effect for pending in read_pending(view)]


def pending_tools(view: dict) -> dict[str, str]:
    """Daemon tool labels by effect id; older daemons sent the placeholder `file`."""
    return {p.effect: p.tool for p in read_pending(view) if p.tool is not None}


def pending_actions(view: dict) -> dict[str, str]:
    """Daemon file actions (`create`/`replace`) by effect id, from `file_actions`.

    This is authoritative: a model `replace_file` has a `before_content` only while the
    workspace file still matches its pinned revision, so its absence must not read as create.
    """
    return {p.effect: p.action for p in read_pending(view) if p.action is not None}


class ApprovalKey(Enum):
    APPROVE = "a"
    DENY = "d"
    VIEW = "v"
    GRANT_TOOL = "t"
    GRANT_ALL = "!"


class ApprovalScope(Enum):
    """What one approval also allows for the rest of this runtime process (SYN-6659)."""

    ONCE = "once"
    TOOL = "tool"
    ALL = "all"


_KEY_SCOPE = {ApprovalKey.GRANT_TOOL: ApprovalScope.TOOL, ApprovalKey.GRANT_ALL: ApprovalScope.ALL}


def grant_keys(tool: str | None) -> tuple[str, ...]:
    """The card's grant keys, widest first, or none where this edition has no auto-approve."""
    if not auto_approve_available(BUILD_EDITION):
        return ()
    tool = tool or "this tool"
    return (f"t auto-approve {tool} · ! {GRANT_ALL_LABEL}", f"t auto {tool} · ! auto all")


class ApprovalStale(ValueError):
    """The proposal changed after the owner saw it; the new card must be re-shown."""

    code = "approval_stale"

    def __init__(self, card: ApprovalCard, shown: str):
        super().__init__(
            f"Edit {card.effect} changed since it was shown "
            f"(shown {shown[:12]}, now {card.digest[:12]}); review it again"
        )
        self.card = card
        self.shown = shown


class DigestRequired(ValueError):
    """`/approve` without a digest would decide content the owner may never have seen."""

    code = "approval_digest_required"

    def __init__(self, effect: str | None, verb: str = "approve"):
        target = effect or "EFFECT"
        super().__init__(
            f"Digest required · /{verb} {target} DIGEST · the digest is on the card and in /approvals"
        )
        self.effect = effect


class ApprovalsUnavailable(RuntimeError):
    """The daemon could not serve the approval queue; other surfaces keep working."""

    code = "approvals_unavailable"

    def __init__(self, cause: BaseException):
        super().__init__(f"Approvals unavailable · {type(cause).__name__}: {cause}")
        self.cause = cause


@dataclass(frozen=True, slots=True)
class ApprovalCard:
    effect: str
    path: str
    digest: str
    phase: str
    content: str
    before: str | None
    source_tool: str | None = None
    source_action: str | None = None
    source_turn: str | None = None
    fault: CardFault | None = None
    panel_name: str | None = None
    restore_sha256: str | None = None
    operation: str | None = None
    cursor: int | None = None

    @classmethod
    def from_preview(
        cls,
        effect: str,
        data: dict,
        source_tool: str | None = None,
        source_action: str | None = None,
        source_turn: str | None = None,
        source_fault: CardFault | None = None,
        source_operation: str | None = None,
    ) -> ApprovalCard:
        """Validate DATA; anything malformed becomes a typed `fault`, never a crash or a drop."""
        name, phase, digest = data["name"], data["phase"], data["digest"]
        content, before = data["content"], data["before_content"]
        fault = source_fault
        if not isinstance(before, (str, type(None))):
            before, fault = None, CardFault.MALFORMED_BEFORE
        if not isinstance(content, str):
            content, fault = "", CardFault.MALFORMED_CONTENT
        if not isinstance(digest, str) or not digest:
            digest, fault = "", CardFault.MALFORMED_DIGEST
        if not isinstance(name, str):
            name, fault = UNREADABLE_NAME, CardFault.MALFORMED_NAME
        if source_action == _AGENT_PROFILE and isinstance(content, str) and profile_diff(content) is None:
            fault = CardFault.MALFORMED_PROFILE_DIFF
        if source_action == _MONITOR_PROBE and isinstance(content, str) and monitor_probe(content) is None:
            fault = CardFault.MALFORMED_MONITOR_PROBE
        if not isinstance(phase, str):
            phase, fault = UNREADABLE_PHASE, CardFault.UNKNOWN_PHASE
        elif phase not in _KNOWN_PHASES:
            phase, fault = visible(phase[:IDENTIFIER_MAX]), CardFault.UNKNOWN_PHASE
        restore = data.get("restore_sha256")
        if not isinstance(restore, str) or restore != sha256(content.encode()).hexdigest():
            restore = None
        operation = (
            _opt_nonempty(data.get("op_id"))
            or _opt_nonempty(data.get("operation"))
            or _opt_nonempty(data.get("operation_id"))
            or source_operation
        )
        cursor = _opt_nonneg_int(data.get("cursor"))
        return cls(
            effect=effect,
            path=name,
            digest=digest,
            phase=phase,
            content=content,
            before=before,
            source_tool=source_tool,
            source_action=source_action,
            source_turn=source_turn,
            fault=fault,
            restore_sha256=restore,
            operation=operation,
            cursor=cursor,
        )

    @property
    def owner_decision(self) -> OwnerDecision | None:
        return _PHASE_DECISION.get(self.phase)

    @property
    def delivery_phase(self) -> DeliveryPhase | None:
        return _PHASE_DELIVERY.get(self.phase)

    @property
    def heading(self) -> str:
        if self.fault is None:
            if self.delivery_phase is DeliveryPhase.AWAITING_APPLY:
                return APPROVED_AWAITING_APPLY_TITLE
            if self.delivery_phase in (DeliveryPhase.DISPATCHING, DeliveryPhase.IN_DOUBT):
                return DELIVERY_UNCERTAIN_TITLE
        return CARD_TITLE

    @property
    def engine_delivered_read(self) -> bool:
        """The engine approves a confined read in the proposal transaction.

        Check the source as well as its body. A file edit can contain identical JSON.
        """
        return (
            self.fault is None
            and self.source_action == _COMMAND_RUN
            and self.source_tool == _COMMAND_RUN
            and self.owner_decision is OwnerDecision.APPROVED
            and read_only_command(self.content)
        )

    @property
    def queued(self) -> bool:
        """An approved read needs no owner action while the worker claims it."""
        if self.engine_delivered_read:
            return False
        return self.fault is not None or self.phase in _QUEUED_PHASES

    @property
    def creates(self) -> bool:
        if self.source_action:
            return self.source_action == "create"
        return self.before is None

    @property
    def tool(self) -> str:
        if self.source_tool:
            return self.source_tool
        return "create_file" if self.creates else "replace_file"

    @property
    def action_label(self) -> str:
        if self.source_action == _AGENT_PROFILE:
            return AGENT_PROFILE_LABEL
        if self.source_action == _MONITOR_PROBE:
            return MONITOR_PROBE_LABEL
        if self.source_action == _MCP_CALL:
            return MCP_CALL_LABEL
        if self.source_action == _READ_EXTERNAL:
            return READ_EXTERNAL_LABEL
        if self.source_action == _COMMAND_RUN:
            return COMMAND_RUN_LABEL
        if self.source_action in _RESEARCH_APPROVALS:
            return _RESEARCH_APPROVALS[self.source_action]
        if self.restore_sha256 is not None:
            return "restore revision"
        return "create" if self.creates else "replace"

    @property
    def size(self) -> str:
        after = len(self.content.encode())
        if self.before is None:
            return f"{after} B"
        return f"{len(self.before.encode())}→{after} B"

    @property
    def hidden(self) -> bool:
        """The proposal holds characters a terminal would not print (shown as marks)."""
        return has_hidden(self.content) or has_hidden(self.before or "")

    def body(self) -> list[str]:
        """The complete preview, split on `\\n` only, every control character visible."""
        if self.fault is not None:
            return [f"Unrecognised proposal · {self.fault.value} · phase {self.phase}",
                    "Approve is disabled; deny it or inspect it with /approvals."]
        if self.source_action == _AGENT_PROFILE:
            rows = profile_diff(self.content) or []
            return [AGENT_PROFILE_EFFECT, *(row.line() for row in rows)]
        if self.source_action == _MONITOR_PROBE:
            probe = monitor_probe(self.content)
            return [MONITOR_PROBE_EFFECT, *(probe.lines() if probe else [])]
        if self.source_action == _READ_EXTERNAL:
            return read_external_lines(self.content)
        if self.before is None:
            proposed = [visible(line) for line in self.content.split("\n")]
            if self.source_action == _REPLACE:
                return ["Original revision unavailable", *proposed]
            return proposed
        if self.before == self.content:
            return ["No changes to the original revision"]
        return [
            visible(line)
            for line in difflib.unified_diff(
                self.before.split("\n"),
                self.content.split("\n"),
                fromfile=f"{self.path} (before)",
                tofile=f"{self.path} (proposed)",
                lineterm="",
            )
        ]

    def argument(self, key: str) -> str | None:
        if self.source_action not in _RESEARCH_APPROVALS:
            return None
        try:
            intent = json.loads(self.content)
        except json.JSONDecodeError:
            return None  # Older previews may only have a file body.
        arguments = intent.get("arguments") if isinstance(intent, dict) else None
        value = arguments.get(key) if isinstance(arguments, dict) else None
        return value if isinstance(value, str) else None

    @property
    def probe(self) -> MonitorProbeProposal | None:
        """A well-formed probe monitor card's proposal; None for every other card."""
        if self.fault is not None or self.source_action != _MONITOR_PROBE:
            return None
        return monitor_probe(self.content)

    @property
    def probe_command(self) -> str | None:
        """A probe monitor card's command, shown bounded and redacted (SYN-6696); else None."""
        return shown_command(probe.command) if (probe := self.probe) is not None else None

    @property
    def summary(self) -> str:
        """The one plain-language line the card shows first (SYN-6441).

        A `workspace_evaluate` card reads the runtime's typed `summary` (digest-bound); a
        proposal from an older runtime without it still gets a line from what is known. Every
        other card's line is what it changes: the file (or panel) and its size.
        """
        flag = f" · {CONTROL_FLAG}" if self.hidden else ""
        if self.fault is None and self.source_action == _WORKSPACE_EVALUATE:
            return evaluate_summary(self.content) + flag
        if self.fault is None and self.source_action == _WORKSPACE_COMPARE:
            return "Compare local policies on development and holdout" + flag
        if self.fault is None and self.source_action == _HILLCLIMB_LAUNCH:
            return launch_summary(self.content) + flag
        if self.fault is None and self.source_action == _GLYPH_MOUNT:
            return glyph_mount_summary(self.panel_name) + flag
        if self.fault is None and self.source_action == _ENABLE_PACK:
            return enable_pack_summary(self.content) + flag
        if self.fault is None and self.source_action == _SCRIPT_LAUNCH:
            return script_launch_summary(self.content) + flag
        if self.fault is None and self.source_action == _MCP_CALL:
            return mcp_call_summary(self.content) + flag
        if self.fault is None and self.source_action == _COMMAND_RUN:
            return command_run_summary(self.content) + flag
        if self.fault is None and self.source_action == _READ_EXTERNAL:
            return read_external_summary(self.content) + flag
        if (probe := self.probe_command) is not None:
            return f"{MONITOR_PROBE_LABEL} · $ {probe}{flag}"
        if self.fault is None and self.restore_sha256 is not None:
            return f"{visible(self.path)} · sha256 {self.restore_sha256[:HASH_SHOWN]}…{flag}"
        return f"{visible(self.panel_name or self.path)} · {self.size}{flag}"

    def preview_hunks(self, width: int | None = None) -> list[ChangeHunk] | None:
        """A replace's ranked change hunks (see `change_hunks`); None for every other card."""
        if self.fault is None and self.before is not None and self.source_action in (None, _REPLACE):
            return change_hunks(self.before, self.content, width, python=self.path.endswith(".py"))
        return None

    def preview_body(self, width: int | None = None) -> list[str]:
        """The preview: concise human summary and shortened hashes; `body()` has the full payload.

        WIDTH, when given, is the card's row width: a replace's changed lines are cut and
        wrapped to it so every changed token shows (`change_preview`)."""
        if self.fault is None and self.source_action == _WORKSPACE_EVALUATE:
            pinned = [(name, self.argument(field)) for name, field in _EVALUATE_INPUTS]
            if all(digest is not None for _, digest in pinned):
                return [visible(f"{name} · sha256 {digest[:HASH_SHOWN]}…") for name, digest in pinned]
        if self.fault is None and self.source_action == _WORKSPACE_COMPARE:
            try:
                scope = json.loads(self.content)["arguments"]
                limits = ("development_pairs", "heldout_pairs", "max_trials", "max_wall_seconds")
                if scope["max_cost_usd_micros"] == 0 and all(type(scope[key]) is int for key in limits):
                    return [
                        f"Development {scope['development_pairs']} pairs · holdout {scope['heldout_pairs']} pairs",
                        f"Max {scope['max_trials']} trials · {scope['max_wall_seconds']} s · $0",
                        *[visible(f"{label} · sha256 {digest[:HASH_SHOWN]}…") for label, key in (
                            ("Baseline", "baseline_sha256"), ("Candidate", "candidate_sha256"),
                            ("Evaluator", "evaluator_sha256"),
                        ) if (digest := self.argument(key)) is not None],
                    ]
            except (json.JSONDecodeError, KeyError, TypeError):
                pass
        if (
            self.fault is None
            and self.source_action == _GLYPH_MOUNT
            and (lines := _glyph_mount_preview(self.content, self.panel_name)) is not None
        ):
            return lines
        if (
            self.fault is None
            and self.source_action == _HILLCLIMB_LAUNCH
            and (lines := _hillclimb_launch_preview(self.content, self.spend_cap)) is not None
        ):
            return lines
        if (
            self.fault is None
            and self.source_action == _MCP_CALL
            and (lines := _mcp_call_preview(self.content)) is not None
        ):
            return lines
        if (
            self.fault is None
            and self.source_action == _SCRIPT_LAUNCH
            and (lines := script_launch_preview(self.content)) is not None
        ):
            return lines
        if (
            self.fault is None
            and self.source_action == _COMMAND_RUN
            and (lines := command_run_preview(self.content)) is not None
        ):
            return lines
        if self.fault is None and self.source_action == _ENABLE_PACK:
            pack = self.argument("pack")
            if pack is not None:
                return [
                    visible(f"pack · {pack}"),
                    "action · enable bundled pack and materialize isolated environment",
                ]
        if self.fault is None and self.before is not None and self.source_action in (None, _REPLACE):
            return change_preview(self.before, self.content, width, python=self.path.endswith(".py"))
        return self.body()

    @property
    def spend_cap(self) -> str | None:
        if self.source_action != _HILLCLIMB_LAUNCH:
            return None
        amount = self.argument("cost_usd_max")
        if (
            amount is not None
            and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", amount)
            and Decimal(amount) > 0
        ):
            return f"Max ${amount}"
        return "Max charge unavailable"


@dataclass(frozen=True, slots=True)
class ProfileDiffRow:
    """One `diff` row of an agent profile proposal: entry · field · before → after."""

    entry: str
    field: str
    before: object
    after: object

    @staticmethod
    def _value(value: object) -> str:
        return "(none)" if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    def line(self) -> str:
        return visible(f"{self.entry} · {self.field} · {self._value(self.before)} → {self._value(self.after)}")


def profile_diff(content: str) -> list[ProfileDiffRow] | None:
    """Decode the proposal body's `diff`; `None` when it is not the shape the runtime writes."""
    try:
        proposal = json.loads(content)
    except json.JSONDecodeError:
        return None
    rows = proposal.get("diff") if isinstance(proposal, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    decoded = []
    for row in rows:
        if not (isinstance(row, dict) and set(row) == {"entry", "field", "before", "after"}):
            return None
        if not (isinstance(row["entry"], str) and isinstance(row["field"], str)):
            return None
        decoded.append(ProfileDiffRow(row["entry"], row["field"], row["before"], row["after"]))
    return decoded


@dataclass(frozen=True, slots=True)
class MonitorProbeProposal:
    """The fields of a probe monitor proposal the card shows: who, which monitor, what runs."""

    op: str
    owner: str
    monitor: str
    command: str
    condition: str
    script_path: str | None = None
    script_siblings: str | None = None

    def shown(self) -> dict:
        """The `probe` object of `approvals --json` (SYN-6696): the command redacted and bounded."""
        return {
            "op": self.op, "owner": self.owner, "monitor": self.monitor,
            "command": shown_command(self.command), "condition": self.condition,
            "script_path": visible(self.script_path) if self.script_path is not None else None,
            **({"script_siblings": visible(self.script_siblings)} if self.script_siblings is not None else {}),
        }

    def lines(self) -> list[str]:
        lines = [
            visible(f"{self.op} · {self.owner} · {self.monitor} · when {self.condition}"),
            visible(f"$ {self.command}"),
        ]
        if self.script_siblings is not None:
            lines.append(visible(self.script_siblings))
        return lines


_PROBE_OPS = frozenset({"create", "update"})


def monitor_probe(content: str) -> MonitorProbeProposal | None:
    """Decode a probe proposal body; `None` when it is not the shape the runtime writes."""
    try:
        proposal = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(proposal, dict):
        return None
    spec = proposal.get("spec")
    condition = spec.get("condition") if isinstance(spec, dict) else None
    kind = condition.get("type") if isinstance(condition, dict) else None
    fields = [proposal.get(name) for name in ("op", "owner", "id", "command")]
    if not all(isinstance(value, str) and value for value in (*fields, kind)) or fields[0] not in _PROBE_OPS:
        return None
    op, owner, monitor, command = fields
    script_path = proposal.get("script_path")
    script_path = script_path if isinstance(script_path, str) and script_path else None
    script_siblings = proposal.get("script_siblings")
    if script_siblings is not None and (
        script_path is None or not isinstance(script_siblings, str) or not script_siblings.strip()
    ):
        return None
    return MonitorProbeProposal(op, owner, monitor, command, kind, script_path, script_siblings)


def shown_command(command: str) -> str:
    """COMMAND as a card shows it: secrets redacted, whitespace runs joined into one space,
    non-printables marked, and bounded with an ellipsis."""
    redacted, _ = redact(command)
    joined = " ".join(redacted.split())
    if len(joined) > LIMITS.approval_probe_command_chars_max:
        joined = joined[: LIMITS.approval_probe_command_chars_max - 1] + "…"
    return visible(joined)


def _glyph_panel_name_valid(name: object) -> bool:
    """A locked spec's panel name the card may show: a non-empty string within the cap."""
    return isinstance(name, str) and 0 < len(name) <= LIMITS.approval_glyph_panel_name_chars_max


def effect_target_label(target: str | None) -> str | None:
    """Replace internal pack-call temp filenames with concise action labels; keep real paths."""
    if not isinstance(target, str):
        return target
    if (match := _SYNTHETIC_TARGET_RE.match(target)) is not None:
        return _SYNTHETIC_TARGETS[match.group(1)]
    return target


def glyph_mount_summary(panel_name: str | None) -> str:
    """Plain-language summary for a `glyph_mount` card without internal JSON byte counts."""
    if panel_name:
        return f"{visible(panel_name)} · Mount Glyph panel"
    return "Mount Glyph panel"


def _json_dict(content: str) -> dict | None:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _glyph_mount_preview(content: str, panel_name: str | None) -> list[str] | None:
    body = _json_dict(content)
    if body is None:
        return None
    pack = body.get("pack") if isinstance(body.get("pack"), str) else "glyph"
    verb = body.get("verb") if isinstance(body.get("verb"), str) else "mount"
    header_parts = [f"Pack: {pack}", f"Verb: {verb}"]
    if panel_name:
        header_parts.append(f"View: {panel_name}")
    lines = [visible(" · ".join(header_parts))]
    arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    if criterion := arguments.get("review_criterion"):
        lines.append(visible(f"Review criterion · {criterion}"))
    if isinstance(checks := arguments.get("review_checks"), dict):
        if checks.get("positive_mean_gain"):
            lines.append(visible("Require positive mean reward gain"))
        lines.append(visible(f"Preserve every incumbent {checks.get('preserve_achievement')}"))
        if checks.get("positive_ci_lower_bound"):
            lines.append(visible("Require reported 95% lower bound above zero"))
    for label, field in _GLYPH_MOUNT_INPUTS:
        digest = arguments.get(field)
        if isinstance(digest, str) and digest:
            lines.append(visible(f"{label} · sha256 {digest[:HASH_SHOWN]}…"))
    return lines


def _script_launch_arguments(content: str) -> tuple[dict, dict] | None:
    body = _json_dict(content)
    arguments = body.get("arguments") if body is not None else None
    if not isinstance(arguments, dict):
        return None
    presence = body.get("presence") if isinstance(body.get("presence"), dict) else {}
    return arguments, presence


def script_launch_summary(content: str) -> str:
    """A `script_launch` card's first line: the launch name, its network and its clock."""
    parsed = _script_launch_arguments(content)
    if parsed is None:
        return "Script launch"
    arguments, _ = parsed
    network = "network: on" if arguments.get("network") is True else "network: off"
    install = " · installs packages from PyPI" if arguments.get("packages") else ""
    return visible(f"Run script {arguments.get('name')} · {network}{install} · ≤{arguments.get('timeout_seconds')}s")


def script_launch_preview(content: str) -> list[str] | None:
    """Everything the approval pins: script and inputs by digest, network, credentials by name
    and source with presence (never a value), packages and the clock (SYN-6629)."""
    parsed = _script_launch_arguments(content)
    if parsed is None:
        return None
    arguments, presence = parsed
    lines = [visible("network: on" if arguments.get("network") is True else "network: off")]
    script, digest = arguments.get("script"), arguments.get("script_sha256")
    if isinstance(script, str) and isinstance(digest, str):
        lines.append(visible(f"script · {script} · sha256 {digest[:HASH_SHOWN]}…"))
    for entry in arguments.get("inputs") or []:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("sha256"), str):
            lines.append(visible(f"input · {entry['path']} · sha256 {entry['sha256'][:HASH_SHOWN]}…"))
    for entry in arguments.get("credentials") or []:
        if not isinstance(entry, dict) or not isinstance(source := entry.get("source"), dict):
            continue
        where = "env" if source.get("type") == "env" else f"dotenv {source.get('path')}"
        state = presence.get(entry.get("name"), "unknown")
        lines.append(visible(f"credential · {entry.get('name')} · {where} · value: {state}"))
    packages = arguments.get("packages") or []
    if packages:
        # The worker installs these on the host with network, whatever the script's own flag says.
        lines.append(visible(f"packages · {', '.join(map(str, packages))} · installs packages from PyPI"))
    else:
        lines.append(visible("packages · none"))
    lines.append(visible(f"timeout · {arguments.get('timeout_seconds')}s"))
    return lines


def command_card(content: str) -> dict | None:
    """A `command_run` card's fields (command, cwd, timeout_seconds, writes, network), or None.

    The card body is the digest-bound effect content (src/command_run.rs `CommandCard`)."""
    body = _json_dict(content)
    if body is None or body.get("tool") != _COMMAND_RUN:
        return None
    command = body.get("command")
    if not isinstance(command, dict):
        return None
    if command.get("kind") == "argv" and isinstance(command.get("argv"), list):
        text = " ".join(map(str, command["argv"]))
    elif command.get("kind") == "shell" and isinstance(command.get("command"), str):
        text = command["command"]
    else:
        return None
    writes = body.get("writes") if isinstance(body.get("writes"), list) else []
    return {"command": text, "shell": command.get("kind") == "shell", "cwd": body.get("cwd"),
            "timeout_seconds": body.get("timeout_seconds"), "writes": [str(path) for path in writes],
            "network": body.get("network") == "on"}


def read_only_command(content: str) -> bool:
    """Mirror command_run::is_read_only. Either missing permission keeps the card."""
    body = _json_dict(content)
    return (
        body is not None and body.get("tool") == _COMMAND_RUN
        and body.get("writes") == [] and body.get("network") == "off"
    )


def command_run_summary(content: str) -> str:
    """A `command_run` card's first line: the command, its network and its clock."""
    card = command_card(content)
    if card is None:
        return "Command run"
    network = "network: on" if card["network"] else "network: off"
    return visible(f"Run command {card['command']} · {network} · ≤{card['timeout_seconds']}s")


def command_run_preview(content: str) -> list[str] | None:
    """Every field the owner approves: command, cwd, timeout, write paths and network."""
    card = command_card(content)
    if card is None:
        return None
    return [
        visible(f"command · {'sh -c ' if card['shell'] else ''}{card['command']}"),
        visible(f"cwd · {card['cwd']}"),
        visible(f"timeout · {card['timeout_seconds']}s"),
        visible(f"writes · {', '.join(card['writes']) if card['writes'] else 'none (read-only)'}"),
        "network: on" if card["network"] else "network: off",
    ]


def _hillclimb_launch_preview(content: str, spend_cap: str | None) -> list[str] | None:
    body = _json_dict(content)
    if body is None:
        return None
    pack = body.get("pack") if isinstance(body.get("pack"), str) else "hillclimb"
    verb = body.get("verb") if isinstance(body.get("verb"), str) else "launch"
    arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    algorithm = arguments.get("algorithm")
    header_parts = [f"Pack: {pack}", f"Verb: {verb}"]
    if isinstance(algorithm, str) and algorithm:
        header_parts.append(f"Algorithm: {algorithm.upper()}")
    lines = [visible(" · ".join(header_parts))]
    request = arguments.get("request")
    request_sha = arguments.get("request_sha256")
    if isinstance(request, str) and request:
        suffix = f" · sha256 {request_sha[:HASH_SHOWN]}…" if isinstance(request_sha, str) and request_sha else ""
        lines.append(visible(f"Request: {request}{suffix}"))
    elif isinstance(request_sha, str) and request_sha:
        lines.append(visible(f"request · sha256 {request_sha[:HASH_SHOWN]}…"))
    if spend_cap:
        lines.append(visible(f"Spend cap: {spend_cap}"))
    review = body.get("review")
    if isinstance(review, dict) and all(isinstance(review.get(key), str) for key in ("episode", "source", "run")) and type(review.get("event")) is int:
        lines.append(visible(f"Episode · {review['episode']}"))
        lines.append(visible(f"Evidence · {review['source']} · fact {review['event']} · run {review['run']}"))
    return lines


def _mcp_call_preview(content: str) -> list[str] | None:
    body = _json_dict(content)
    if body is None:
        return None
    server = body.get("server")
    tool = body.get("tool")
    if not (isinstance(server, str) and isinstance(tool, str)):
        return None
    lines = [visible(f"Server: {server} · Tool: {tool}")]
    identity = body.get("identity")
    if isinstance(identity, str) and identity:
        lines.append(visible(f"Endpoint: {identity}"))
    arguments = body.get("arguments")
    if isinstance(arguments, dict) and arguments:
        for key, value in arguments.items():
            encoded = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            lines.append(visible(f"{key}: {encoded}"))
    return lines


def _glyph_panel_name(card: ApprovalCard, workspace: Path) -> str:
    from synth_code_plugins.glyph.specs import read_locked_spec

    digest = card.argument("view_spec_sha256")
    if digest is None:
        return "Glyph panel unavailable"
    try:
        spec = tomllib.loads(read_locked_spec(workspace, digest).decode("utf-8"))
        name = spec.get("name")
        if _glyph_panel_name_valid(name):
            return sanitize_text(name, expand_tabs=False)
    except (OSError, ValueError):
        return "Glyph panel unavailable"
    return "Glyph panel unnamed"


# Closed lookups for the runtime's typed evaluate summary (src/approval_summary.rs); an
# unknown value is named, never guessed.
_SANDBOX_LABEL = {"offline": "offline sandbox"}
_SPEND_LABEL = {"none": "$0"}
UNKNOWN_SANDBOX = "sandbox unknown"
UNKNOWN_SPEND = "spend unknown"
_KNOWN_POLICY = "policy.py"


def _pack_disclosures(pack: object, lane_offered: Callable[[], bool]) -> list[str]:
    """What the bundled pack's declared permissions make the approved launch do (SYN-6431).

    The build lane is a declared permission the host may not have (a public install, or a
    host with no build-lane client); it is disclosed only when the launch would be handed one.
    """
    from importlib.resources import files

    from synth_code_plugins._sdk.contracts import PERMISSION_DISCLOSURES, Permission
    from synth_code_plugins._sdk.manifest import load_manifest

    if not isinstance(pack, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", pack) is None:
        return ["pack capabilities unreadable"]
    try:
        text = files(f"synth_code_plugins.{pack}").joinpath("plugin.toml").read_text(encoding="utf-8")
        permissions = load_manifest(text).permissions
    except (ImportError, OSError, ValueError):
        return ["pack capabilities unreadable"]
    if Permission.BUILD_LANE in permissions and not lane_offered():
        permissions = permissions - {Permission.BUILD_LANE}
    return [PERMISSION_DISCLOSURES[p] for p in sorted(permissions) if p in PERMISSION_DISCLOSURES]


def _build_lane_offered() -> bool:
    from .plugin_commands import build_lane_offered

    return build_lane_offered()


def enable_pack_summary(
    content: str, *, lane_offered: Callable[[], bool] = _build_lane_offered
) -> str:
    """An `enable_pack` card's first line: pack name and any capability disclosures."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        body = None
    body = body if isinstance(body, dict) else {}
    summary = body.get("summary") if isinstance(body.get("summary"), dict) else None
    pack = (
        summary.get("pack")
        if summary is not None and summary.get("kind") == "enable_pack"
        else body.get("pack")
    )
    if not isinstance(pack, str) or not pack:
        return "Enable pack · unreadable summary"
    parts = [f"Enable {pack} pack", *_pack_disclosures(pack, lane_offered)]
    return visible(" · ".join(parts))


def launch_summary(content: str, *, lane_offered: Callable[[], bool] = _build_lane_offered) -> str:
    """A `hillclimb_launch` card's first line: algorithm, approved request, and every
    capability disclosure the pack's manifest requires (e.g. Docker) that this host grants."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        body = None
    body = body if isinstance(body, dict) else {}
    arguments = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    algorithm = arguments.get("algorithm")
    request = arguments.get("request")
    if algorithm in ("ar-single", "ar-swarm"):
        lane_offered = _no_build_lane
    parts = [
        f"{algorithm.upper() if isinstance(algorithm, str) else 'Hillclimb'} launch",
        *([request] if isinstance(request, str) else []),
        *_pack_disclosures(body.get("pack"), lane_offered),
    ]
    return visible(" · ".join(parts))


def _no_build_lane() -> bool:
    return False


def mcp_call_summary(content: str) -> str:
    """`<server> · <tool> · <arguments>` from the runtime's digest-bound typed summary.

    A body that is not an MCP write body still names itself as one, so the owner never
    approves a write whose line reads like a file edit.
    """
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        body = None
    summary = body.get("summary") if isinstance(body, dict) else None
    if not (isinstance(summary, dict) and summary.get("kind") == "mcp_call"):
        return f"{MCP_CALL_LABEL} · unreadable summary"
    parts = (summary.get("server"), summary.get("tool"), summary.get("arguments"))
    return " · ".join(visible(part) if isinstance(part, str) else "?" for part in parts)


def _read_external_summary_dict(content: str) -> dict | None:
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return None
    summary = body.get("summary") if isinstance(body, dict) else None
    if not (isinstance(summary, dict) and summary.get("kind") == "read_external"):
        return None
    path = summary.get("path")
    size = summary.get("bytes")
    digest = summary.get("sha256")
    tool = summary.get("tool")
    if (
        not isinstance(path, str)
        or not path
        or type(size) is not int
        or size < 0
        or not isinstance(digest, str)
        or not digest
        or not isinstance(tool, str)
    ):
        return None
    return {"tool": tool, "path": path, "bytes": size, "sha256": digest}


def read_external_summary(content: str) -> str:
    """`<path> · <bytes> B · sha256 <hash>…` from the runtime's digest-bound summary."""
    summary = _read_external_summary_dict(content)
    if summary is None:
        return f"{READ_EXTERNAL_LABEL} · unreadable summary"
    return f"{visible(summary['path'])} · {summary['bytes']} B · sha256 {visible(summary['sha256'][:HASH_SHOWN])}…"


def read_external_lines(content: str) -> list[str]:
    """Detail rows for an approval-gated external regular-file read (never leaks file bytes)."""
    summary = _read_external_summary_dict(content)
    if summary is None:
        return [f"{READ_EXTERNAL_LABEL} · unreadable proposal body"]
    verb = "Count bytes of" if summary["tool"] == "count_bytes" else "Read"
    return [
        f"{verb} file outside workspace (read-only)",
        f"Path: {visible(summary['path'])}",
        f"Size: {summary['bytes']} B",
        f"SHA-256: {visible(summary['sha256'])}",
    ]


def evaluate_summary(content: str) -> str:
    """`Evaluate policy.py on 8 training seeds · offline sandbox · $0 · ≤30 s` from the typed body.

    A body without a typed summary (an older runtime) reads as the fixed contract that runtime
    enforced: policy.py, the training split, the offline sandbox, no spend.
    """
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        body = None
    summary = body.get("summary") if isinstance(body, dict) else None
    if not (isinstance(summary, dict) and summary.get("kind") == "evaluate"):
        summary = {"policy": _KNOWN_POLICY, "sandbox": "offline", "spend": {"kind": "none"}}
    seeds = summary.get("seeds")
    count = seeds.get("train") if isinstance(seeds, dict) and seeds.get("kind") == "count" else None
    if type(count) is int and count >= 0:
        on = f"{count} training seed{'' if count == 1 else 's'}"
    else:
        on = "the training split"  # an older runtime, or a task without `seeds.train`
    policy = summary.get("policy")
    policy = visible(policy) if isinstance(policy, str) and policy else "an unnamed policy"
    sandbox = _SANDBOX_LABEL.get(summary.get("sandbox"), UNKNOWN_SANDBOX)
    spend = summary.get("spend")
    spend = _SPEND_LABEL.get(spend.get("kind") if isinstance(spend, dict) else None, UNKNOWN_SPEND)
    return f"Evaluate {policy} on {on} · {sandbox} · {spend} · ≤{EVALUATOR_TIMEOUT_SECONDS} s"


@dataclass(frozen=True, slots=True)
class ChangeHunk:
    """One changed region of a replace preview: its rows (with any leading meta row) and rank."""

    rows: tuple[str, ...]
    doc_only: bool
    line: int  # 1-based line of the hunk in the proposed file


def _doc_lines(text: str) -> frozenset[int] | None:
    """0-based lines of TEXT that are docstring, comment or blank; None when it is not Python.

    A line inside any other string (a prompt template's `# Heading`, a blank line in a
    multi-line literal) is data, not a comment, so it is never counted here.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    lines = text.split("\n")
    doc = {index for index, line in enumerate(lines) if not line.strip() or line.lstrip().startswith("#")}
    docstrings: list[ast.Expr] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.append(first)
    kept = {id(expr.value) for expr in docstrings}
    for node in ast.walk(tree):
        is_text = isinstance(node, ast.JoinedStr) or (
            isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
        )
        if is_text and id(node) not in kept and node.end_lineno is not None:
            doc.difference_update(range(node.lineno - 1, node.end_lineno))
    for expr in docstrings:
        if expr.end_lineno is not None:
            doc.update(range(expr.lineno - 1, expr.end_lineno))
    return frozenset(doc)


def _boundaries(line: str) -> list[int]:
    """Offsets where a token starts: 0, and after a space or an opening/separating mark."""
    return [0, *(index + 1 for index, ch in enumerate(line) if ch in " ,([{=:")]


def _common_prefix(left: str, right: str) -> int:
    count = 0
    for a, b in zip(left, right):
        if a != b:
            break
        count += 1
    return count


def _wrap_change(sign: str, text: str, width: int) -> list[str]:
    """`{sign}{text}` wrapped to WIDTH at token starts; continuation rows read `{sign}↳…`.

    A row breaks after the last space or separator that fits, so a token such as
    `"make_iron_sword"` stays whole; a token wider than the row is hard-cut.
    """
    rows: list[str] = []
    rest = text
    while True:
        lead = sign if not rows else f"{sign}{WRAP_MARK}"
        room = width - cell_width(lead)
        if room <= 0:
            return rows or [fit_cells(sign, width)]
        fitted = fit_cells(rest, room)
        if len(fitted) >= len(rest):
            return [*rows, f"{lead}{rest}"]
        cut = max((b for b in _boundaries(fitted) if 0 < b < len(fitted)), default=0) or len(fitted)
        if not cut:
            return [*rows, lead]  # a cluster wider than the row: the card clip marks it
        rows.append(f"{lead}{rest[:cut]}")
        rest = rest[cut:]


def _changed_rows(old: list[str], new: list[str], width: int | None) -> list[str]:
    """The `-`/`+` rows of one hunk, each changed token shown at WIDTH.

    live16-onarm2 P2': a long line clipped at the right edge made the `-` and `+` rows of a
    one-token change read the same. A paired line past the width keeps its head (up to
    `CHANGE_HEAD_CELLS`, cut at a token start), then `…`, then the line from the token before
    the first differing column; the same cut applies to both lines of the pair, so their
    columns line up. What is still too wide wraps (`↳`), so nothing is clipped.
    """
    old, new = [visible(line) for line in old], [visible(line) for line in new]
    if width is None:
        return [*(f"-{line}" for line in old), *(f"+{line}" for line in new)]
    shown_old, shown_new = list(old), list(new)
    for index in range(min(len(old), len(new))):
        left, right = old[index], new[index]
        if max(cell_width(left), cell_width(right)) + 1 <= width:
            continue
        differ = _common_prefix(left, right)
        marks = _boundaries(left[:differ])
        start = max((b for b in marks if b < differ), default=0)
        head = max((b for b in marks if b <= min(CHANGE_HEAD_CELLS, start)), default=0)
        if start - head <= cell_width(CUT_MARK):
            continue  # nothing worth cutting: the change is near the head
        shown_old[index] = f"{left[:head]}{CUT_MARK}{left[start:]}"
        shown_new[index] = f"{right[:head]}{CUT_MARK}{right[start:]}"
    rows = [row for line in shown_old for row in _wrap_change("-", line, width)]
    rows += [row for line in shown_new for row in _wrap_change("+", line, width)]
    return rows


def change_hunks(before: str, after: str, width: int | None = None, *, python: bool = True) -> list[ChangeHunk]:
    """A replace's changed hunks, code first, each changed token visible at WIDTH.

    live16-onarm2 P2': a docstring rewrite at the top of policy.py pushed the `ACTIONS` change
    below the fold. Hunks whose changed lines are all docstring, comment or blank (on both sides;
    a `.py` file only, by `ast`) rank after the code hunks, each led by a `… docstring/comment only ·
    line N` row. Within a rank the order is the file's. Between two hunks shown in file order a
    `… +N more lines unchanged` row counts the gap; a code hunk whose file neighbour was ranked
    down is led by `… line N` instead. PYTHON is False for a non-`.py` file: file order.
    """
    old, new = before.split("\n"), after.split("\n")
    old_doc, new_doc = (_doc_lines(before), _doc_lines(after)) if python else (None, None)
    ranked = old_doc is not None and new_doc is not None
    found: list[tuple[int, int, bool, list[str]]] = []  # (new_start, gap_before, doc, rows)
    previous_end: int | None = None
    for tag, old_start, old_end, new_start, new_end in difflib.SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        doc = ranked and all(i in old_doc for i in range(old_start, old_end)) and all(
            i in new_doc for i in range(new_start, new_end)
        )
        gap = 0 if previous_end is None else new_start - previous_end
        found.append((new_start, gap, doc, _changed_rows(old[old_start:old_end], new[new_start:new_end], width)))
        previous_end = new_end
    order = [item for item in found if not item[2]] + [item for item in found if item[2]]
    hunks: list[ChangeHunk] = []
    for position, (start, gap, doc, rows) in enumerate(order):
        before_it = order[position - 1] if position else None
        follows = before_it is not None and found.index(before_it) + 1 == found.index(order[position])
        lead: list[str] = []
        if doc and any(not item[2] for item in found[found.index(order[position]) :]):
            lead = [DOC_HUNK_MARK.format(line=start + 1)]  # moved below a later code hunk
        elif follows and gap:
            lead = [UNCHANGED_MARK.format(count=gap)]
        elif before_it is not None and not follows:
            lead = [CODE_HUNK_MARK.format(line=start + 1)]  # a ranked-down hunk sits between
        hunks.append(ChangeHunk(rows=tuple(lead + rows), doc_only=doc, line=start + 1))
    return hunks


def change_preview(before: str, after: str, width: int | None = None, *, python: bool = True) -> list[str]:
    """A replace's preview: the ranked change hunks (`change_hunks`), unchanged lines counted.

    live16-onarm P2: the card showed the head of the new file and clipped the change below
    `PREVIEW_LINES`, so the owner approved or denied what they could not see. The preview
    starts at the first changed hunk (code before docstring/comment-only hunks), and ends with
    one `… +N more lines unchanged` row counting every unchanged line no gap row counted.
    `v details` keeps the full unified diff with its headers.
    """
    hunks = change_hunks(before, after, width, python=python)
    if not hunks:
        return [NO_CHANGE]
    rows = [row for hunk in hunks for row in hunk.rows]
    old, new = before.split("\n"), after.split("\n")
    unchanged = sum(
        block.size for block in difflib.SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
    )
    counted = sum(int(match.group(1)) for row in rows if (match := _UNCHANGED_ROW.match(row)))
    rest = unchanged - counted
    return [*rows, UNCHANGED_MARK.format(count=rest)] if rest else rows


_UNCHANGED_ROW = re.compile(r"^… \+(\d+) more lines unchanged$")


def _hidden_hunks(hunks: list[ChangeHunk], shown: int, brief: bool = False) -> str:
    """What a replace preview's fold hides, past its first SHOWN rows: ` (4 code, +2 docstring/comment hunks)`.

    BRIEF is the narrow-tray form: ` (4 code, +2 doc)`.

    live16-onarm2 P2': a fold row counting only lines left the owner unable to tell a hidden
    sword chain from a hidden docstring. Code rows of a cut hunk count as code; a hunk wholly
    below the fold counts as one code or docstring/comment hunk.
    """
    code_rows = code_hunks = doc_hunks = 0
    offset = 0
    for hunk in hunks:
        hidden = max(0, offset + len(hunk.rows) - max(shown, offset))
        if hidden == len(hunk.rows):
            if hunk.doc_only:
                doc_hunks += 1
            else:
                code_hunks += 1
        elif hidden and not hunk.doc_only:
            code_rows += hidden
        offset += len(hunk.rows)
    parts = []
    if code_rows:
        parts.append(f"{code_rows} code")
    if code_hunks:
        noun = "code" if brief else f"code hunk{'' if code_hunks == 1 else 's'}"
        parts.append(f"+{code_hunks} {noun}")
    if doc_hunks:
        noun = "doc" if brief else f"docstring/comment hunk{'' if doc_hunks == 1 else 's'}"
        parts.append(f"+{doc_hunks} {noun}")
    return f" ({', '.join(parts)})" if parts else ""



def _clip(line: str, width: int) -> str:
    if width <= 0:
        return ""
    return line if cell_width(line) <= width else fit_cells(line, width - 1) + "…"


@dataclass(frozen=True, slots=True)
class CardPaint:
    """One painted card: its rows and what the spec check needs to know about them."""

    rows: list[str]
    # Index of the `effect · digest` row: the painted binding keys are checked against.
    identity_row: int
    pages: int
    summary_shown: bool
    hidden_lines: int
    next_reveals: bool


def _card_action_candidates(card: ApprovalCard, action: str) -> list[str]:
    views = (action, _VIEW_SHORT[action])
    if card.fault is not None:
        return [f"{FAULT_KEYS} · {view}" for view in views]
    if card.delivery_phase is DeliveryPhase.AWAITING_APPLY:
        return [f"{APPLY_KEYS} · {view}" for view in views]
    if card.delivery_phase in (DeliveryPhase.DISPATCHING, DeliveryPhase.IN_DOUBT):
        locators = (
            (f"reconciling · op {card.operation}", f"reconciling · op {card.operation[:HASH_SHOWN]}")
            if card.operation
            else (f"reconciling · effect {card.effect}", f"reconciling · {card.effect[:HASH_SHOWN]}")
        )
        return [f"{locator} · {view}" for locator in locators for view in views] + list(locators)
    grants = grant_keys(card.source_tool)
    return [
        *(f"{KEYS} · {grant} · {view}" for grant in grants for view in views),
        *(f"{KEYS} · {view}" for view in views),
    ]


def paint_card(
    card: ApprovalCard,
    width: int,
    height: int,
    *,
    position: tuple[int, int] = (1, 1),
    full: bool = False,
    page: int = 0,
    heading: str | None = None,
) -> CardPaint:
    """Paint CARD into at most HEIGHT rows of at most WIDTH columns.

    The summary is the first row under the title. The preview shows at most
    `PREVIEW_LINES`; `v` opens the details, which page through every line (`v next page`)
    and then return (`v back to summary`): no line is ever hidden with no way to reach it.
    """
    index, total = position
    digest = card.digest[:12]
    effect_room = width - len(digest) - 3
    identity = f"{_clip(card.effect, effect_room)} · {digest}" if effect_room > 0 else digest
    resolved_heading = card.heading if heading is None else heading
    title = f"{resolved_heading} · {card.tool} · {card.action_label} · {index}/{total}"
    spend = card.spend_cap
    # The summary wraps rather than clips: it is the line the owner decides on.
    # A file card's line is its path and size (the diff headers repeat the path) and clips.
    # A launch's line carries its capability disclosures (SYN-6431), so it wraps too.
    wraps = (
        card.fault is None
        and card.source_action in (_WORKSPACE_EVALUATE, _HILLCLIMB_LAUNCH, _READ_EXTERNAL, _ENABLE_PACK, _MONITOR_PROBE)
        and width >= 8
    )
    frame = len((title, identity, "hint"))  # rows around the summary and body
    if wraps and height < len(wrap_cells(card.summary, width)) + frame + 1:
        wraps = False  # too short to wrap and still show a body row: clip, keep the keys bound
    summary = (wrap_cells(card.summary, width) if wraps else None) or [card.summary]
    header = [title if spend is None else f"{spend} · {title}", *summary, identity]
    room = max(height - len(header) - 1, 0)
    lines = card.body() if full else card.preview_body(width)
    # Profile diff rows wrap even in preview: a clipped `before → after` hides what is approved.
    if (full or card.source_action in (_AGENT_PROFILE, _MONITOR_PROBE)) and width >= 8:
        lines = [part for line in lines for part in (wrap_cells(line, width) or [""])]
    elif not full:
        room = min(room, PREVIEW_LINES)
    pages, start = 1, 0
    if full and len(lines) > room and room > 0:
        size = max(room - 1, 1)  # one row says how many lines the next page holds
        pages = -(-len(lines) // size)
        page = min(max(page, 0), pages - 1)
        start = page * size
        window = lines[start : start + size]
    else:
        page = 0
        window = lines if len(lines) <= room else lines[: max(room - 1, 0)]
    after = len(lines) - start - len(window)
    last_page = page >= pages - 1
    action = VIEW_DETAILS if not full else VIEW_BACK if last_page else VIEW_NEXT
    body_shown = len(window)
    if after and room > len(window):  # with one body row, the hint alone says `v next page`
        hunks = None if full else card.preview_hunks(width)
        # live16-onarm2 P2': a replace's fold names the hunks under it, so none is silently
        # hidden; at a width too narrow for the breakdown, the plain count stays.
        candidates = [f"… {after} more lines · {action}"]
        if hunks:
            candidates[:0] = [
                f"… {after} more lines{_hidden_hunks(hunks, len(window))} · {action}",
                f"… {after} more{_hidden_hunks(hunks, len(window), brief=True)} · {action}",
            ]
        window = [*window, next((row for row in candidates if cell_width(row) <= width), candidates[-1])]
    candidates = _card_action_candidates(card, action)
    hint = next((row for row in candidates if cell_width(row) <= width), candidates[-1])
    rows = [*header, *window, hint][: max(height, 0)]
    if height and rows[-1] != hint:
        rows[-1] = hint
    rows = [_clip(row, width) for row in rows]
    return CardPaint(
        rows=rows,
        identity_row=1 + len(summary),
        pages=pages,
        summary_shown=len(rows) > len(summary) + 1
        and rows[1 : 1 + len(summary)] == [_clip(part, width) for part in summary],
        # Counted from the final rows: a body row cut by the height is hidden too.
        hidden_lines=len(lines) - start - max(0, min(body_shown, height - len(header) - 1)),
        # Preview → details page 1; details → the next page; the last page has nothing after it.
        # With no body row at all, paging can never show a line: that is unreachable.
        next_reveals=room > 0 and (not full or not last_page),
    )


def render_card(
    card: ApprovalCard,
    width: int,
    height: int,
    *,
    position: tuple[int, int] = (1, 1),
    full: bool = False,
    page: int = 0,
) -> list[str]:
    """Render CARD into at most HEIGHT rows of at most WIDTH columns (see `paint_card`)."""
    return paint_card(card, width, height, position=position, full=full, page=page).rows


def _state(full: bool) -> str:
    """The `specs/ui_approval.toml` state of a painted card."""
    return "diff" if full else "card"


class ApprovalQueue:
    """Pending cards in journal order, rebuilt from the daemon on every sync."""

    def __init__(self) -> None:
        self.cards: list[ApprovalCard] = []
        self.full = False
        # The details page on screen, and how many the last paint had (`v` pages through them).
        self.page = 0
        self.pages = 1
        self.identity_row = 2
        # The decision the daemon is still answering; no second decision starts meanwhile.
        self.deciding: DecisionRequest | None = None

    def sync(self, client, workspace: Path | None = None) -> None:
        """Rebuild the queue; raise ApprovalsUnavailable and keep the old cards on failure."""
        try:
            view = client.send("owner_view")
            if not isinstance(view, Mapping):
                raise WireError(WireFault.WRONG_TYPE, "owner_view")
            cards = []
            for pending in read_pending(view):
                card = ApprovalCard.from_preview(
                    pending.effect, client.send("preview", effect=pending.effect),
                    pending.tool, pending.action, pending.turn, pending.fault, pending.operation)
                if card.queued:
                    if workspace is not None and card.fault is None and card.source_action == "glyph_mount":
                        card = replace(card, panel_name=_glyph_panel_name(card, workspace))
                    cards.append(card)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ApprovalsUnavailable(error) from error
        self.cards = cards
        self.full, self.page = False, 0

    @property
    def focused(self) -> ApprovalCard | None:
        return self.cards[0] if self.cards else None

    @property
    def status(self) -> str:
        if self.deciding is not None:
            return f"{DECIDING_LABEL[self.deciding.verdict]} · {self.deciding.path}"
        if not self.cards:
            return ""
        focused = self.cards[0]
        if focused.fault is None:
            if focused.delivery_phase is DeliveryPhase.AWAITING_APPLY:
                return f"approved · awaiting apply (1 of {len(self.cards)})"
            if focused.delivery_phase in (DeliveryPhase.DISPATCHING, DeliveryPhase.IN_DOUBT):
                return f"approved · delivery uncertain (1 of {len(self.cards)})"
        return f"waiting for your approval (1 of {len(self.cards)})"

    def waiting_label(self, turn: str) -> str:
        for card in self.cards:
            if card.source_turn == turn and card.phase == "proposed":
                if self.applying_decision(turn):
                    return ""
                return (
                    "Waiting for spend approval"
                    if card.source_action == _HILLCLIMB_LAUNCH else "Waiting for approval"
                )
        return ""

    def applying_decision(self, turn: str) -> bool:
        return self.deciding is not None and self.deciding.source_turn == turn

    def render(self, width: int, height: int, *, draft_active: bool = False) -> list[str]:
        card = self.focused
        if card is None:
            return []
        deciding = self.deciding
        if deciding is not None and (deciding.effect, deciding.digest) != (card.effect, card.digest):
            deciding = None
        heading = DECIDING_LABEL[deciding.verdict] if deciding is not None else card.heading
        paint = paint_card(
            card, width, height, position=(1, len(self.cards)), full=self.full, page=self.page,
            heading=heading,
        )
        self.pages = paint.pages
        self.identity_row = paint.identity_row
        ui_trace.emit("approval", "paint", source=_state(self.full), target=_state(self.full),
                      summary_shown=paint.summary_shown, hidden_lines=paint.hidden_lines,
                      next_reveals=paint.next_reveals)
        rows = paint.rows
        if rows and deciding is not None:
            rows[-1] = _clip("Applying decision", width)
        elif rows and draft_active:
            rows[-1] = _clip("Draft active · approval keys paused", width)
        return rows

    def painted_binding(self, rows: list[str]) -> tuple[str, str] | None:
        """The (effect, digest) the painted ROWS show on their identity row, else None.

        Keys decide only a card whose identity was on screen; the row sits below the summary,
        which may wrap, so its index comes from the paint, never a fixed position.
        """
        card = self.focused
        identity = self.identity_row
        if card is None or len(rows) <= identity:
            return None
        line = rows[identity]
        if line.startswith("│ ") and line.endswith(" │"):
            line = line.removeprefix("│ ").removesuffix(" │").rstrip()
        if not line.endswith(card.digest[:HASH_SHOWN]):
            return None
        return (card.effect, card.digest)

    def handle_key(self, client, key: str) -> str | None:
        """Apply a card key on this thread; return a status line, or None when the key is not ours."""
        request = self.begin(key)
        if not isinstance(request, DecisionRequest):
            return request
        return self.settle(request, run_decision(client, request))

    def begin(self, key: str) -> DecisionRequest | str | None:
        """Start a decision on the focused card.

        Returns the request to run (off the UI thread), a status line when the key is
        refused (a decision is already in flight), or None when the key is not ours.
        """
        card = self.focused
        if card is None:
            return None
        try:
            choice = ApprovalKey(key)
        except ValueError:
            return None
        if self.deciding is not None:
            return f"{DECIDING_LABEL[self.deciding.verdict]} · {self.deciding.path} · Applying decision"
        if choice is ApprovalKey.VIEW:
            # Preview → details page 1 → … → last page → preview: `v` does what the card says.
            if not self.full:
                self.full, self.page = True, 0
            elif self.page + 1 < self.pages:
                self.page += 1
            else:
                self.full, self.page = False, 0
            return None
        if card.fault is None and card.delivery_phase in (DeliveryPhase.DISPATCHING, DeliveryPhase.IN_DOUBT):
            return f"{DELIVERY_UNCERTAIN_TITLE} · {card.operation or card.effect}"
        verdict = Verdict.DENY if choice is ApprovalKey.DENY else Verdict.APPROVE
        scope = _KEY_SCOPE.get(choice, ApprovalScope.ONCE)
        if scope is not ApprovalScope.ONCE and (
            not auto_approve_available(BUILD_EDITION)
            or (card.fault is None and card.delivery_phase is DeliveryPhase.AWAITING_APPLY)
        ):
            return None
        self.deciding = DecisionRequest(card.effect, card.digest, card.path, verdict, card.source_turn, scope)
        return self.deciding

    def settle(self, request: DecisionRequest, result: DecisionResult) -> str:
        """Fold a finished decision in, matched on effect and digest, never on position.

        A sync may have reordered or replaced the cards while it ran; a result whose
        (effect, digest) no longer names a queued card changes no card.
        """
        if self.deciding == request:
            self.deciding = None
        index = next(
            (i for i, c in enumerate(self.cards) if (c.effect, c.digest) == (request.effect, request.digest)),
            None,
        )
        if isinstance(result, ApprovalStale):
            if index is not None:
                card = self.cards[index]
                # The preview alone cannot say create vs replace; keep the daemon's labels.
                self.cards[index] = replace(
                    result.card, source_tool=card.source_tool, source_action=card.source_action,
                    source_turn=card.source_turn
                )
                self.full, self.page = False, 0
            return str(result)
        if isinstance(result, ApprovalFailed):
            if result.uncertain and index is not None:
                card = self.cards[index]
                self.cards[index] = replace(
                    card,
                    phase="in_doubt",
                    operation=result.operation_id or card.operation,
                    cursor=result.cursor if result.cursor is not None else card.cursor,
                )
            # The card stays: the owner can reconcile, apply, deny, or inspect why.
            return str(result)
        if index is not None:
            self.cards.pop(index)
            if index == 0:
                self.full, self.page = False, 0
        return result.message


class Verdict(Enum):
    APPROVE = "approve"
    DENY = "deny"


DECIDING_LABEL = {Verdict.APPROVE: "Approving…", Verdict.DENY: "Denying…"}


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """One owner decision bound to the exact card that was painted."""

    effect: str
    digest: str
    path: str
    verdict: Verdict
    source_turn: str | None = None
    scope: ApprovalScope = ApprovalScope.ONCE


@dataclass(frozen=True, slots=True)
class ExecutionReceipt:
    """Structured delivery receipt extracted from the daemon's `execute` reply."""

    effect_id: str
    delivery_state: str
    operation_id: str | None = None
    run_id: str | None = None
    stream_id: str | None = None
    seq: int | None = None
    status: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "effect_id": self.effect_id,
            "delivery_state": self.delivery_state,
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "stream_id": self.stream_id,
        }
        if self.seq is not None:
            data["seq"] = self.seq
        if self.status is not None:
            data["status"] = self.status
        return data


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """Display text alongside the structured native delivery receipt when present."""

    message: str
    receipt: ExecutionReceipt | None = None


class ApprovalMessage(str):
    """Display string returned by `approve()` with `.receipt` attached compatibly."""

    receipt: ExecutionReceipt | None

    def __new__(cls, message: str, receipt: ExecutionReceipt | None = None) -> ApprovalMessage:
        value = super().__new__(cls, message)
        value.receipt = receipt
        return value

    @property
    def message(self) -> str:
        return str(self)


def _execution_receipt(effect: str, card: ApprovalCard, reply: object) -> ExecutionReceipt | None:
    if not isinstance(reply, Mapping):
        return None
    raw_outcome = reply.get("outcome")
    delivery_state = _OUTCOME_STATES.get(raw_outcome) if isinstance(raw_outcome, str) else None
    if delivery_state is None:
        return None
    raw_output = reply.get("output")
    output = raw_output if isinstance(raw_output, Mapping) else {}
    return ExecutionReceipt(
        effect_id=effect,
        delivery_state=delivery_state,
        operation_id=(
            _opt_nonempty(reply.get("op_id"))
            or _opt_nonempty(output.get("job"))
            or _opt_nonempty(output.get("operation_id"))
            or card.operation
        ),
        run_id=_opt_nonempty(output.get("run_id")),
        stream_id=_opt_nonempty(output.get("stream")) or _opt_nonempty(output.get("stream_id")),
        seq=_opt_nonneg_int(reply.get("seq")),
        status=_opt_nonempty(output.get("status")),
    )


@dataclass(frozen=True, slots=True)
class Decided:
    message: str
    receipt: ExecutionReceipt | None = None


DecisionResult = Decided | ApprovalStale | ApprovalFailed


def run_decision(client, request: DecisionRequest) -> DecisionResult:
    """Run REQUEST against the daemon (on a worker thread); typed refusals come back as values.

    Transport faults outside the decision's own stages still raise, for `UiJob` to classify.
    """
    try:
        if request.verdict is Verdict.APPROVE:
            outcome = approve_with_receipt(client, request.effect, request.digest, request.scope)
            return Decided(outcome.message, outcome.receipt)
        return Decided(deny(client, request.effect, request.digest))
    except (ApprovalStale, ApprovalFailed) as refused:
        return refused


_DAEMON_ERRORS = (Rejected, OSError)


def _send(
    client,
    stage: DecisionStage,
    path: str,
    op: str,
    *,
    effect_id: str | None = None,
    operation_id: str | None = None,
    cursor: int | None = None,
    **fields,
):
    try:
        return client.send(op, **fields)
    except _DAEMON_ERRORS as error:
        raise ApprovalFailed.from_error(
            stage,
            path,
            error,
            effect_id=effect_id,
            operation_id=operation_id,
            cursor=cursor,
        ) from error


def _current(client, effect: str, shown: str) -> ApprovalCard:
    data = _send(client, DecisionStage.CHECK, effect, "preview", effect_id=effect, effect=effect)
    try:
        card = ApprovalCard.from_preview(effect, data)
    except (KeyError, TypeError) as error:
        raise ApprovalFailed(
            DecisionStage.CHECK, "malformed_preview", effect, repr(error), effect_id=effect
        ) from error
    if card.digest != shown:
        raise ApprovalStale(card, shown)
    return card


def approve_with_receipt(
    client, effect: str, shown: str, scope: ApprovalScope = ApprovalScope.ONCE
) -> ApprovalOutcome:
    """Approve EFFECT only if its digest still matches SHOWN, apply it, and retain its receipt."""
    card = _current(client, effect, shown)
    label = effect_target_label(card.path) or card.path
    if card.fault is not None:
        raise ApprovalFailed(
            DecisionStage.APPROVE,
            card.fault.value,
            label,
            "the proposal is unrecognised; deny it instead",
            effect_id=effect,
        )
    granted = None
    if card.phase != "approved" or scope is not ApprovalScope.ONCE:
        # An older runtime refuses unknown fields: send the scope only when it widens.
        fields = {} if scope is ApprovalScope.ONCE else {"scope": scope.value}
        reply = _send(
            client,
            DecisionStage.APPROVE,
            label,
            "approve",
            effect_id=effect,
            operation_id=card.operation,
            cursor=card.cursor,
            effect=effect,
            digest=shown,
            **fields,
        )
        granted = reply.get("grant") if isinstance(reply, dict) else None
    executed = _send(
        client,
        DecisionStage.EXECUTE,
        label,
        "execute",
        effect_id=effect,
        operation_id=card.operation,
        cursor=card.cursor,
        effect=effect,
    )
    receipt = _execution_receipt(effect, card, executed)
    if receipt is not None and receipt.delivery_state == DeliveryState.DELIVERY_UNCERTAIN.value:
        locator = f" · op {receipt.operation_id}" if receipt.operation_id else ""
        message = f"{DELIVERY_UNCERTAIN_TITLE} · {label} · effect {effect}{locator}"
        return ApprovalOutcome(message, receipt)
    message = f"Approved · {label} · by {OWNER}"
    if granted:
        message += f" · {grant_line(granted)} · /approvals stop"
    return ApprovalOutcome(message, receipt)


def approve(client, effect: str, shown: str, scope: ApprovalScope = ApprovalScope.ONCE) -> ApprovalMessage:
    """Approve EFFECT only if its digest still matches SHOWN, then apply it.

    Returns an `ApprovalMessage` (`str` subclass) carrying the display text and `.receipt`
    (`ExecutionReceipt | None`). An effect already `approved` only calls `execute`.
    """
    outcome = approve_with_receipt(client, effect, shown, scope)
    return ApprovalMessage(outcome.message, outcome.receipt)


def grant_line(grant: Mapping[str, object]) -> str:
    """How a grant in force reads: `Auto-approving create_file` or `Auto-approving everything`."""
    if grant.get("rule") == "tool":
        return f"Auto-approving {grant.get('tool')} this session"
    return "Auto-approving everything this session"


def clear_grants(client) -> str:
    """End every session approval grant for this run; later cards wait for the owner again."""
    cleared = _send(client, DecisionStage.APPROVE, "grants", "clear_grants")
    count = cleared.get("cleared", 0) if isinstance(cleared, dict) else 0
    return "Auto-approval stopped · cards wait for you again" if count else "No auto-approval was on"


def deny(client, effect: str, shown: str) -> str:
    card = _current(client, effect, shown)
    label = effect_target_label(card.path) or card.path
    if not shown:
        raise ApprovalFailed(DecisionStage.DENY, CardFault.MALFORMED_DIGEST.value, label,
                             "no digest to deny against; see /approvals")
    _send(
        client,
        DecisionStage.DENY,
        label,
        "deny",
        effect_id=effect,
        operation_id=card.operation,
        cursor=card.cursor,
        effect=effect,
        digest=shown,
    )
    return f"Denied · {label} · by {OWNER}"


def resolve_target(client, words: list[str], verb: str = "approve") -> tuple[str, str]:
    """Resolve `EFFECT DIGEST`, or a lone DIGEST when exactly one edit is pending.

    A digest is always required: fetching the current one would decide content the owner may
    never have seen (a re-proposal after the card was painted).
    """
    if len(words) == 2:
        return words[0], words[1]
    if len(words) > 2:
        raise ValueError(f"Usage: /{verb} EFFECT DIGEST · see /approvals")
    pending = pending_ids(client.send("owner_view"))
    if not words:
        raise DigestRequired(pending[0] if len(pending) == 1 else None, verb)
    if words[0] in pending:
        raise DigestRequired(words[0], verb)
    if len(pending) == 1:
        return pending[0], words[0]
    raise ValueError(f"Usage: /{verb} EFFECT DIGEST · {len(pending)} edits pending · see /approvals")


@dataclass(frozen=True, slots=True)
class Decision:
    verdict: str
    effect: str
    path: str
    at: str | None
    actor: str
    # Set when the effect was withdrawn by a turn cancel (`cancelled_by` turn id).
    cancelled_by: str | None = None

    @property
    def auto_approved(self) -> bool:
        return self.verdict == "Approved" and self.actor == YOLO_ACTOR

    def detail(self) -> str:
        """Everything after the verdict: `path · by actor[ · at]`, or
        `path · turn cancelled[ · at]` for an edit withdrawn by a turn cancel."""
        when = f" · {self.at}" if self.at else ""
        cause = TURN_CANCELLED if self.cancelled_by else f"by {self.actor}"
        return f"{self.path} · {cause}{when}"

    def line(self) -> str:
        return f"{self.verdict} · {self.detail()}"


DECISION_EVENT_KINDS = frozenset(_DECISION_KINDS) | frozenset(_LEGACY_KINDS)


def decision(event, targets: dict[str, str]) -> Decision | None:
    """The owner decision EVENT records, or None; remembers proposal targets in TARGETS.

    Daemon decisions may carry `{actor, at, digest, path}`; when absent the path
    falls back to the proposal's target and the time is omitted.
    """
    kind = event.get("kind")
    data = event.get("payload") or event.get("data") or {}
    effect = data.get("effect")
    if kind == "effect.proposed" and effect and data.get("target"):
        targets[effect] = data["target"]
    if kind in _DECISION_KINDS:
        cancelled_by = data.get("cancelled_by") if kind == "effect.denied" else None
        return Decision(
            verdict=CANCELLED_VERDICT if cancelled_by else _DECISION_KINDS[kind],
            effect=effect or "",
            path=data.get("path") or data.get("target") or targets.get(effect, effect or ""),
            at=data.get("at") or event.get("at"),
            actor=_actor(data.get("actor")) or OWNER,
            cancelled_by=cancelled_by,
        )
    if kind in _LEGACY_KINDS:
        return Decision(
            verdict=_LEGACY_KINDS[kind] + " (read-only)",
            effect=effect or "",
            path=data.get("method") or effect or "",
            at=event.get("at"),
            actor=data.get("actor") or "codex",
        )
    return None


def _actor(actor: str | None) -> str | None:
    """Wire actor ids read as people: `local_owner` → `local owner`."""
    return actor.replace("_", " ") if actor else None


def decisions(events, targets: dict[str, str] | None = None) -> list[Decision]:
    """Owner decisions in journal order, including read-only Codex-era approvals."""
    targets = dict(targets or {})
    return [found for event in events if (found := decision(event, targets))]


def listing(client, events=(), *, include_effect_state: bool = False) -> dict:
    """Pending cards plus recent decisions, as plain data for text or JSON."""
    queue = ApprovalQueue()
    queue.sync(client)
    grants = client.send("owner_view").get("approval_grants") or []
    recent = decisions(events)[-DECISIONS_MAX:]
    states = {}
    if include_effect_state:
        page = client.send("approvals.list", limit=DECISIONS_MAX)
        states = {row["effect_id"]: row["effect_state"] for row in page["decisions"]}
    return {
        "grants": grants,
        "pending": [_pending_row(card) for card in queue.cards],
        "decisions": [
            {"verdict": d.verdict, "effect": d.effect, "path": d.path, "at": d.at, "actor": d.actor,
             "cancelled_by": d.cancelled_by,
             **({"effect_state": states[d.effect]} if d.effect in states else {})}
            for d in recent
        ],
    }


def read_target(card: ApprovalCard) -> dict | None:
    """The file an outside-workspace read card would read: tool, real path, size and SHA-256.

    Taken from the runtime's digest-bound summary, so it is what approving the digest covers.
    """
    if card.source_action != _READ_EXTERNAL or card.fault is not None:
        return None
    return _read_external_summary_dict(card.content)


def _pending_row(card: ApprovalCard) -> dict:
    """One pending card as plain data; a read outside the workspace names its real file."""
    target = read_target(card)
    return {
        "effect": card.effect,
        "tool": card.tool,
        "path": target["path"] if target else card.path,
        "action": card.action_label,
        "size": card.size,
        "digest": card.digest,
        "phase": card.phase,
        "owner_decision": card.owner_decision.value if card.owner_decision else None,
        "delivery_phase": card.delivery_phase.value if card.delivery_phase else None,
        **({"operation_id": card.operation} if card.operation else {}),
        **({"name": card.path, "target": target} if target else {}),
        **({"probe": probe.shown()} if (probe := card.probe) is not None else {}),
        **({"command": command} if (command := _command_row(card)) is not None else {}),
    }


def _command_row(card: ApprovalCard) -> dict | None:
    """A command card's approved fields, for the listing and its JSON (SYN-6712)."""
    if card.source_action != _COMMAND_RUN or card.fault is not None:
        return None
    return command_card(card.content)


def _listing_decision(row: dict) -> str:
    decision = Decision(row["verdict"], row["effect"], row["path"], row["at"], row["actor"],
                        row.get("cancelled_by"))
    state = row.get("effect_state")
    if state is None or state["phase"] == decision.verdict.lower():
        return decision.line()
    phase = state["phase"].replace("_", " ")
    reason = f" ({sanitize_text(state['reason'])})" if state.get("reason") else ""
    path = f"{decision.path} · {phase}{reason}"
    return replace(decision, path=path).line()


def format_listing(data: dict, *, full_digest: bool = False) -> str:
    pending = data["pending"]
    lines = [f"{grant_line(grant)} · /approvals stop" for grant in data.get("grants") or []]
    lines.append(f"Pending approvals ({len(pending)})")
    if not pending:
        lines.append("  none")
    for item in pending:
        target = item.get("target")
        size = f"{target['bytes']} B · sha256 {target['sha256'][:HASH_SHOWN]}…" if target else item["size"]
        probe = item.get("probe")
        what = f"{MONITOR_PROBE_LABEL} · $ {probe['command']}" if probe else f"{visible(item['path'])} · {size}"
        description = f"  {item['effect']} · {item['tool']} · {what}"
        if (command := item.get("command")) is not None:
            description = (f"  {item['effect']} · {item['tool']} · {visible(command['command'])} · cwd {command['cwd']}"
                           f" · ≤{command['timeout_seconds']}s · writes {', '.join(command['writes']) or 'none'}"
                           f" · network {'on' if command['network'] else 'off'}")
        digest = item["digest"]
        if full_digest:
            lines.extend((description, f"    Digest: {digest}"))
        else:
            lines.append(f"{description} · {digest[:12]}")
    lines.append("Recent decisions")
    lines += ["  " + _listing_decision(row) for row in data["decisions"]] or ["  none"]
    return "\n".join(lines)
