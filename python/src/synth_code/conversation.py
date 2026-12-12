"""Project the durable run history into terminal conversation rows."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from itertools import groupby, repeat
from operator import itemgetter
from time import perf_counter

from rich.console import Console
from rich.markdown import Markdown
from rich.segment import Segment
from rich.style import Style
from rich.theme import Theme

from . import approvals
from .account_http import FreeUsageRefusal
from .activity_grouping import AutoEffectRows, ToolAnchor, ToolRows, group_members
from .cells import cell_width, fit_cells, graphemes, sanitize_text
from .file_edit_facts import is_file_edit
from .history_wire import input_text
from .job_tray import job_notice
from .limits import LIMITS
from .live_markdown import MARKDOWN_PARSER, LiveMarkdown, TailPart, settled_markdown
from .render_types import Row, Span
from .renderer_events import (
    INPUT_TERMINAL_KINDS,
    EventKind,
    FileChanged,
    InputWithdrawn,
    ReasoningSummary,
    RenderEvent,
    TaskPhase,
    ToolFinished,
    ToolStarted,
    TurnFinished,
    TurnOutcome,
    render_event,
)
from .row_provenance import SourcedSpans, sourced_markdown, without_marker
from .side_quiet import SideRecapTracker, is_quiet_acknowledgement, may_become_quiet_acknowledgement
from .tool_render import tool_rows, width_cells
from .transcript_frames import MessageCompleted, ToolOutcome
from .transcript_placement import (
    StreamAnchors,
    StreamedAfter,
    committed_key,
    live_key,
    message_key,
)
from .transcript_rows import Frame, RowPrefix, grouped_frame
from .transcript_wrap import wrap_sourced, wrap_text


def turn_failure_label(data):
    fault = data.get("fault")
    if fault is not None:
        cause = fault.get("cause")
        if isinstance(cause, str):
            cause = cause.removeprefix("step_fault: ")
        if cause == "session_turn_in_flight":
            return "Inkling grant already has a turn in flight"
        if cause in {"prior_call_in_flight", "rate_hold"}:
            return "Gateway reservation still settling a prior call"
        if cause == "upstream_rate_limit_exceeded":
            return "Upstream inference rate limit reached"
        cancel_labels = {
            "shoal_cancel_confirmed": "Shoal confirmed cancellation",
            "shoal_cancel_already_finished": "Shoal request already finished",
            "shoal_cancel_pending": "Shoal cancellation pending",
            "shoal_cancel_refused": "Shoal refused cancellation",
            "shoal_cancel_unconfirmed": "Shoal cancellation unconfirmed",
        }
        if cause in cancel_labels:
            return cancel_labels[cause]
        if cause == "max_tool_calls_exceeded":
            return "Inkling tool-call budget exhausted"
        if cause == FreeUsageRefusal.LEASE_CAP_REACHED:
            return FreeUsageRefusal.LEASE_CAP_REACHED.message
        return fault["label"]
    # Older journals stored only the reason. Their cancellation label is kept
    # so replay preserves the status row shown when the turn originally stopped.
    reason = data.get("reason") or data.get("outcome")
    if reason == "cancel_requested":
        return "Turn stopped"
    return reason or "Turn did not complete"


_MARKDOWN_SYNTAX = re.compile(
    r"[`*_]|~~|\]\(|^ {0,3}(?:\||#{1,6} |[>+-] |\d+[.)] )",
    re.MULTILINE,
)
_MARKDOWN_CONSOLE = Console(
    theme=Theme(
        {
            "markdown.code": Style(meta={"code": True}),
            "markdown.table.header": Style(bold=True),
        }
    )
)


@lru_cache(maxsize=128)
def _markdown_rows(text: str, width: int) -> tuple[tuple[Span, ...], ...]:
    """Render styled Markdown and fit every row to the curses cell budget."""
    reply = Markdown(sanitize_text(text), hyperlinks=False)
    options = _MARKDOWN_CONSOLE.options.update(width=width)
    return tuple(
        fitted
        for line in _MARKDOWN_CONSOLE.render_lines(reply, options, pad=False)
        for fitted in _fit_markdown_line(line, width)
    )


# C0, DEL and C1 controls. Rich passes one through raw when it opens the text and
# a ZWJ joins it (``"\x7f\u200d"``, ``"\x9b\u200d"``); a raw C1 CSI is a terminal
# command, so every row segment paints controls as one blank cell, as `render_char` does.
# The engine's failed job phase (engine_core::lifecycle::Job) on an `advice.completed` row.
ADVICE_JOB_FAILED = "failed"
# A stopped turn fails its advice job with this code; the turn's own "Turn stopped" row already shows it.
ADVICE_CANCEL_REQUESTED = "cancel_requested"
_ROW_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _paint_controls(text: str) -> str:
    return _ROW_CONTROLS.sub(" ", text)


@lru_cache(maxsize=128)
def _markdown_block_rows(text: str, width: int, prose_width: int) -> tuple[SourcedSpans, ...]:
    """`_markdown_block_spans` rows, each knowing the render of `text` it belongs to (SYN-6455)."""
    return sourced_markdown(text, _markdown_block_spans(text, width, prose_width))


def _markdown_block_spans(text: str, width: int, prose_width: int) -> tuple[tuple[Span, ...], ...]:
    """Markdown rows with prose wrapped at `prose_width` and top-level code fences at
    the whole `width`: `TRANSCRIPT_WIDTH` is a reading width for prose only (SYN-6452)."""
    if prose_width >= width or "```" not in text and "~~~" not in text:
        return _markdown_rows(text, min(width, prose_width))
    lines = text.split("\n")
    chunks: list[tuple[str, int]] = []
    start = 0
    for token in _MARKDOWN_PARSER.parse(text):
        if token.type != "fence" or token.level != 0 or token.map is None:
            continue
        first, end = token.map
        if first > start:
            chunks.append(("\n".join(lines[start:first]), prose_width))
        chunks.append(("\n".join(lines[first:end]), width))
        start = end
    if start < len(lines):
        chunks.append(("\n".join(lines[start:]), prose_width))
    rows: list[tuple[Span, ...]] = []
    for chunk, chunk_width in chunks:
        if not chunk.strip():
            continue
        rendered = _markdown_rows(chunk, chunk_width)
        # Rich opens some blocks (lists) with their own separator row; never add a second.
        if rows and rows[-1] and rendered and rendered[0]:
            rows.append(())
        rows.extend(rendered)
    return tuple(rows)


def _fit_markdown_line(line: list[Segment], width: int) -> Iterator[tuple[Span, ...]]:
    # Rich and this fitter can disagree on a cluster width; measure as the painter does.
    # Reflow any overflow without dropping characters or styles at the edge.
    visible = tuple(
        Segment(_paint_controls(segment.text), segment.style)
        for segment in line
        if not segment.control and segment.text
    )
    if sum(width_cells(segment.text) for segment in visible) <= width:
        yield tuple(Span(segment.text, segment.style) for segment in visible)
        return
    row = []
    used = 0
    for text, style, _ in visible:
        chunk = []
        for cluster, cells in graphemes(text):
            if cells > width:
                cluster, cells = "\N{REPLACEMENT CHARACTER}", 1
            if used + cells > width:
                if chunk:
                    row.append(Span("".join(chunk), style))
                yield tuple(row)
                row, chunk, used = [], [], 0
            chunk.append(cluster)
            used += cells
        if chunk:
            row.append(Span("".join(chunk), style))
    yield tuple(row)


def _cells_of(text):
    return cell_width(text)


_wrapped = wrap_text


class UnsequencedEvent(ValueError):
    """A history event arrived without the integer `seq` that history-v2 DurableEvent requires."""

    code = "conversation.event_unsequenced"

    def __init__(self, kind: object) -> None:
        self.kind = kind
        super().__init__(f"{self.code}: {kind!r} event has no integer seq")


@dataclass(frozen=True, slots=True)
class TurnPresentation:
    role: str | None
    structured_output: bool
    owner_input: bool


@dataclass(frozen=True, slots=True)
class NodePresentation:
    node_class: str
    opened_by: ToolAnchor | None


_SHIPPED_SIDE_ROLES = {"advisor": "Advisor", "manager": "Manager", "visualizer": "Visualizer"}


def _actor(role, node: NodePresentation | None):
    normalized = role.casefold() if isinstance(role, str) else ""
    if normalized == "side":
        return "side", "Side agent"
    if normalized in {"", "core"}:
        return "core", "Agent"
    if normalized in _SHIPPED_SIDE_ROLES:
        return "side", _SHIPPED_SIDE_ROLES[normalized]
    if node is not None and node.node_class == "side":
        return "side", f"Side agent · {role}"
    if normalized == "swarm-dispatch":
        return "agent", "Hosted swarm"
    return "agent", f"Subagent · {role}"


class ConversationProjection:
    """Resumable fold of an ordered run history into transcript blocks.

    `observe` folds one event. `rows` reuses width-specific rows of unchanged blocks.
    """

    def __init__(
        self, *, core_only: bool = False, stream_anchors: StreamAnchors | None = None,
        prose_width: int = LIMITS.transcript_width,
    ) -> None:
        self.core_only = core_only
        # Prose wraps at most this wide; code blocks and tool output use the pane width.
        self.prose_width = prose_width
        # A projection built from history alone has no live streams to anchor to.
        self.stream_anchors = stream_anchors if stream_anchors is not None else StreamAnchors()
        self.blocks = []
        self._block_sequences = []
        # Ascending placement key per block (see transcript_placement).
        self._block_keys = []
        self._sequence_blocks: dict[int, int] = {}
        self.completed_messages = set()
        self._next_message_index = {}
        # Side turns that already steered: their later replies are recaps (SYN-6706).
        self._side_recaps = SideRecapTracker()
        self.tool_indices = {}
        self._tool_keys = {}
        self.tool_rows = {}
        self.activity_group_rows = {}
        self.block_rows = {}
        # Streaming state per live block, carried between frames (SYN-6443).
        self._live_markdown: dict[tuple[int, str, str], LiveMarkdown] = {}
        self.tool_links = {}
        self.tools_by_block = {}
        self.tool_files = {}
        self.protected_tools = set()
        self.checklists = {}
        self._job_states = {}
        self.nodes: dict[str, NodePresentation] = {}
        self.turns: dict[str, TurnPresentation] = {}
        self.effect_targets = {}
        self.effect_indices: dict[str, int] = {}
        self._effect_by_block: dict[int, str] = {}
        self._effect_turns: dict[str, str] = {}
        self._auto_completed_effects: set[str] = set()
        self.effect_decisions: dict[str, approvals.Decision] = {}
        self._approval_sources: dict[int, str] = {}
        self._approval_notice_turns: dict[str, str] = {}
        self._approval_notices: dict[str, list[int]] = {}
        self._active_approval: str | None = None
        self.slash_steers = set()
        # Input id -> its text, held until a terminal disposition, so a withdrawal shows it.
        self.input_texts: dict[str, str] = {}
        self._rendered: dict[int, _RenderedBlock] = {}
        # Blocks on stand-in rows (or no rows) the viewport needs soon; drives frames.
        self._stale = 0
        self._retained = False
        # Every block on stand-in rows or none; old ones wait until the viewport nears.
        self._pending = 0
        self._viewport = None
        self._dirty = 0
        self._live_start = None
        # First block whose frame rows are final at the frame's width (None: unknown).
        self._seam = None
        self._frame = Frame()
        self._overlay = None

    def _add(self, style, speaker, text):
        if isinstance(text, str) and text.strip():
            self.blocks.append((style, speaker, [text]))

    def _set_effect(self, effect: str | None, style: str, speaker: str, text: object) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        if isinstance(effect, str) and effect and (block := self.effect_indices.get(effect)) is not None:
            self.blocks[block] = (style, speaker, [text])
            self._dirty = min(self._dirty, block)
            return
        block = len(self.blocks)
        self.blocks.append((style, speaker, [text]))
        if isinstance(effect, str) and effect:
            self.effect_indices[effect] = block
            self._effect_by_block[block] = effect

    def _actor_for(self, role):
        return _actor(role, self.nodes.get(role))

    @staticmethod
    def _approval_notice_result(decision: approvals.Decision) -> str:
        status = "granted" if decision.verdict == "Approved" else decision.verdict.lower()
        target = approvals.effect_target_label(decision.path) or decision.path
        return f"approval {status} · {target}"

    def _settle_approval_notices(self, decision: approvals.Decision) -> None:
        for seq in self._approval_notices.pop(decision.effect, ()):
            if (idx := self._sequence_blocks.get(seq)) is not None:
                style, speaker, _ = self.blocks[idx]
                self.blocks[idx] = (style, speaker, [self._approval_notice_result(decision)])
                self._dirty = min(self._dirty, idx)

    def _show_turn(self, identity, role):
        turn = self.turns.get(identity)
        return not self.core_only or self._actor_for(role)[0] == "core" or bool(turn and turn.owner_input)

    def observe(self, event) -> None:
        sequence = event.get("seq")
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            raise UnsequencedEvent(event.get("kind"))
        event = render_event(event)
        before = len(self.blocks)
        self._observe(event)
        if added := len(self.blocks) - before:
            self._sequence_blocks.setdefault(sequence, before)
            self._block_sequences.extend([sequence] * added)
            self._block_keys.extend([committed_key(sequence)] * added)
            if isinstance(event.transcript, MessageCompleted):
                anchor = self.stream_anchors.anchor(event.turn, event.transcript.message_id)
                if not self._has_intervening_other_agent_block(event, anchor, sequence):
                    self._place_last(message_key(anchor, sequence))

    def _has_intervening_other_agent_block(
        self, event: RenderEvent, anchor: object, sequence: int
    ) -> bool:
        """Keep a completed Core reply at completion order when side/subagent turns intervened (SYN-6598).

        Same-turn rows (tool calls, steers) still anchor to where streaming started so live
        blocks do not jump during single-agent turns.
        """
        if not isinstance(anchor, StreamedAfter) or anchor.sequence >= sequence:
            return False
        data = event["payload"]
        identity = event.get("turn") or data.get("id")
        turn = self.turns.get(identity)
        role = data.get("role") or (turn.role if turn is not None else event.get("actor"))
        if self._actor_for(role)[0] != "core":
            return False
        last = len(self.blocks) - 1
        return any(
            self._block_sequences[i] > anchor.sequence and self.blocks[i][0] in {"side", "agent"}
            for i in range(last)
        )

    def _place_last(self, key: int) -> None:
        """Move the newest block to `key`'s place among the blocks committed since."""
        last = len(self.blocks) - 1
        self._block_keys[last] = key
        position = bisect_right(self._block_keys, key, 0, last)
        if position == last:
            return
        for items in (self.blocks, self._block_sequences, self._block_keys):
            items.insert(position, items.pop())

        def moved(index: int) -> int:
            if index == last:
                return position
            return index + 1 if index >= position else index

        self.tool_indices = {tool: moved(block) for tool, block in self.tool_indices.items()}
        self._tool_keys = {moved(block): tool for block, tool in self._tool_keys.items()}
        self.effect_indices = {effect: moved(block) for effect, block in self.effect_indices.items()}
        self._effect_by_block = {moved(block): effect for block, effect in self._effect_by_block.items()}
        self._sequence_blocks = {seq: moved(block) for seq, block in self._sequence_blocks.items()}
        self.tools_by_block = {moved(block): tool for block, tool in self.tools_by_block.items()}
        self.tool_links = {moved(block): link for block, link in self.tool_links.items()}
        self.tool_files = {moved(block): paths for block, paths in self.tool_files.items()}
        self._rendered = {moved(block): rendered for block, rendered in self._rendered.items()}
        self.protected_tools = {moved(block) for block in self.protected_tools}
        self._dirty = min(self._dirty, position)

    def _observe(self, event: RenderEvent) -> None:
        kind = event.kind
        data = event["payload"]
        identity = event.get("turn") or data.get("id")
        turn = self.turns.get(identity)
        role = data.get("role") or (turn.role if turn is not None else event.get("actor"))
        if event.transcript is not None:
            self._observe_transcript(event)
        elif kind == EventKind.WIRE_REFUSED:
            self._add("error", "wire_refused", data["label"])
        elif kind == EventKind.NODE_OPENED:
            node = data["node"]
            opened_by = None
            if data.get("opened_by_turn") and data.get("tool_id"):
                opened_by = ToolAnchor(event["run"], data["opened_by_turn"], data["tool_id"])
            self.nodes[node] = NodePresentation(data["class"], opened_by)
        elif kind == EventKind.TURN_RESERVED:
            self._side_recaps.turn_boundary(role)
            cause = event.get("cause_ref") or {}
            self.turns[identity] = TurnPresentation(
                role,
                data.get("output_contract") in {"advice_json", "file_json"},
                cause.get("kind") == "input",
            )
            if role == "manager" and (effect := self._approval_sources.get(event.get("cause"))) is not None:
                self._approval_notice_turns[identity] = effect
        elif kind == EventKind.TOOL_APPROVAL_PENDING:
            self._approval_sources[event["seq"]] = data["effect_id"]
        elif self.core_only and kind == EventKind.TERMINAL_COMMAND:
            return
        elif kind == EventKind.TERMINAL_COMMAND and data.get("summary", "").split(" ", 1)[
            0
        ] in ("/model", "/providers"):
            text = data["summary"] + (
                "   " + data["outcome"] if data.get("outcome") else ""
            )
            self._add("setting", "", text)
        elif (
            kind == EventKind.CORE_STEER_REQUESTED
            and not data.get("source")
            and data.get("operation") not in self.slash_steers
        ):
            self._add("user", "You", data.get("summary"))
        elif kind == EventKind.INPUT_RECEIVED:
            change = event.get("history_change")
            block = change["upsert"] if change and change["upsert"] else data
            text = input_text(block["parts"])
            if isinstance(input_id := data.get("id"), str):
                self.input_texts[input_id] = text
            if data.get("delivery") == "turn_only" and (
                data.get("from") != "owner" or data.get("operation") in self.slash_steers
            ):
                return
            self._add("user", "You", text)
        elif kind in INPUT_TERMINAL_KINDS:
            preview = self.input_texts.pop(data.get("id"), None)
            if kind == EventKind.INPUT_WITHDRAWN:
                withdrawn = InputWithdrawn.decode(data)
                detail = withdrawn.reason if preview is None else f"{withdrawn.reason} · {preview}"
                self._add("status", withdrawn.speaker, detail)
        elif kind in {
            EventKind.TERMINAL_COMMAND,
            EventKind.USER_MESSAGE,
            EventKind.USER_STEER,
        }:
            if kind == EventKind.TERMINAL_COMMAND and data.get("summary", "").startswith(
                "/steer "
            ):
                self.slash_steers.add(data.get("operation"))
            self._add("user", "You", data.get("summary"))
        elif kind == EventKind.SIDE_RECOMMENDATION and not self.core_only:
            self._add("side", "Side agent", data.get("summary"))
        elif kind == EventKind.AGENT_UI_CHANGED and (event.get("actor_ref") or {}).get("kind") == "agent":
            if data["action"] == "notice":
                self._add("status", "Agent notice", data["text"])
            elif data["action"] == "checklist":
                self.checklists[event.turn] = tuple(TaskPhase(item["state"]) for item in data["items"])
        elif kind == EventKind.SOURCE_FACT and (job := job_notice(event)) is not None:
            source = (data["plugin"], job.identity)
            if self._job_states.get(source) != job.state:
                self._job_states[source] = job.state
                self._add("error" if job.state in {"failed", "timed_out", "launch_failed"} else "status",
                          "Job", job.notice)
        elif kind == EventKind.AGENT_NOTICE:
            self._side_recaps.delivered(data.get("from"))
            # notify_user: a passive row naming the agent; no bell.
            warning = data["level"] == "warning"
            label = "warning" if warning else "notice"
            text = data["text"]
            committed_at = event.get("at")
            if isinstance(committed_at, str) and committed_at.endswith("Z"):
                stamp = datetime.fromisoformat(committed_at).astimezone(timezone.utc).strftime("%H:%M:%S UTC")
                label = f"{label} · {stamp}"
            if data["from"] == "manager" and (effect := self._approval_notice_turns.get(identity)) is not None:
                if (decision := self.effect_decisions.get(effect)) is not None:
                    text = self._approval_notice_result(decision)
                else:
                    self._approval_notices.setdefault(effect, []).append(event["seq"])
            self._add(
                "agent-warning" if warning else "agent-notice",
                f"◆ {self._actor_for(data['from'])[1]} {label}",
                text,
            )
        elif kind == EventKind.WAKE_FIRED:
            trigger = data["trigger"]
            if trigger.get("signal"):
                cause = trigger["signal"]["kind"]
                if data["role"] == "manager" and cause == "tool.approval_pending":
                    if (effect := self._approval_sources.get(trigger["signal"]["seq"])) is not None:
                        self._approval_sources[event["seq"]] = effect
            elif trigger.get("monitor"):
                cause = f"monitor {trigger['monitor']['monitor']['id']}"
            else:
                cause = "deadline"
            if not self.core_only:
                # The native scheduler's recurring cadence is operational trace data.
                if data["key"] == "cadence" and "deadline" in trigger:
                    return
                self._add("status", "", f"{self._actor_for(data['role'])[1]} woken · {cause}")
        elif kind == EventKind.MONITOR_FIRED and not self.core_only:
            owner = self._actor_for(data["owner"])[1]
            evidence = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}
            label = data.get("disposition_label") or evidence.get("disposition_label") or data["condition"]["type"]
            self._add("status", "", f"{owner} monitor {data['monitor_id']} fired · {label}")
        elif kind == EventKind.AGENT_PROFILE_APPLIED and not self.core_only:
            by = data["by"]
            who = by.get("name") or by["kind"]
            self._add("status", "", f"Agent profile v{data['version']} applied · {data['change']['op']} by {who}")
        elif kind == EventKind.APPROVAL_GRANT_SET:
            what = data.get("tool") if data.get("rule") == "tool" else "everything"
            self._add("error", "Auto-approve", f"Approving {what} for this session · /approvals stop")
        elif kind == EventKind.APPROVAL_GRANT_CLEARED:
            why = "runtime restarted" if data.get("reason") == "restart" else "stopped"
            self._add("status", "Auto-approve", f"Off · {why} · cards wait for you again")
        elif kind == EventKind.PROVIDER_PAUSED:
            self._add("error", "Provider paused", f"{data['provider']} · {data['reason']} — turns waiting")
        elif kind == EventKind.PROVIDER_RESUMED:
            self._add("status", "Provider resumed", f"{data['provider']} · {data['reason']}")
        elif kind == EventKind.ADVISOR_REVIEW_FINISHED and data["message_seq"] is not None:
            self._add("status", "Advisor", f"Queued for Core · message #{data['message_seq']}")
        elif kind == EventKind.ADVISOR_REVIEW_INCOMPLETE:
            self._add("error", "Advisor", f"Review incomplete · {data['review_id']}")
        elif kind == EventKind.ADVISOR_HANDOFF_INCLUDED:
            self._add("status", "Advisor", f"Included in Core’s request #{data['request_seq']}")
        elif kind == EventKind.ADVISOR_HANDOFF_RESOLVED:
            disposition = data["disposition"].replace("_", " ").capitalize()
            self._add("status", "Core", f"{disposition} · message #{data['message_seq']}")
        elif kind == EventKind.ADVISOR_DECISION_ADVANCED:
            self._add("status", "Core", f"Advance recorded · {data['decision_id']}")
        elif kind == EventKind.ADVISOR_DECISION_BLOCKED:
            reason = data["reason"]
            text = {
                "deadline_expired": "Review expired",
                "evidence_stale": "Review evidence stale",
                "advisor_abstained": "Advance pending · Advisor abstained",
            }.get(reason, f"Advance pending · {reason.replace('_', ' ').capitalize()}")
            self._add("status", "Core", text)
        elif kind == EventKind.AGENT_MESSAGE:
            self._side_recaps.delivered(data.get("from"))
            style, sender = self._actor_for(data.get("from"))
            recipient = data.get("to")
            addressed_to_you = recipient in {"owner", "user"}
            if style == "side" and (not self.core_only or addressed_to_you):
                destination = "You" if addressed_to_you else self._actor_for(recipient)[1]
                self._add(style, f"{sender} → {destination}", data.get("summary"))
        elif self.core_only and kind in {
            EventKind.CORE_NOTIFICATION_REQUESTED, EventKind.NOTIFICATION_REQUESTED,
            EventKind.CORE_USER_NOTIFIED,
        }:
            self._add("side", "Side agent → You", data.get("summary"))
        elif kind == EventKind.CONFIG_CHANGED and data["field"] == "model" and not self.core_only:
            scope, model = data["scope"], data["to"]
            self._add(
                "status",
                self._actor_for(scope["role"])[1],
                "Model · " + " ".join(filter(None, (model["model"] or "provider default", model["effort"]))),
            )
        elif kind == EventKind.CONTEXT_COMPACTED and (
            not self.core_only or self._actor_for(role)[0] == "core"
        ):
            before, after = data["estimated_tokens_before"], data["estimated_tokens_after"]
            self._add("divider", "", f"Context compacted · {before:,}→{after:,} tokens")
        elif is_file_edit(event):
            if kind == EventKind.EFFECT_PROPOSED:
                self._add("user", "You", data.get("summary"))
            elif self._show_turn(identity, role):
                self._add("error", "Edit rejected", data.get("fault"))
        elif kind == EventKind.EFFECT_PROPOSED:
            effect = data.get("effect")
            target = approvals.effect_target_label(data.get("target"))
            if effect:
                self._auto_completed_effects.discard(effect)
                if target:
                    self.effect_targets[effect] = target
                if event.turn:
                    self._effect_turns[effect] = event.turn
            self._set_effect(effect, "approval", "Approval required", target or effect)
        elif kind in {EventKind.EFFECT_APPROVED, EventKind.EFFECT_DENIED} or (
            kind in approvals.DECISION_EVENT_KINDS and self._show_turn(identity, role)
        ):
            decision = approvals.decision(event, self.effect_targets)
            effect = data.get("effect") if kind in {EventKind.EFFECT_APPROVED, EventKind.EFFECT_DENIED} else None
            path = approvals.effect_target_label(decision.path) or decision.path
            if effect:
                self._auto_completed_effects.discard(effect)
                if path:
                    self.effect_targets[effect] = path
                if event.turn:
                    self._effect_turns.setdefault(effect, event.turn)
                self.effect_decisions[effect] = decision
                self._settle_approval_notices(decision)
            detail = decision.detail()
            if path != decision.path and decision.path:
                detail = detail.replace(decision.path, path, 1)
            decision_style = "muted" if decision.auto_approved else "status"
            self._set_effect(effect, decision_style, decision.verdict, detail)
        elif kind in {
            EventKind.EFFECT_SUCCEEDED,
            EventKind.EFFECT_REFUSED,
            EventKind.EFFECT_IN_DOUBT,
            EventKind.EFFECT_RECONCILED,
        }:
            effect = data.get("effect")
            status = {
                EventKind.EFFECT_SUCCEEDED: "Effect completed",
                EventKind.EFFECT_REFUSED: "Effect refused",
                EventKind.EFFECT_IN_DOUBT: "Effect unresolved",
                EventKind.EFFECT_RECONCILED: {
                    "succeeded": "Effect completed",
                    "refused": "Effect refused",
                    "definitely_absent": "Approved",
                }.get(data.get("result"), "Effect unresolved"),
            }[kind]
            target = approvals.effect_target_label(self.effect_targets.get(effect, effect))
            decision = self.effect_decisions.get(effect) if effect else None
            if effect and event.turn:
                self._effect_turns.setdefault(effect, event.turn)
            if status == "Effect completed" and decision is not None and decision.verdict == "Approved":
                subject = f"{target} · approved by {decision.actor}" if target else f"approved by {decision.actor}"
            elif status == "Approved" and decision is not None:
                subject = decision.detail()
            else:
                subject = target
            if status == "Effect refused" and not data.get("refusal") and data.get("detail") == "target_already_exists":
                subject = f"{subject} · File already exists" if subject else "File already exists"
            if status == "Effect completed":
                effect_style = "muted"
                if effect and decision is not None and decision.auto_approved:
                    self._auto_completed_effects.add(effect)
                elif effect:
                    self._auto_completed_effects.discard(effect)
            else:
                effect_style = "status"
                if effect:
                    self._auto_completed_effects.discard(effect)
            self._set_effect(effect, effect_style, status, _with_refusal(subject, data.get("refusal")))
        elif (
            kind == EventKind.SIDE_INTERVENTION_UNRESOLVED
            and not self.core_only
            and self._show_turn(identity, role)
        ):
            reason = data.get("reason") or data.get("outcome")
            self._add("error", "Side agent intervention unresolved", reason)
        elif kind == EventKind.ADVICE_COMPLETED:
            # A failed advice job is a side agent's advice that never reached Core or the
            # user (SYN-6469): always visible, with its typed reason. Done jobs stay silent.
            if (data.get("state") == ADVICE_JOB_FAILED and data.get("reason") not in {ADVICE_CANCEL_REQUESTED, "advisor_review_incomplete"}
                    and not self.core_only):
                self._add("error", "Side agent intervention unresolved", data.get("reason"))
        elif kind == EventKind.AGENT_MESSAGE_REFUSED and not self.core_only:
            self._add("error", "Agent message refused", data.get("reason") or data["refusal"]["code"])
        elif kind == EventKind.APPROVAL_REFUSED:
            self._add("error", "Approval refused", data["refusal"]["code"])
        elif kind == EventKind.TURN_STEER_REFUSED:
            if data["code"] == "active_turn_not_steerable" and data.get("requeued_as"):
                self._add("status", "Message queued", "Core will read it on its next turn")
            else:
                requeued = " · requeued as a message" if data.get("requeued_as") else ""
                self._add("error", "Steer refused", data["code"] + requeued)
        elif kind == EventKind.UNKNOWN:
            self._add("status", "Unknown event", event["kind"])


    def _observe_transcript(self, event: RenderEvent) -> None:
        identity, payload = event.turn, event.transcript
        turn = self.turns.get(identity)
        role = event["payload"].get("role") or (turn.role if turn is not None else event.get("actor"))
        if isinstance(payload, TurnFinished):
            self._next_message_index.pop(identity, None)
            self._side_recaps.turn_boundary(role)
        if not self._show_turn(identity, role):
            return
        match payload:
            case MessageCompleted():
                expected = self._next_message_index.get(identity, payload.index)
                key = (identity, payload.message_id)
                # A parked Temper turn can emit another provider response. Its
                # message indices restart at zero while journal sequence and IDs
                # still distinguish its messages from the earlier response.
                if payload.index not in (0, expected) or key in self.completed_messages:
                    self._add(
                        "error", "transcript_order_violation",
                        f"Out-of-order completed message {payload.message_id} in turn {identity}"
                        f" · #{event.sequence} index {payload.index}, expected {expected}",
                    )
                    return
                self._next_message_index[identity] = payload.index + 1
                self.completed_messages.add(key)
                if turn is not None and turn.structured_output:
                    return
                style, speaker = self._actor_for(role)
                if style == "side" and (
                    is_quiet_acknowledgement(payload.text) or self._side_recaps.is_recap(role, payload.text)
                ):
                    return
                self._add(style, speaker, payload.text)
            case ReasoningSummary():
                self._add("activity", "", payload.text)
            case ToolStarted():
                self._observe_tool_start(event, payload, role)
            case ToolFinished():
                block = self.tool_indices.get((identity, payload.tool_id))
                if block is not None:
                    self._finish_tool(block, payload, event.sequence)
                elif not payload.projected:
                    # With a projected row, the tool can start before the display page.
                    self._add(
                        "error", "transcript_order_violation",
                        f"Tool {payload.tool_id} finished without a start in turn {identity}"
                        f" · #{event.sequence}",
                    )
            case FileChanged():
                block = self.tool_indices.get((identity, payload.tool_id))
                if block is not None:
                    paths = self.tool_files.get(block, ())
                    path = payload.path
                    if payload.rename_to:
                        path = f"{path} → {payload.rename_to}"
                    if len(paths) < 8 and path not in paths:
                        self.tool_files[block] = (*paths, path)
                        self._dirty = min(self._dirty, block)
            case TurnFinished():
                if items := self.checklists.pop(identity, None):
                    done = sum(state is TaskPhase.DONE for state in items)
                    self._add("status", "Agent checklist", f"{done} of {len(items)} done")
                speaker = self._actor_for(role)[1]
                if reservation := event.get("cause"):
                    speaker = f"{speaker} #{reservation}"
                match payload.outcome:
                    case TurnOutcome.CANCELLED:
                        data = event["payload"]
                        label = payload.cancelled_label
                        if data["outcome"].get("reason") == "budget" and data.get("fault"):
                            label = turn_failure_label(data)
                        self._add("status", speaker, label)
                    case TurnOutcome.FAILED:
                        self._add("error", speaker, turn_failure_label(event["payload"]))
                    case TurnOutcome.UNKNOWN:
                        self._add("status", speaker, "Turn outcome · ?")

    def _observe_tool_start(self, event: RenderEvent, start: ToolStarted, role) -> None:
        identity = event.turn
        block = self._start_tool(identity, start.tool_id, start.target, event.sequence)
        if (run := event.get("run")) is not None:
            anchor = ToolAnchor(run, identity, start.tool_id)
            node = self.nodes.get(role)
            parent = (
                ToolAnchor(run, identity, start.parent_tool_id)
                if start.parent_tool_id else (node.opened_by if node is not None else None)
            )
            self.tool_links[block] = (anchor, start.tool_kind, parent)
        if start.pinned:
            self.protected_tools.add(block)
        if start.finish is not None:
            self._finish_tool(block, start.finish, event.sequence)

    def _start_tool(self, identity, tool_id, target, sequence):
        key = (identity, tool_id)
        if key in self.tool_indices:
            raise ValueError(f"Duplicate tool start {tool_id} in turn {identity}")
        block = len(self.blocks)
        self.tool_indices[key] = block
        self._tool_keys[block] = key
        self.blocks.append(("tool", "", [target]))
        self.tools_by_block[block] = identity, {
            "target": target, "state": "running", "exit_code": None,
            "duration_ms": None, "preview": (), "omitted_lines": 0,
        }, sequence
        return block

    def _finish_tool(self, block, finish: ToolFinished, sequence) -> None:
        self._dirty = min(self._dirty, block)
        identity, tool, _ = self.tools_by_block[block]
        if finish.retained:
            self.protected_tools.add(block)
        self.tools_by_block[block] = identity, {
            "target": tool["target"], "state": finish.outcome,
            "exit_code": finish.exit_code, "duration_ms": finish.duration_ms,
            "preview": finish.preview, "omitted_lines": finish.omitted_lines,
        }, sequence

    def _live_rows(self, live_transcript, width):
        pending = {}
        live: dict[tuple[int, str, str], LiveMarkdown] = {}
        if live_transcript is None:
            self._live_markdown = live
            return pending
        streams = [
            (stream.order, identity, stream, "message")
            for (identity, _), stream in live_transcript.messages.items()
        ] + [
            (stream.order, identity, stream, "reasoning")
            for (identity, _), stream in live_transcript.reasoning.items()
        ]
        for _, identity, stream, kind in sorted(streams):
            turn = self.turns.get(identity)
            role = turn.role if turn else None
            if not live_transcript.visible(identity) or not self._show_turn(identity, role):
                continue
            if kind == "message" and turn is not None and turn.structured_output:
                continue
            style, speaker = self._actor_for(role) if kind == "message" else ("activity", "")
            # A side stream longer than a few bytes can no longer be `ok`: skip the join.
            if style == "side" and stream.offset <= 8 and may_become_quiet_acknowledgement("".join(stream.parts)):
                continue
            if style == "side" and self._side_recaps.may_be_recap(role, stream.parts):
                continue
            for index, parts in self._live_segments(stream):
                block = (style, speaker, parts)
                key = index, style, speaker
                state = self._live_markdown.get(key)
                prose = min(width, self.prose_width)
                if state is None or state.width != prose or state.code_width != width:
                    state = LiveMarkdown(prose, width)
                live[key] = state
                pending.setdefault(index, []).append(self._render_block(index, block, state, width))
        self._live_markdown = live
        return pending

    def _live_segments(self, stream):
        """Split a live stream at every committed block that arrived while it grew."""
        segments = []
        start = 0
        # Deltas arrive in long runs after the same block: place each run once, so a
        # long stream costs a C-level scan per frame, not a bisect per delta (SYN-6443).
        for after, run in groupby(stream.part_after[: len(stream.parts)]):
            end = start + len(list(run))
            index = bisect_right(self._block_keys, live_key(max(after, stream.after)))
            if segments and segments[-1][0] == index:
                segments[-1][1].extend(stream.parts[start:end])
            else:
                segments.append((index, stream.parts[start:end]))
            start = end
        return segments

    @property
    def rewrapping(self) -> bool:
        """True while some blocks still show rows wrapped for an earlier width."""
        return self._stale > 0

    @property
    def retained(self) -> bool:
        """True when the last `rows()` call cold-painted or caught up old blocks.

        Those rows stay held across frames; the frame-loop owner may exempt them from
        full GC passes (`terminal_viewport.retain_rows`). `rows()` itself never does.
        """
        return self._retained

    def rows(
        self, width: int, rewrap_limit: int | None = None, *, live_transcript=None,
        activity_groups=(), rewrap_from: int | None = None, viewport_rows: int | None = None,
        active_approval: str | None = None, consolidate_tools: bool = False,
        expanded_auto_groups: frozenset[str] = frozenset(),
    ):
        """Styled rows for every visible block, reusing rows of unchanged blocks.

        After a width change, re-wrapping a long history at once stalls the frame,
        and so does the first paint of a long session. With `rewrap_limit`, at most
        that many blocks whose content is unchanged, or never rendered, are rendered
        per call, visible blocks first; deferred ones keep their earlier-width rows, or
        a cheap unstyled draft of their text (the painter clips both), until later calls
        catch up. Never-rendered blocks older than a draft window take no rows at all
        until then, so the first paint does not visit the whole history. Blocks whose content changed always render. Without a limit the result is exact.

        Only blocks within `_DEMAND_SCREENS` screens of `viewport_rows` around the
        viewport (the bottom, or the `rewrap_from` block) catch up; older stand-ins wait
        until the viewport nears them, so idle frames render nothing.
        """
        screen = viewport_rows or _VIEWPORT_ROWS
        width = max(1, width)
        if active_approval != self._active_approval:
            for effect in (self._active_approval, active_approval):
                if effect is not None and (block_index := self.effect_indices.get(effect)) is not None:
                    self._dirty = min(self._dirty, block_index)
            self._active_approval = active_approval
        frame = self._frame
        groups = tuple(activity_groups)
        overlays = self._live_rows(live_transcript, width)
        active_tools = {
            self.tool_indices[key]: stream
            for key, stream in live_transcript.tools.items()
            if key in self.tool_indices and live_transcript.visible(key[0])
        } if live_transcript else {}
        live_start = min(min(overlays, default=len(self.blocks)), min(active_tools, default=len(self.blocks)))
        start = min(self._dirty, frame.count, live_start)
        if self._live_start is not None:
            start = min(start, self._live_start)
        reusable = start
        # Stand-ins outside the settled viewport stay deferred on a tail append.
        # Revisiting them on every keystroke makes a chat slower as history grows.
        viewport = (rewrap_from, screen)
        retain_deferred = (
            self._pending and not self._stale and rewrap_limit is not None
            and frame.width == width and viewport == self._viewport and start >= frame.count
        )
        self._viewport = viewport
        resizing = frame.width != width or (self._pending and not retain_deferred)
        if resizing:
            start = 0
        anchor = (
            None if rewrap_from is None
            else self._sequence_blocks.get(
                rewrap_from, bisect_left(self._block_keys, committed_key(rewrap_from))
            )
        )
        demand = self._demand(frame, anchor, screen)
        # Catch-up renders (blocks the previous frame already held, content unchanged)
        # run in viewport-priority order and stop once the frame has spent its catch-up
        # time; appended or changed blocks always render.
        self._catch_up = (frame.count, perf_counter() + _CATCH_UP_SECONDS)
        self._caught_up = 0
        cold, deferred = self._deferred(width, rewrap_limit, anchor, demand) if resizing else (0, ())
        deferred = set(deferred)
        if cold > live_start:
            # Live rows anchor inside the cold range: those blocks draft as before.
            deferred = {*deferred, *range(live_start, cold)}
            cold = live_start
        self._live_start = live_start if overlays or active_tools else None
        seam = max(cold, max(deferred, default=-1) + 1)
        # Catch-up at an unchanged width renders only the head below the seam; the
        # blocks from the seam up keep their rows, spliced back in when the state the
        # seam block's rows depend on (rows above it, previous style) is unchanged.
        splice = (
            max(seam, self._seam) if resizing and not groups and not consolidate_tools and self._seam is not None
            and frame.width == width else None
        )
        if splice is not None and not (
            0 < splice < reusable and frame.checkpoints[splice][0] > 0
            and self._block_sequences[splice - 1] != self._block_sequences[splice]
        ):
            splice = None
        if not retain_deferred:
            self._seam = seam
        if splice is not None:
            earlier = frame.detach()
            previous_style = frame.checkpoints[0][1]
        else:
            row_start, previous_style = frame.checkpoints[start]
            frame.rewind(start, row_start)
        frame.width = width
        rows = frame.rows
        if start < cold:
            # Never-rendered blocks below the budget take no rows and no per-block work
            # this frame: positions are recorded in bulk, rows arrive as frames catch up.
            frame.blocks.extend(zip(self._block_sequences[start:cold], repeat(None)))
            frame.checkpoints.extend(repeat((len(rows), previous_style), cold - start))
            start = cold
            # The first rendered block keeps the separator a cold predecessor will need.
            lead = not rows and any(block[2] and "".join(block[2]).strip() for block in self.blocks[max(0, cold - 1):cold])
            previous_style = self.blocks[cold - 1][0] if lead else previous_style
        else:
            lead = False
        stop = len(self.blocks) if splice is None else splice
        for index in range(start, stop):
            previous_style, lead = self._emit_block(
                index, frame, width, previous_style, lead, overlays, deferred, active_tools,
            )
        if splice is not None:
            _, style = earlier.checkpoints[splice]
            resume = splice
            if len(rows) and style == previous_style:
                frame.splice(earlier, splice, reusable)
                previous_style = frame.checkpoints[-1][1]
                resume = reusable
            for index in range(resume, len(self.blocks)):
                previous_style, lead = self._emit_block(
                    index, frame, width, previous_style, lead, overlays, deferred, active_tools,
                )
        for style, live_rows in overlays.get(len(self.blocks), ()):
            previous_style = _extend_rows(rows, previous_style, style, live_rows)
        self._dirty = len(self.blocks)
        if not retain_deferred:
            self._pending = cold + len(deferred)
        low, high = self._demand(frame, anchor, screen)
        self._stale = sum(low <= index < high for index in deferred) + max(0, min(cold, high) - low)
        self._retained = bool(cold or self._caught_up)

        if groups or consolidate_tools:
            projected, self.block_rows, self.tool_rows, self.activity_group_rows = grouped_frame(
                frame, groups, width,
                consolidate_tools=consolidate_tools,
                expanded_auto_groups=expanded_auto_groups,
            )
            self._overlay = projected
            return projected
        self._overlay = None
        self.block_rows, self.tool_rows = frame.block_rows, frame.tool_rows
        self.activity_group_rows = {}
        return RowPrefix(rows)

    def _emit_block(self, index, frame, width, previous_style, lead, overlays, deferred, active_tools):
        """Append block `index`'s rows and position records to `frame`."""
        rows = frame.rows
        block = self.blocks[index]
        for style, live_rows in overlays.get(index, ()):
            previous_style = _extend_rows(rows, previous_style, style, live_rows)
        parts = block[2]
        rendered = self._rendered.get(index)
        token = self._validity(index, block)
        if index in deferred:
            if rendered is None:
                draft = (block[0], ()) if self._is_suppressed_approval(index, block[0]) else _draft_block(block)
                rendered = _RenderedBlock(
                    block, len(parts), False, None, token, *draft,
                )
                self._rendered[index] = rendered
        elif rendered is None or not rendered.matches(block, len(parts), False, width, token):
            rendered = _RenderedBlock(
                block, len(parts), False, width, token,
                *self._render_block(index, block, None, width),
            )
            self._rendered[index] = rendered
        start_row = len(rows)
        if (active := active_tools.get(index)) is not None:
            _, tool, sequence = self.tools_by_block[index]
            preview_rows = tool_rows(
                {**tool, "preview": "".join(active.parts).splitlines()},
                width, sequence, self.tool_files.get(index, ()),
            )
            previous_style = _extend_rows(rows, previous_style, "tool", tuple(Row(*row) for row in preview_rows), lead)
        else:
            previous_style = _extend_rows(rows, previous_style, rendered.style, rendered.rows, lead)
        lead = lead and start_row == len(rows)
        sequence = self._block_sequences[index]
        key = self._tool_keys.get(index)
        if start_row < len(rows):
            frame.set_block(sequence, start_row, len(rows))
            content_start = start_row + 1 if rows[start_row].style == "blank" else start_row
            if key is not None:
                frame.tool_rows[key] = content_start
                if link := self.tool_links.get(index):
                    anchor, kind, parent = link
                    _, tool, _ = self.tools_by_block[index]
                    success = (
                        tool["state"] == ToolOutcome.COMPLETED and tool["exit_code"] in (None, 0)
                        and index not in self.tool_files and index not in self.protected_tools
                    )
                    settled = (
                        tool["state"] == ToolOutcome.COMPLETED and tool["exit_code"] in (None, 0)
                        and index not in self.protected_tools
                    )
                    frame.set_tool(index, ToolRows(anchor, parent, kind, success, content_start, len(rows), settled=settled))
            elif (
                (effect := self._effect_by_block.get(index)) is not None
                and effect in self._auto_completed_effects
            ):
                frame.set_auto_effect(
                    index, AutoEffectRows(self._effect_turns.get(effect), content_start, len(rows))
                )
        frame.blocks.append((sequence, key))
        frame.checkpoints.append((len(rows), previous_style))
        return previous_style, lead

    def tool_at(self, row):
        anchor = self.viewport_anchor(row)
        if anchor is None:
            return None
        index = bisect_left(self._block_keys, committed_key(anchor[0]))
        if index >= len(self._block_sequences) or self._block_sequences[index] != anchor[0]:
            return None
        key = self._tool_keys.get(index)
        return key if self.tool_rows.get(key) == row else None

    def follow_group(self, key, groups):
        tools = self._frame.group_tools(groups)
        for group, _, _, members in group_members(tools, groups):
            anchor = group.anchor or min(members, key=lambda tool: tool.start).anchor
            if (anchor.turn, anchor.tool_id) == key:
                return (key, *((tool.anchor.turn, tool.anchor.tool_id) for tool in members
                               if tool.anchor != anchor))
        return (key,)

    def viewport_anchor(self, offset):
        index = self._overlay.base_index(offset) if self._overlay is not None else offset
        while (sequence := self._frame.anchor_at(index)) is not None:
            if (span := self.block_rows.get(sequence)) is not None:
                start, stop = span
                return sequence, min(offset, stop - 1) - start
            original_start, _ = self._frame.block_rows[sequence]
            index = self._overlay.previous_visible_base(original_start - 1)
        return None

    def _demand(self, frame, anchor, screen):
        """Block range `[low, high)` within `_DEMAND_SCREENS` screens of the viewport.

        Positions come from `frame`; blocks past its end are new and in demand when the
        range reaches the end. Leading blocks without rows join only once the range
        reaches the top row.
        """
        count = len(self.blocks)
        marks = frame.checkpoints
        known = min(frame.count, count)
        if known == 0:
            return 0, count
        total = marks[known][0]
        top = marks[anchor][0] if anchor is not None and anchor < known else max(0, total - screen)
        reach = _DEMAND_SCREENS * screen
        row_offset = itemgetter(0)
        low = bisect_right(marks, top - reach, 1, known + 1, key=row_offset) - 1
        high = bisect_left(marks, top + screen + reach, 0, known, key=row_offset)
        return low, count if high >= known else high

    def _deferred(self, width, budget, anchor, demand):
        """Blocks kept on stand-in rows this frame: `(cold, deferred)`.

        `cold` counts the leading blocks never rendered that miss both the budget and the
        draft window; they are left out of the frame whole, so a first paint costs the
        budget plus the window, not the history.
        `deferred` holds the other blocks that keep earlier-width or draft rows.
        """
        if budget is None:
            return 0, ()
        deferred = set()
        count = len(self.blocks)
        # Every block below the lowest rendered index has never been rendered.
        floor = min(self._rendered, default=count)
        low, high = demand
        if anchor is None:
            ascending, descending = (), range(count - 1, -1, -1)
        else:
            ascending, descending = range(anchor, count), range(anchor - 1, -1, -1)
        for index in ascending:
            if index >= high:
                self._defer(index, width, 0, deferred)
            else:
                budget = self._defer(index, width, budget, deferred)
        window = _DRAFT_WINDOW
        for index in descending:
            if index < low:
                # Out of the viewport's reach: never-rendered blocks stay cold, the rest
                # keep their stand-in rows, and none of them cost render work.
                if index < floor:
                    return index + 1, deferred
                self._defer(index, width, 0, deferred)
                continue
            if budget <= 0 and index < floor:
                # Draft a screenful-plus below the rendered tail so a short tail still
                # fills the viewport; everything older stays cold.
                if window <= 0:
                    return index + 1, deferred
                window -= 1
            budget = self._defer(index, width, budget, deferred)
        return 0, deferred

    def _defer(self, index, width, budget, deferred):
        block = self.blocks[index]
        rendered = self._rendered.get(index)
        if rendered is not None and (
            rendered.width == width
            or not rendered.same_content(block, len(block[2]), False, self._validity(index, block))
        ):
            return budget
        # Never rendered (a first paint), or unchanged content wrapped for another width.
        if budget > 0:
            held, deadline = self._catch_up
            if index < held and self._caught_up and perf_counter() > deadline:
                deferred.add(index)
                return 0
            # Render now, in priority order; the frame below reuses these rows.
            token = self._validity(index, block)
            self._rendered[index] = _RenderedBlock(
                block, len(block[2]), False, width, token,
                *self._render_block(index, block, None, width),
            )
            self._caught_up += 1
            return budget - 1
        deferred.add(index)
        return budget

    def _is_suppressed_approval(self, index: int, style: str) -> bool:
        return (
            style == "approval"
            and self._active_approval is not None
            and self._effect_by_block.get(index) == self._active_approval
        )

    def _validity(self, index, block):
        """Inputs besides the block itself that its rows depend on."""
        if block[0] == "tool":
            _, tool, sequence = self.tools_by_block[index]
            return sequence, tool, self.tool_files.get(index)
        if block[0] == "approval":
            return self._is_suppressed_approval(index, block[0])
        return None

    def _render_block(self, index, block, live: LiveMarkdown | None, width):
        """Return style and rows for one block; `live` carries a streaming block's state."""
        style, speaker, parts = block
        if self._is_suppressed_approval(index, style):
            return style, ()
        text = "".join(parts)
        if not text.strip():
            return style, ()
        if style == "tool":
            _, tool, sequence = self.tools_by_block[index]
            return style, tuple(Row(*row) for row in tool_rows(tool, width, sequence, self.tool_files.get(index, ())))
        prose = min(width, self.prose_width)
        if style == "divider":
            label = f"── {text} "
            if _cells_of(label) >= prose:
                return style, tuple(Row("muted", line) for line in _wrapped(text, prose))
            return style, (Row("muted", label + "─" * (prose - _cells_of(label))),)
        if style == "activity":
            # Every reasoning line carries the marker, not only the first; a copy drops it.
            marked = "\n".join(_REASONING_MARKER + line for line in text.split("\n"))
            if live is not None:
                rows = live.wrap("muted", marked)
            else:
                rows = tuple(Row("muted", line) for line in wrap_sourced(marked, prose))
            return style, without_marker(rows, _REASONING_MARKER)
        elif self.core_only:
            prefix = f"{speaker} · " if style in {"approval", "status", "error", "muted", "agent-notice", "agent-warning"} and speaker else ""
        else:
            prefix = f"{speaker} › " if speaker else "› "
        plain = "muted" if style in {"setting", "activity"} else style
        if self.core_only and style in {"core", "side", "agent"}:
            settled, tail = live.settle(text) if live is not None else (text, "")
            if live is not None and live.open_fence:
                # The open fence's code wraps at the pane width, the prose above it does not.
                cut = live.fence_start - len(settled)
                return style, _with_tail(
                    style, _settled_rows(style, plain, prefix + settled, width, prose),
                    live.wrap(plain, prefix + tail[:cut].removesuffix("\n"), gutter=prefix)
                    if tail[:cut].strip() else (),
                ) + live.wrap(plain, tail[cut:], TailPart.CODE)
            if live is not None:
                tail = _visible_table_tail(tail)
                text = settled + tail
            if _MARKDOWN_SYNTAX.search(settled):
                rows = [Row(style, line) for line in _markdown_block_rows(settled, width, prose)]
                if tail.strip():
                    if rows:
                        rows.append(Row(style, ""))
                    rows.extend(live.wrap(plain, prefix + tail, gutter=prefix))
                return style, tuple(rows)
        if live is not None:
            return style, live.wrap(plain, prefix + text, gutter=prefix)
        rows = tuple(Row(plain, line) for line in wrap_sourced(text, prose, prefix))
        if style == "user":
            return style, _collapsed(rows, self._block_sequences[index], prose)
        return style, rows



