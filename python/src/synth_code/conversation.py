"""Project the durable run history into terminal conversation rows."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from itertools import groupby, repeat
from operator import itemgetter
from time import perf_counter

from markdown_it.token import Token
from rich.console import Console
from rich.markdown import Markdown
from rich.segment import Segment
from rich.style import Style
from rich.theme import Theme

from . import approvals
from .account_http import FreeUsageRefusal
from .activity_grouping import AutoEffectRows, ToolAnchor, ToolRows, TurnReply, group_members
from .cells import cell_width, fit_cells, graphemes, sanitize_text
from .job_control import REFUSAL_KEY
from .file_edit_facts import is_file_edit
from .history_wire import input_text
from .job_tray import job_notice
from .labels import code_label, code_words, is_refusal, refusal_words
from .limits import LIMITS
from .live_markdown import (
    MARKDOWN_PARSER, LiveMarkdown, TailPart, cited_files, names_the_file, plain_inline, settled_markdown,
    short_target,
)
from .owner_activity import OwnerActivityProjection
from .memory_labels import memory_command_echo
from .side_message_ids import plain_side_message
from .inline_reads import InlineReads
from .tool_call_paths import ToolCallPaths
from .plugin_read_status import PluginReadStatus
from .render_types import Row, Span
from .renderer_events import (
    INPUT_TERMINAL_KINDS,
    DelegationRefusal,
    EventKind,
    FileChanged,
    InputWithdrawn,
    McpEventItem,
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
        from .policy_config import classify_policy_fault

        policy_label = classify_policy_fault(fault)
        if policy_label is not None:
            return policy_label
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


_LINK_LABEL_STYLE = frozenset({"em", "strong", "s"})


def _link_label(tokens: list[Token]) -> str | None:
    """Return a simple visible link label without interpreting paths or URLs."""
    text = []
    for token in tokens:
        if token.type in {"text", "code_inline"}:
            text.append(token.content)
        elif token.tag not in _LINK_LABEL_STYLE or token.nesting == 0:
            return None
    return "".join(text)


def _elide_repeated_link_targets(reply: Markdown) -> None:
    # Keep Rich's text fallback when the label alone cannot identify the
    # destination. Only adjust rendered tokens. Clipboard provenance uses the
    # original Markdown, including the original target syntax.
    for token in reply.parsed:
        inline = token.children
        if not inline or token.type != "inline":
            continue
        opening = None
        redundant = set()
        for index, child in enumerate(inline):
            if child.type == "link_open":
                opening = index
            elif child.type == "link_close" and opening is not None:
                target = inline[opening].attrGet("href")
                label = _link_label(inline[opening + 1:index])
                if target and label is not None and (target == label or names_the_file(label, target)):
                    redundant.update((opening, index))
                elif target and (short := short_target(target)) is not None and short != target:
                    # Rich prints `label (href)`: the file and its lines, `segments.csv:2-5`.
                    inline[opening].attrSet("href", short)
                opening = None
        if redundant:
            token.children = [child for index, child in enumerate(inline) if index not in redundant]


@lru_cache(maxsize=128)
def _markdown_rows(text: str, width: int) -> tuple[tuple[Span, ...], ...]:
    """Render styled Markdown and fit every row to the curses cell budget."""
    reply = Markdown(sanitize_text(text), hyperlinks=False)
    _elide_repeated_link_targets(reply)
    options = _MARKDOWN_CONSOLE.options.update(width=width)
    return tuple(
        fitted
        for line in _MARKDOWN_CONSOLE.render_lines(reply, options, pad=False)
        for fitted in _fit_markdown_line(line, width)
    )


def markdown_text(text: str, width: int) -> str:
    """Project a reply into a text-only pane without changing journal content."""
    if not text or width < 1:
        return ""
    rows = _markdown_rows(text, width)
    rendered = "\n".join("".join(span.text for span in row).rstrip() for row in rows)
    return rendered.strip("\n") if rendered.strip() else sanitize_text(text)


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


# A message added to a running turn (`/steer` or a turn-only input).
STEER_SPEAKER = "Steer"
STEER_QUEUED = "Steer · queued"
STEER_NOT_DELIVERED = "Steer · not delivered"

_SHIPPED_SIDE_ROLES = {"advisor": "Advisor", "manager": "Manager", "visualizer": "Visualizer"}
# Committed blocks that may split a live reply: the turn's own tool calls and inputs.
_STREAM_SPLITTERS = frozenset({"tool", "user"})
# Owner decisions on a proposal, plus the runtime settling one a newer proposal replaced.
_OWNER_DECISIONS = frozenset({EventKind.EFFECT_APPROVED, EventKind.EFFECT_DENIED, EventKind.EFFECT_SUPERSEDED})
# `effect.approval.refused` reasons; any other reason renders nothing.
_APPROVAL_REFUSED = {"stale": "request changed", "superseded": "replaced by a newer request"}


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
        self._work_start = {}
        self._pending_work = {}
        self._work_times = {}
        # qsa23 05B: Core's turn ended on its delegation. The `Waiting on …` row's block until the
        # wake turn starts, then that block is the wake turn's `Subagent results ›` heading.
        self._waiting_block: int | None = None
        self._delegated: dict[tuple[str, str], list[str]] = {}
        self._wake_headings: dict[str, tuple[int, int | None]] = {}
        self.checklists = {}
        self._job_states = {}
        self.nodes: dict[str, NodePresentation] = {}
        self.turns: dict[str, TurnPresentation] = {}
        self.effect_targets = {}
        self._denied_file_previews = approvals.DeniedFilePreviews()
        self._plugin_reads = PluginReadStatus()
        self._owner_activity = OwnerActivityProjection()
        self._call_paths = ToolCallPaths()
        self.inline_reads = InlineReads()
        self.effect_indices: dict[str, int] = {}
        self._effect_by_block: dict[int, str] = {}
        # Block of each Core turn's first reply: a turn whose calls left no tool row counts there.
        self._reply_blocks: dict[int, str] = {}
        # Workspace files a Core answer links to: a prompt that carries one never folds it away.
        self._cited_files: set[str] = set()
        # Tool call → its proposal effect, and the effects/tool rows the runtime replaced (qha31).
        self._tool_effects: dict[tuple, str] = {}
        self._superseded_effects: set[str] = set()
        # Effects whose extension access the owner revoked before they ran (`effect.invalidated`, qha43).
        self._revoked_effects: set[str] = set()
        # Revoked effects something still tried to apply: only these show `Read refused`.
        self._refused_effects: set[str] = set()
        self._replaced_tools: set[int] = set()
        self._effect_turns: dict[str, str] = {}
        self._auto_completed_effects: set[str] = set()
        self.effect_decisions: dict[str, approvals.Decision] = {}
        self._approval_sources: dict[int, str] = {}
        # The cause of the newest wake of Core, until the turn it starts is reserved.
        self._core_wake: str | None = None
        # Sender of each agent message by sequence, and the sender of the one that woke Core.
        self._message_senders: dict[int, str] = {}
        self._core_wake_sender: str | None = None
        # Steer input id → its block, while the steer waits for delivery.
        self._steer_blocks: dict[str, int] = {}
        self._approval_notice_turns: dict[str, str] = {}
        self._approval_notices: dict[str, list[int]] = {}
        self._active_approval: str | None = None
        self.slash_steers = set()
        # Input id -> its text, held until a terminal disposition, so a withdrawal shows it.
        self.input_texts: dict[str, str] = {}
        # Input id -> its "You" block, relabelled when a side agent's turn answers it.
        self._input_blocks: dict[str, int] = {}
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

    def _extension_read_label(self, effect: object) -> str | None:
        """`invoice-reconcile · read · invoices.csv` for a known extension read, never its
        `plugin-read-<hex>.json` effect name (qha43)."""
        if not isinstance(effect, str) or not (context := self._plugin_reads.context(effect)):
            return None
        if len(context) != 2:
            return None  # one part cannot say whether it is the package or the file
        package, path = context
        return f"{package} · read · {path}"

    def _name_extension_read(self, effect: object) -> None:
        if (label := self._extension_read_label(effect)) is None:
            return
        self.effect_targets[effect] = label
        block = self.effect_indices.get(effect)
        if block is not None and self.blocks[block][0] == "approval":
            self.blocks[block] = ("approval", self.blocks[block][1], [label])
            self._dirty = min(self._dirty, block)

    def _mark_replaced(self, effect: str, target: str) -> None:
        """A pending card a newer proposal for the same file replaced reads `Replaced · <file>` (qfv31)."""
        for other, block in self.effect_indices.items():
            if other != effect and self.effect_targets.get(other) == target and self.blocks[block][0] == "approval":
                self.blocks[block] = ("status", approvals.REPLACED_TITLE, [target])
                self._dirty = min(self._dirty, block)

    def _keep_effect_row(self, effect: str) -> None:
        """Leave EFFECT's current row in place; its next state takes a new row below it."""
        block = self.effect_indices.pop(effect, None)
        if block is not None:
            self._effect_by_block.pop(block, None)

    def _release_effect_row(self, effect: str, *, preserve_decision: bool = False) -> None:
        block = self.effect_indices.pop(effect, None)
        if block is None:
            return
        self._effect_by_block.pop(block, None)
        if not preserve_decision or self.blocks[block][0] == "approval":
            self.blocks[block] = ("status", "", [])
            self._dirty = min(self._dirty, block)

    def _relabel(self, block: int, speaker: str) -> None:
        style, old, parts = self.blocks[block]
        if style == "user" and old != speaker:
            self.blocks[block] = (style, speaker, parts)
            self._dirty = min(self._dirty, block)

    def _actor_for(self, role):
        return _actor(role, self.nodes.get(role))

    def _address_input(self, input_id: object, role: object) -> None:
        """Name the agent a "You" block went to when a side or subagent turn answers it."""
        if not isinstance(input_id, str) or (index := self._input_blocks.pop(input_id, None)) is None:
            return
        style, name = self._actor_for(role)
        block_style, speaker, parts = self.blocks[index]
        if style == "core" or block_style != "user":
            return
        self.blocks[index] = (block_style, f"{speaker} → {name}", parts)
        self._dirty = min(self._dirty, index)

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
        self._call_paths.note(event)
        event = render_event(event)
        before = len(self.blocks)
        self._link_tool_effect(event)
        self._observe(event)
        if event.kind == EventKind.AGENT_MESSAGE and len(self.blocks) > before:
            self.inline_reads.side(event["payload"].get("from"), sequence)
        elif event.kind == EventKind.MESSAGE_COMPLETED and getattr(self.turns.get(event.turn), "role", None) == "core":
            self.inline_reads.core(sequence)
        turn = event.turn or event["payload"].get("id")
        stamp = event.get("at")
        try:
            now = datetime.fromisoformat(stamp).timestamp() if stamp else None
        except (TypeError, ValueError, OverflowError):
            now = None
        if event.kind == EventKind.TURN_RESERVED:
            self._work_start[turn] = now
        if isinstance(event.transcript, ToolStarted):
            self._work_start.setdefault(turn, now)
            self._pending_work.setdefault(turn, []).append((turn, event.transcript.tool_id))
        elif isinstance(event.transcript, (MessageCompleted, TurnFinished)):
            start = self._work_start.pop(turn, None)
            elapsed = max(0, int(now - start)) if now is not None and start is not None else None
            calls = self._pending_work.pop(turn, ())
            for key in calls:
                self._work_times[key] = elapsed
            if (heading := self._wake_headings.get(turn)) is not None and heading[1] is None and elapsed is not None:
                # The wake turn's own time; its tool calls (if any) keep their `Worked for` row under it.
                self._wake_headings[turn] = heading[0], elapsed
                if not calls:
                    duration = f"{elapsed // 60}m" if elapsed >= 60 else f"{elapsed}s"
                    self.blocks[heading[0]] = ("muted", "", [f"{_WAKE_MARKERS['delegation.settled'].removesuffix(' ›')} · {duration} ›"])
                    self._dirty = min(self._dirty, heading[0])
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
        self._reply_blocks = {moved(block): turn for block, turn in self._reply_blocks.items()}
        self._replaced_tools = {moved(block) for block in self._replaced_tools}
        self._sequence_blocks = {seq: moved(block) for seq, block in self._sequence_blocks.items()}
        self._steer_blocks = {key: moved(block) for key, block in self._steer_blocks.items()}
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
        denied_preview = self._denied_file_previews.observe(event)
        job = job_notice(event) if kind == EventKind.SOURCE_FACT else None
        activity = self._owner_activity.observe(event, job)
        if activity is not None:
            style = "error" if activity.error else "status"
            prior = self._sequence_blocks.get(activity.replace_sequence)
            if prior is not None:
                self._dirty = min(self._dirty, prior)
                if kind == EventKind.SOURCE_FACT:
                    self.blocks[prior] = (style, activity.header, [activity.text])
                    self._sequence_blocks[activity.sequence] = prior
                    return
                self.blocks[prior] = ("status", "", [])
            if activity.header == "Memory" and (echo := memory_command_echo(kind, data)) is not None:
                self._add("user", "You", echo)
            self._add(style, activity.header, activity.text)
        elif plugin_read := self._plugin_reads.observe(event):
            effect = plugin_read.effect
            self._auto_completed_effects.discard(effect)
            if event.turn:
                self._effect_turns.setdefault(effect, event.turn)
            # An owner decision row stays as history (qha43: it vanished); the call's own tool row
            # reads the refusal when it finishes, so a refusal row is only for an unlinked read.
            block = self.effect_indices.get(effect)
            if block is not None and self.blocks[block][0] == "approval":
                self._release_effect_row(effect)  # a pending line the refusal settles
            else:
                self._keep_effect_row(effect)
                if any(linked == effect and key in self.tool_indices for key, linked in self._tool_effects.items()):
                    return
            detail = " · ".join(filter(None, (plugin_read.subject, refusal_words(plugin_read.code))))
            self._set_effect(effect, "status", "Read refused", detail)
        elif event.transcript is not None:
            self._observe_transcript(event)
        elif kind == EventKind.WIRE_REFUSED:
            self._add("error", "wire_refused", data["label"])
        elif kind == EventKind.NODE_OPENED:
            node = data["node"]
            opened_by = None
            if data.get("opened_by_turn") and data.get("tool_id"):
                opened_by = ToolAnchor(event["run"], data["opened_by_turn"], data["tool_id"])
            self.nodes[node] = NodePresentation(data["class"], opened_by)
            if opened_by is not None:
                # `• Delegated · sales-check`: the delegation call's row names whom it delegated to.
                key = opened_by.turn, opened_by.tool_id
                self._delegated.setdefault(key, []).append(node)
                if (block := self.tool_indices.get(key)) is not None:
                    identity_, tool, sequence_ = self.tools_by_block[block]
                    self.tools_by_block[block] = identity_, {**tool, "subject": ", ".join(self._delegated[key])}, sequence_
                    self._dirty = min(self._dirty, block)
        elif kind == EventKind.TURN_RESERVED:
            self._side_recaps.turn_boundary(role)
            cause = event.get("cause_ref") or {}
            self.turns[identity] = TurnPresentation(
                role,
                data.get("output_contract") in {"advice_json", "file_json"},
                cause.get("kind") == "input",
            )
            owner_prompt = cause.get("kind") == "input" and cause.get("id") in self._input_blocks
            self._address_input(cause.get("id") if cause.get("kind") == "input" else None, role)
            if self._actor_for(role)[0] == "core":
                wake, self._core_wake = self._core_wake, None
                sender, self._core_wake_sender = self._core_wake_sender, None
                waiting, self._waiting_block = self._waiting_block, None
                # A subagent's delivered result (replay carries no `turn.awaiting_wake`).
                delivered = any(
                    isinstance(item, Mapping) and (node := self.nodes.get(item.get("from"))) is not None
                    and node.node_class == "subagent"
                    for item in data.get("inbox") or ()
                )
                if self.core_only and not owner_prompt and (waiting is not None or delivered):
                    # The wake turn of a delegation opens under its own heading, in place of the
                    # `Waiting on …` row (qsa23 05B: the reservation precedes its `wake.fired`).
                    if waiting is None:
                        waiting = len(self.blocks)
                        self.blocks.append(("muted", "", [_WAKE_MARKERS["delegation.settled"]]))
                    else:
                        self.blocks[waiting] = ("muted", "", [_WAKE_MARKERS["delegation.settled"]])
                        self._dirty = min(self._dirty, waiting)
                    self._wake_headings[identity] = waiting, None
                elif (
                    self.core_only and not owner_prompt and wake == "agent.message" and sender is not None
                    and self._actor_for(sender)[0] == "agent" and self.blocks and self.blocks[-1][0] in {"core", "user"}
                ):
                    # A subagent's report woke Core and nothing shows it: the turn's answer would
                    # read as the previous one's tail (qjb23 05B), or, when that turn ended on its
                    # delegation with no message (`turn.awaiting_wake`), as the reply to the owner's
                    # prompt. Mark it like a settled delegation.
                    self._wake_headings[identity] = len(self.blocks), None
                    self._add("muted", "", _WAKE_MARKERS["delegation.settled"])
                elif self.core_only and not owner_prompt and (marker := _wake_marker(wake)):
                    # A Core turn the owner did not start gets one marker row, so its reply
                    # never reads as the tail of the previous answer (qft23, qft39).
                    self._add("muted", "", marker)
            if role == "manager" and (effect := self._approval_sources.get(event.get("cause"))) is not None:
                self._approval_notice_turns[identity] = effect
        elif kind == EventKind.TOOL_APPROVAL_PENDING:
            self._approval_sources[event["seq"]] = data["effect_id"]
            self._name_extension_read(data["effect_id"])
        elif kind == EventKind.TERMINAL_COMMAND and data.get(REFUSAL_KEY):
            self._add("error", "", data.get("summary"))
        elif self.core_only and kind == EventKind.TERMINAL_COMMAND:
            # Bare `/memory` reads stores and journals nothing: its status docks above the composer
            # and leaves no echo, which a reattached client could not show (qve51: `You › /memory`
            # sat with no row under it, and was missing after reattach).
            return
        elif kind == EventKind.TERMINAL_COMMAND and str(data.get("summary", "")).startswith("/memory "):
            # The echo of a `/memory` change is painted from its journal fact, in every client (qjf51).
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
            self._add("user", STEER_SPEAKER, data.get("summary"))
        elif kind == EventKind.INPUT_RECEIVED:
            change = event.get("history_change")
            block = change["upsert"] if change and change["upsert"] else data
            text = input_text(block["parts"])
            if isinstance(input_id := data.get("id"), str):
                self.input_texts[input_id] = text
            steer = data.get("delivery") == "turn_only"
            if steer and (data.get("from") != "owner" or data.get("operation") in self.slash_steers):
                return
            if isinstance(input_id, str):
                self._input_blocks[input_id] = len(self.blocks)
                if steer:
                    self._steer_blocks[input_id] = len(self.blocks)
            self._add("user", STEER_QUEUED if steer else "You", text)
        elif kind in INPUT_TERMINAL_KINDS:
            preview = self.input_texts.pop(data.get("id"), None)
            steer_id = data.get("id")
            if (steer_block := self._steer_blocks.get(steer_id)) is not None:
                # `Steer · queued ›` until the runtime reports delivery (qfu27 D7); an earlier
                # step (claimed, included) keeps it queued.
                outcome = data.get("outcome", "delivered")
                if kind == EventKind.INPUT_STEERED and outcome == "delivered":
                    self._relabel(steer_block, STEER_SPEAKER)
                    del self._steer_blocks[steer_id]
                elif kind == EventKind.INPUT_NOT_DELIVERED or (
                    kind == EventKind.INPUT_STEERED and outcome in {"not_delivered", "rejected", "expired"}
                ):
                    self._relabel(steer_block, STEER_NOT_DELIVERED)
                    del self._steer_blocks[steer_id]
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
        elif kind == EventKind.SOURCE_FACT and job is not None and data.get("plugin") != "jobs":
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
        elif kind == EventKind.TURN_AWAITING_WAKE:
            if self.core_only and self._actor_for(role or "core")[0] == "core":
                self._waiting_block = len(self.blocks)
                self.blocks.append(("muted", "", [_waiting_label(data["pending"])]))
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
            if data["role"] == "core":
                self._core_wake = "agent.message" if trigger.get("message") else cause
                message = trigger.get("message")
                self._core_wake_sender = (
                    self._message_senders.get(message.get("seq")) if isinstance(message, dict) else None)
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
            if isinstance(sender_role := data.get("from"), str) and len(self._message_senders) < 512:
                self._message_senders[event["seq"]] = sender_role
            self._side_recaps.delivered(data.get("from"))
            style, sender = self._actor_for(data.get("from"))
            recipient = data.get("to")
            addressed_to_you = recipient in {"owner", "user"}
            # A side agent's message to Core shows in the Core transcript too: it can start a
            # Core turn with no owner prompt above it, so the cause must be on screen (02A/02B).
            addressed_to_core = recipient == "core"
            if style == "side" and (not self.core_only or addressed_to_you or addressed_to_core):
                destination = "You" if addressed_to_you else self._actor_for(recipient)[1]
                summary = data.get("summary")
                self._add(style, f"{sender}{_TO_CORE if addressed_to_core else f' → {destination}'}",
                          plain_side_message(side_message_words(summary), self._owner_activity.job_names)
                          if isinstance(summary, str) else summary)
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
                if target:
                    self._mark_replaced(effect, target)
            self._set_effect(effect, "approval", "Approval required", target or effect)
        elif kind == EventKind.EFFECT_APPROVAL_REFUSED:
            # An approve that reached a proposal no longer current (07B): one notice row.
            target = approvals.effect_target_label(self.effect_targets.get(data.get("proposal") or "", ""))
            reason = _APPROVAL_REFUSED.get(str(data.get("reason")))
            if reason and target:
                self._add("status", "Approval refused", f"{target} · {reason}")
        elif kind in _OWNER_DECISIONS or (
            kind in approvals.DECISION_EVENT_KINDS and self._show_turn(identity, role)
        ):
            decision = approvals.decision(event, self.effect_targets)
            effect = data.get("effect") if kind in _OWNER_DECISIONS else None
            path = (
                self._extension_read_label(effect)
                or approvals.effect_target_label(decision.path) or decision.path
            )
            if effect:
                self._auto_completed_effects.discard(effect)
                if path:
                    self.effect_targets[effect] = path
                if event.turn:
                    self._effect_turns.setdefault(effect, event.turn)
                self.effect_decisions[effect] = decision
                self._settle_approval_notices(decision)
            if denied_preview is not None and effect:
                self._release_effect_row(effect, preserve_decision=True)
                detail = denied_preview.summary(decision, path)
            elif kind == EventKind.EFFECT_SUPERSEDED:
                # The runtime's fact wins over the client's own inference: one `Replaced · <file>` row.
                detail = path
            else:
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
                approved = " ".join(filter(None, ("approved", decision.by())))
                subject = f"{target} · {approved}" if target else approved
            elif status == "Approved" and decision is not None:
                subject = decision.detail()
            else:
                subject = target
            if status == "Effect refused" and not data.get("refusal") and data.get("detail") == "target_already_exists":
                subject = f"{subject} · File already exists" if subject else "File already exists"
            if status == "Effect completed":
                effect_style = "muted"
                if effect and decision is not None and decision.verdict == "Approved":
                    self._auto_completed_effects.add(effect)
                elif effect:
                    self._auto_completed_effects.discard(effect)
            else:
                effect_style = "status"
                if effect:
                    self._auto_completed_effects.discard(effect)
            if status == "Effect refused" and effect and decision is not None and decision.verdict == "Approved":
                # The owner's approval stays on record above the refusal (qfv43: it vanished).
                self._keep_effect_row(effect)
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
        elif kind == EventKind.DELEGATION_REFUSED:
            refusal = DelegationRefusal.from_event(data)
            if refusal is not None:
                # The refused delegate call has no tool row (qfg23: "1 tool call" for two calls);
                # this row is its own count, so the calls on screen add up.
                self._add("status", "Subagent limit", " · ".join(("1 call refused", *refusal.labels())))
            elif not self.core_only or data.get("parent") == "core":
                self._add("status", "Delegation declined", "Assignment unavailable")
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
        if isinstance(payload, McpEventItem):
            label = payload.event_name or payload.kind
            parts = [payload.server, label]
            if isinstance(payload.summary, str) and payload.summary.strip():
                parts.append(payload.summary.strip())
            elif isinstance(payload.resource_uri, str) and payload.resource_uri.strip():
                parts.append(payload.resource_uri.strip())
            if payload.truncated is True:
                parts.append("[truncated]")
            level = (payload.level or "").lower()
            row_kind = "error" if level in {"error", "critical", "alert", "emergency"} else "status"
            self._add(row_kind, "MCP", " · ".join(parts))
            return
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
                before = len(self.blocks)
                self._add(style, speaker, payload.text)
                if style == "core" and len(self.blocks) > before and identity not in self._reply_blocks.values():
                    self._reply_blocks[before] = identity
                if style == "core" and (cited := cited_files(payload.text) - self._cited_files):
                    self._cited_files |= cited
                    self._dirty = 0  # re-render the prompts that carry those files
            case ReasoningSummary():
                self._add("activity", "", payload.text)
            case ToolStarted():
                self._observe_tool_start(event, payload, role)
            case ToolFinished():
                block = self.tool_indices.get((identity, payload.tool_id))
                if block is not None:
                    self._finish_tool(block, payload, event.sequence)
                    if isinstance(replaced_by := event["payload"].get("replaced_by"), str) and replaced_by:
                        self._replaced_tools.add(block)
                    self._link_revoked_calls(identity)
                    self._settle_tool_effect(block)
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
        subject = start.subject or self._call_paths.path(start.tool_id)
        block = self._start_tool(identity, start.tool_id, start.target, event.sequence, subject)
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

    def _link_tool_effect(self, event: RenderEvent) -> None:
        """Join a tool call to its proposal (`tool.settled {call_id, effect_id}`) so a denied or
        replaced call names its file, and a call the runtime superseded never reads Denied (qha31)."""
        data = event["payload"]
        kind = event.wire.get("kind")
        if kind in ("tool.settled", "tool.approval_pending"):
            # `tool.approval_pending` links the call before a revoke can arrive (qha43).
            call, effect = data.get("call_id"), data.get("effect_id")
            if isinstance(call, str) and isinstance(effect, str) and effect:
                self._tool_effects[(event.turn, call)] = effect
                if (block := self.tool_indices.get((event.turn, call))) is not None:
                    self._settle_tool_effect(block)
        elif kind == EventKind.EFFECT_REFUSED and isinstance(effect := data.get("effect"), str):
            self._refused_effects.add(effect)
        elif kind in (EventKind.EFFECT_SUPERSEDED, approvals.EFFECT_INVALIDATED) and isinstance(
            effect := data.get("effect"), str
        ):
            if kind == EventKind.EFFECT_SUPERSEDED:
                self._superseded_effects.add(effect)
            elif data.get("reason") == "grant_revoked":
                self._revoked_effects.add(effect)
                # A read revoked while it still awaited approval (qna43): its `Approval required` row
                # closes; the call's Revoked row is the one row left for it.
                block = self.effect_indices.get(effect)
                if block is not None and self.blocks[block][0] == "approval":
                    self._release_effect_row(effect)
                if event.turn:
                    self._effect_turns.setdefault(effect, event.turn)
                self._link_revoked_calls(self._effect_turns.get(effect))
            else:
                return
            for key, linked in self._tool_effects.items():
                if linked == effect and (block := self.tool_indices.get(key)) is not None:
                    self._settle_tool_effect(block)

    def _link_revoked_calls(self, turn: object) -> None:
        """Replay carries no `tool.settled`/`tool.approval_pending`, so a revoked read's call is the one
        unlinked call of its turn that finished `Refused (plugin_grant_revoked)` (qna43)."""
        if turn is None:
            return
        linked = set(self._tool_effects.values())
        effects = [effect for effect in self._revoked_effects
                   if effect not in linked and self._effect_turns.get(effect) == turn]
        if len(effects) != 1:
            return
        calls = [
            key for key, block in self.tool_indices.items()
            if key[0] == turn and key not in self._tool_effects
            and any(is_refusal(line, "plugin_grant_revoked") for line in self.tools_by_block[block][1]["preview"])
        ]
        if len(calls) == 1:
            self._tool_effects[calls[0]] = effects[0]

    def _settle_tool_effect(self, block: int) -> None:
        identity, tool, sequence = self.tools_by_block[block]
        effect = self._tool_effects.get(self._tool_keys.get(block))
        subject = tool.get("subject") or (
            approvals.effect_target_label(self.effect_targets.get(effect, "")) if effect else None)
        replaced = (
            tool["state"] == ToolOutcome.SUPERSEDED or block in self._replaced_tools
            or effect in self._superseded_effects
        )
        if replaced:
            self._replaced_tools.add(block)
        state = "replaced" if replaced and tool["state"] in {"declined", "running", "superseded"} else tool["state"]
        if effect in self._revoked_effects and tool["state"] in {"running", "failed", "declined"}:
            state = "revoked"  # stays Revoked when the refused execute finishes it (qha43)
        preview = () if state == "replaced" else tool["preview"]
        if state == "revoked" and effect not in self._refused_effects:
            # A revoke the runtime settled at once (no apply): the Revoked row says it all;
            # its `Refused (plugin_grant_revoked)` preview would repeat it (a4854cda3).
            preview = tuple(line for line in preview if not is_refusal(line, "plugin_grant_revoked"))
        if subject != tool.get("subject") or state != tool["state"] or preview != tuple(tool["preview"]):
            self.tools_by_block[block] = identity, {**tool, "subject": subject or None, "state": state,
                                                    "preview": preview}, sequence
            self._dirty = min(self._dirty, block)

    def _start_tool(self, identity, tool_id, target, sequence, subject=None):
        key = (identity, tool_id)
        if key in self.tool_indices:
            raise ValueError(f"Duplicate tool start {tool_id} in turn {identity}")
        block = len(self.blocks)
        self.tool_indices[key] = block
        self._tool_keys[block] = key
        self.blocks.append(("tool", "", [target]))
        if (delegated := self._delegated.get(key)) is not None:
            subject = ", ".join(delegated)
        self.tools_by_block[block] = identity, {
            "target": target, "state": "running", "exit_code": None,
            "duration_ms": None, "preview": (), "omitted_lines": 0, "subject": subject,
        }, sequence
        return block

    def _finish_tool(self, block, finish: ToolFinished, sequence) -> None:
        self._dirty = min(self._dirty, block)
        identity, tool, _ = self.tools_by_block[block]
        if finish.retained:
            self.protected_tools.add(block)
        self.tools_by_block[block] = identity, {
            "target": tool["target"], "subject": tool.get("subject"), "state": finish.outcome,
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
            if segments and (segments[-1][0] == index or not self._splits_stream(segments[-1][0], index)):
                # Only the turn's own tool and input rows split a reply; a decision or notice that
                # lands mid-stream waits below it, never inside a word (qha31 frame 154).
                segments[-1][1].extend(stream.parts[start:end])
            else:
                segments.append((index, stream.parts[start:end]))
            start = end
        return segments

    def _splits_stream(self, start: int, end: int) -> bool:
        return any(self.blocks[i][0] in _STREAM_SPLITTERS for i in range(start, min(end, len(self.blocks))))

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
            replying = frozenset(
                turn for (turn, _), stream in live_transcript.messages.items()
                if stream.offset and live_transcript.visible(turn)
            ) if live_transcript is not None else frozenset()
            projected, self.block_rows, self.tool_rows, self.activity_group_rows = grouped_frame(
                frame, groups, width, work_times=self._work_times, replying=replying,
                consolidate_tools=consolidate_tools, turn_calls=self._call_paths,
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
                draft = (block[0], ()) if self._is_suppressed_approval(index, block[0]) else _draft_block(block, self._lead(block))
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
                    frame.set_tool(index, ToolRows(
                        anchor, parent, kind, success, content_start, len(rows),
                        settled=settled, target=tool["target"],
                    ))
            elif (turn := self._reply_blocks.get(index)) is not None:
                frame.set_reply(index, TurnReply(turn, content_start))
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

    def latest_answer_row(self) -> int | None:
        """Find the final Core block, skipping earlier progress before a child completed."""
        for index in range(len(self.blocks) - 1, -1, -1):
            style = self.blocks[index][0]
            if style == "user":
                break
            if style == "core":
                span = self.block_rows.get(self._block_sequences[index])
                return span[0] if span else None
        return None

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
        if block[0] == "user":
            return len(self._cited_files)
        return None

    def _render_block(self, index, block, live: LiveMarkdown | None, width):
        """Return style and rows for one block; `live` carries a streaming block's state.

        In the Core transcript a side agent's or subagent's text opens with its name.
        """
        style, rows = self._render_block_body(index, block, live, width)
        speaker = block[1]
        if self.core_only and rows and style in {"side", "agent"} and speaker and not self._lead(block):
            header = Row(style, fit_cells(speaker, min(width, self.prose_width)))
            return style, (header, *rows)
        return style, rows

    def _lead(self, block) -> str:
        """The marker a Core-transcript user block paints before its text."""
        style, speaker, _ = block
        if self.core_only and style == "side" and speaker and speaker.endswith(_TO_CORE):
            return f"{speaker} › "
        return f"{speaker} › " if self.core_only and style == "user" and speaker else ""

    def _render_block_body(self, index, block, live: LiveMarkdown | None, width):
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
        if style == "side" and (lead := self._lead(block)):
            # `Manager → Core › text`: one block, wrapped under its label, never markdown-headed.
            return style, tuple(Row(style, line) for line in wrap_sourced(text, prose, lead))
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
            prefix = self._lead(block) or prefix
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
                    rows.extend(live.wrap(plain, prefix + plain_inline(tail), gutter=prefix))
                return style, tuple(rows)
            if live is not None:
                # No settled markdown yet: the streaming prose shows no raw ** or ` markers.
                return style, live.wrap(plain, prefix + plain_inline(text), gutter=prefix)
        if live is not None:
            return style, live.wrap(plain, prefix + text, gutter=prefix)
        rows = tuple(Row(plain, line) for line in wrap_sourced(text, prose, prefix))
        if style == "user":
            if any(f"--- {name} (" in text for name in self._cited_files):
                # The answer cites rows from a file this prompt carries: they stay on screen (03B).
                return style, rows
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


# The marker row before a Core turn that a wake started; a side agent's message to Core
# already has its own `Manager → Core ›` row, so it gets none.
_WAKE_MARKERS = {
    "delegation.settled": "Subagent results ›",
    "job.settled": "Job finished ›",
    "job.failed": "Job failed ›",
    "panel.stale": "Stale panel ›",
    "approval.pending>10min": "Approval overdue ›",
}


def _waiting_label(pending: list[str]) -> str:
    """`Waiting on sales-check`; `Waiting on 3 subagents · a, b, c` when the names fit (qva39: never side agents)."""
    if len(pending) == 1:
        return f"Waiting on {pending[0]}"
    label = f"Waiting on {len(pending)} subagents"
    names = ", ".join(pending)
    return f"{label} · {names}" if len(names) <= LIMITS.waiting_on_names_chars_max else label


def _wake_marker(cause: str | None) -> str:
    if cause is None or cause == "agent.message" or cause.startswith("user.asked"):
        return ""
    if cause in _WAKE_MARKERS:
        return _WAKE_MARKERS[cause]
    if cause.startswith("monitor "):
        return "Monitor ›"
    return "Scheduled check ›" if cause == "deadline" else "Woken ›"


# The label suffix of a side agent's message addressed to Core in the Core transcript.
_TO_CORE = " → Core"

# `panel_update receipt: {"status":"mounted","panel_id":"live-open-reviews",…}. Mounted …`
_TOOL_RECEIPT = re.compile(r"\s*(?P<tool>[a-z][a-z_]*) receipt:\s*(?P<body>\{.*?\})(?=\.?\s|\.?$)", re.S)
_PANEL_STATUS_WORDS = {"mounted": "Panel opened", "unmounted": "Panel closed", "updated": "Panel updated"}


def side_message_words(summary: str) -> str:
    """A side agent's tool receipt reads as one line in words, never the tool's JSON (qft39).

    Anything after the receipt names registered sources and settings by id, so it goes too.
    """
    import json

    match = _TOOL_RECEIPT.match(summary)
    if match is None:
        return summary
    try:
        body = json.loads(match["body"])
    except ValueError:
        return summary
    if not isinstance(body, dict):
        return summary
    status = body.get("status") if isinstance(body.get("status"), str) else ""
    panel = body.get("panel_id") if isinstance(body.get("panel_id"), str) else ""
    if panel:
        words = re.sub(r"^live[-_]", "", panel)
        name = code_label(words)
        return f"{_PANEL_STATUS_WORDS.get(status, 'Panel · ' + code_words(status) if status else 'Panel')} · {name}"
    return " · ".join(part for part in (code_label(match["tool"]), code_words(status)) if part)

# Painted before every reasoning line; never copied.
_REASONING_MARKER = "· "


# A long prompt or paste shows this many rows, then a counted `… N more lines` row; the
# event's details (`/event N`) show the whole input. No command syntax in the row (08B).
_PROMPT_PREVIEW_ROWS = LIMITS.prompt_preview_rows


def _collapsed(rows, sequence, width):
    hidden = len(rows) - _PROMPT_PREVIEW_ROWS
    if hidden <= 1:
        # Hiding one row behind a one-row note saves nothing.
        return rows
    note = Row("muted", fit_cells(f"  … {hidden} more lines", width))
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


def _draft_block(block, lead=""):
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
    head = Row(plain, sanitize_text(lead + first, expand_tabs=False))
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