@lru_cache(maxsize=128)
def _settled_rows(style, plain, settled, width, prose):
    """Rows of a live block's settled text above an open fence (unchanged while it grows)."""
    if _MARKDOWN_SYNTAX.search(settled):
        return tuple(Row(style, line) for line in _markdown_block_rows(settled, width, prose))
    if not settled.strip():
        return ()
    return tuple(Row(plain, line) for line in wrap_sourced(settled.rstrip("\n"), prose))


# Painted before every reasoning line; never copied.
_REASONING_MARKER = "· "


# A long prompt or paste shows this many rows, then a counted row that names its
# event: `/event N` shows the whole input (the tool preview's expand mechanism).
_PROMPT_PREVIEW_ROWS = LIMITS.prompt_preview_rows


def _collapsed(rows, sequence, width):
    hidden = len(rows) - _PROMPT_PREVIEW_ROWS
    if hidden <= 1:
        # Hiding one row behind a one-row note saves nothing.
        return rows
    note = Row("muted", fit_cells(f"  +{hidden} lines (expand: /event {sequence})", width))
    return rows[:_PROMPT_PREVIEW_ROWS] + (note,)


def _with_tail(style, rows, tail_rows):
    """Settled rows, a blank row, then the tail rows (either side may be empty)."""
    if rows and tail_rows:
        return rows + (Row(style, ""),) + tail_rows
    return rows + tail_rows


# Never-rendered blocks below the frame budget that still get a one-row draft, so a
# tail of short blocks fills any terminal height on the first frame (one row each).
_DRAFT_WINDOW = LIMITS.conversation_draft_window_blocks
# Screens above and below the viewport whose blocks catch up; farther ones wait.
_DEMAND_SCREENS = LIMITS.conversation_demand_screens
# Wall-clock spent on catch-up renders per frame; at least one block always renders.
_CATCH_UP_SECONDS = LIMITS.conversation_catch_up_seconds
# Viewport height assumed when the caller does not say.
_VIEWPORT_ROWS = 50


def _draft_block(block):
    """One unstyled row standing in for a block until its first render.

    Only blocks outside the viewport are drafted, so a cold paint costs one short
    row per older block, not a Markdown render; the painter clips the row.
    """
    style, _, parts = block
    text = "".join(parts).strip()
    if not text:
        return style, ()
    plain = "muted" if style in {"setting", "activity", "divider"} else style
    # The cap only bounds the sanitize cost of the stand-in: it is wider than any pane,
    # and the painter clips the row to the pane anyway.
    first = text[:LIMITS.activity_row_chars].partition("\n")[0]
    head = Row(plain, sanitize_text(first, expand_tabs=False))
    # One row only: a stand-in for a block not yet rendered (the full render shows every
    # line), so it must not change the geometry the bounded rewrap anchors on.
    return style, (head,)


def _extend_rows(rows, previous_style, style, block_rows, lead=False):
    if not block_rows:
        return previous_style
    if (rows or lead) and not (style == previous_style and style in {"setting", "activity", "tool"}):
        rows.append(Row("blank", ""))
    rows.extend(block_rows)
    return style


class _RenderedBlock:
    """Rows rendered for one block, valid while the block and its inputs are unchanged."""

    __slots__ = ("block", "live", "part_count", "rows", "style", "token", "width")

    def __init__(self, block, part_count, live, width, token, style, rows):
        self.block = block
        self.part_count = part_count
        self.live = live
        self.width = width
        self.token = token
        self.style = style
        self.rows = rows

    def matches(self, block, part_count, live, width, token):
        return self.width == width and self.same_content(block, part_count, live, token)

    def same_content(self, block, part_count, live, token):
        """True when only the width may differ: the rows are a stale wrap of current content."""
        return (
            self.block is block
            and self.part_count == part_count
            and self.live == live
            and self.token == token
        )


_MARKDOWN_PARSER = MARKDOWN_PARSER
_settled_markdown = settled_markdown


def _visible_table_tail(tail: str) -> str:
    """Hold the unfinished data row of a recognized streaming Markdown table."""
    complete, newline, last = tail.rpartition("\n")
    if not newline or not last or "|" not in complete or "-" not in complete:
        return tail
    last_line = complete.count("\n") + 1
    for token in _MARKDOWN_PARSER.parse(tail):
        if token.type == "table_open" and token.map:
            start, end = token.map
            if start + 2 <= last_line < end:
                return complete + newline
    return tail


def conversation_rows(events, width, *, core_only=False, live_transcript=None):
    """Return styled text or Markdown segments for an ordered run history."""
    projection = ConversationProjection(
        core_only=core_only,
        stream_anchors=live_transcript.stream_anchors if live_transcript is not None else None,
    )
    for event in events:
        projection.observe(event)
    return list(projection.rows(width, live_transcript=live_transcript))


def _with_refusal(subject: object, refusal: object) -> object:
    """lane:refusecause: a refused effect's row names the adapter's typed refusal on one line."""
    if not isinstance(refusal, dict) or not isinstance(refusal.get("code"), str):
        return subject
    cause = refusal.get("cause")
    reason = refusal["code"] + (f": {cause}" if isinstance(cause, str) and cause else "")
    return f"{reason} · {subject}" if subject else reason
