"""Project the durable run history into terminal conversation rows."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cached_property, lru_cache
from itertools import groupby, repeat
from operator import itemgetter
from time import perf_counter
from typing import TYPE_CHECKING

from rich.segment import Segment

from . import agent_box, approvals, extra_folder, standing_approvals
from .activity_grouping import AutoEffectRows, ToolAnchor, ToolRows, TurnReply, group_members
from .advice_words import advice_text, job_row, stale_mark
from .agent_accounts import by_provider
from .agent_labels import AGENT_NAMES, NOTHING_WAITS, SIGN_IN_REQUIRED, WOKEN_BY_LABELS, woken_by_label
from .agent_messages import MESSAGE_LABELS
from .agent_progress import without_handoff_markers, without_live_handoff_markers
from .agent_stall import Stall
from .cells import cell_width, fit_cells, graphemes, sanitize_text
from .codex_turn_notes import STALE, TurnNote, TurnNotes
from .command_results import CommandResults
from .conversation_macros import ConversationMacros
from .effect_words import EffectEnd, EffectWords
from .fault_words import failed_line
from .file_edit_facts import is_file_edit
from .history_wire import OwnerSteerStatus, owner_steer_record, received_text
from .inline_reads import InlineReads
from .job_control import REFUSAL_KEY
from .job_tray import job_notice
from .labels import code_label, code_words, event_words, is_refusal, known_refusal, refusal_words
from .limits import LIMITS
from .math_macros import NO_MACROS, Definition, Owner, Scope
from .owner_activity import OwnerActivityProjection
from .owner_waits import RUNNING, WAITING, OwnerWaits
from .panel_rows import PanelChange, PanelRows, Place, panel_change
from .plugin_read_status import PluginReadStatus
from .render_types import Row, Span
from .renderer_events import (
    INPUT_TERMINAL_KINDS,
    CheckpointWritten,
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
from .tool_call_paths import GradeHistory, ToolCallPaths
from .tool_refusal_words import ADVANCE_BLOCKED_WORDS
from .tool_render import running_words, tool_rows, width_cells
from .tool_retries import NOT_NEEDED, RETRIED, ToolRetries, not_needed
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
from .turn_speed import TurnSpeeds

if TYPE_CHECKING:
    from markdown_it.token import Token
    from rich.console import Console

    from .automation_talk import AutomationTalk, TalkCard
    from .automation_view import AutomationsView
    from .inline_views import InlineView, InlineViews
    from .live_markdown import LiveMarkdown
    from .result_cards import Card, ResultCards
    from .side_failures import SideFailures
    from .transcript_markdown import TranscriptMarkdown

_MARKDOWN_SYNTAX = re.compile(
    r"[`*_]|~~|\]\(|\\[(\[]|\$\$|\$[^$\n]*[\\^{]|\\begin\{|^ {0,3}(?:\||#{1,6} |[>+-] |\d+[.)] )"
    # A macro definition, or a command at the end that may yet become one.
    r"|^ {0,3}\\(?:(?:new|renew|provide)command|def|Declare|[A-Za-z]*\Z)",
    re.MULTILINE,
)


def Markdown(markup: str, scope: Scope = NO_MACROS) -> TranscriptMarkdown:
    """Construct the transcript renderer only when a row needs Markdown."""
    from .transcript_markdown import TranscriptMarkdown

    return TranscriptMarkdown(markup, scope)


@lru_cache(maxsize=1)
def _markdown_console() -> Console:
    from rich.console import Console

    from .transcript_markdown import THEME

    return Console(theme=THEME)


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


def _elide_repeated_link_targets(reply: TranscriptMarkdown) -> None:
    from .live_markdown import names_the_file, short_target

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
def _markdown_rows(text: str, width: int, scope: Scope = NO_MACROS) -> tuple[tuple[Span, ...], ...]:
    """Render styled Markdown and fit every row to the curses cell budget."""
    console = _markdown_console()
    reply = Markdown(sanitize_text(text), scope)
    _elide_repeated_link_targets(reply)
    options = console.options.update(width=width)
    rows = [
        fitted
        for line in console.render_lines(reply, options, pad=False)
        for fitted in _fit_markdown_line(line, width)
    ]
    # Rich opens some blocks with their own blank row; the caller spaces blocks, once.
    shown = [index for index, row in enumerate(rows) if any(span.text.strip() for span in row)]
    return tuple(rows[shown[0]:shown[-1] + 1]) if shown else ()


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
_ROW_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _paint_controls(text: str) -> str:
    return _ROW_CONTROLS.sub(" ", text)


@lru_cache(maxsize=128)
def _markdown_block_rows(text: str, width: int, prose_width: int, scope: Scope = NO_MACROS) -> tuple[SourcedSpans, ...]:
    """`_markdown_block_spans` rows, each knowing the render of `text` it belongs to (SYN-6455)."""
    from .transcript_markdown import FORMULA_META

    rows = _markdown_block_spans(text, width, prose_width, scope)
    formulas = tuple(
        next((span.style.meta[FORMULA_META] for span in row if span.style and FORMULA_META in span.style.meta), None)
        for row in rows
    )
    return sourced_markdown(text, rows, formulas)


def _markdown_block_spans(text: str, width: int, prose_width: int, scope: Scope) -> tuple[tuple[Span, ...], ...]:
    """Markdown rows with prose wrapped at `prose_width` and top-level code fences at
    the whole `width`: `TRANSCRIPT_WIDTH` is a reading width for prose only (SYN-6452)."""
    if prose_width >= width or "```" not in text and "~~~" not in text:
        return _markdown_rows(text, min(width, prose_width), scope)
    from .live_markdown import MARKDOWN_PARSER
    from .transcript_markdown import definitions_in

    lines = text.split("\n")
    chunks: list[tuple[str, int]] = []
    start = 0
    for token in MARKDOWN_PARSER.parse(text):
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
        rendered = _markdown_rows(chunk, chunk_width, scope)
        scope = scope.with_all(definitions_in(chunk), Owner.AGENT)
        if rows and rendered:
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


@dataclass(frozen=True, slots=True)
class LatestAnswer:
    """Where the latest answer to the owner starts, and who gave it."""

    row: int
    style: str
    speaker: str


# A message added to a running turn (`/steer` or a turn-only input).
STEER_SPEAKER = "Steer"
STEER_QUEUED = "Steer · queued"
STEER_NOT_DELIVERED = "Steer · not delivered"

_SHIPPED_SIDE_ROLES = frozenset({"side", "advisor", "manager", "visualizer"})
# Committed blocks that may split a live reply: the turn's own tool calls and inputs.
_STREAM_SPLITTERS = frozenset({"tool", "user"})
# Owner decisions on a proposal, plus the runtime settling one a newer proposal replaced.
_DECISION_ENDS = {
    EventKind.EFFECT_APPROVED: EffectEnd.APPROVED, EventKind.EFFECT_DENIED: EffectEnd.DENIED,
    EventKind.EFFECT_DEFERRED: EffectEnd.DEFERRED,
}
_OWNER_DECISIONS = frozenset(_DECISION_ENDS) | {EventKind.EFFECT_SUPERSEDED}
# `effect.approval.refused` reasons; any other reason renders nothing.
_APPROVAL_REFUSED = {"stale": "request changed", "superseded": "replaced by a newer request"}


def side_agent_name(role: str) -> str:
    """The name a side agent's work and answers carry in the terminal."""
    return _actor(role, None)[1]


def _actor(role, node: NodePresentation | None):
    normalized = role.casefold() if isinstance(role, str) else ""
    if normalized in {"", "core"}:
        return "core", "Agent"
    if normalized in _SHIPPED_SIDE_ROLES:
        return "side", AGENT_NAMES[normalized]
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
        prose_width: int = LIMITS.transcript_width, grade_history: GradeHistory | None = None,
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
        # Which Codex turn an Advisor notice is about, in a session bound to a Codex thread (SUB-235).
        self._turn_notes = TurnNotes()
        self.tool_indices = {}
        self._tool_keys = {}
        self.tool_rows = {}
        self.activity_group_rows = {}
        self.block_rows = {}
        # Streaming state per live block, carried between frames (SYN-6443).
        self._live_markdown: dict[tuple[int, str, str], LiveMarkdown] = {}
        self.tool_links = {}
        self._command_results = CommandResults()
        # The live views, each under the call that made it.
        self._inline: InlineViews = {}
        self._results: ResultCards = {}
        self._automations: AutomationTalk | None = None
        self.tools_by_block = {}
        self.tool_files = {}
        self.protected_tools = set()
        self._work_start = {}
        self._pending_work = {}
        self._work_times = {}
        # Core's last turn when it failed: its calls stay in view, for no answer tells of them.
        self._failed_turn: str | None = None
        # qsa23 05B: Core's turn ended on its delegation. The `Waiting on …` row's block until the
        # wake turn starts, then that block is the wake turn's `Subagent results ›` heading.
        self._waiting_block: int | None = None
        self._delegated: dict[tuple[str, str], list[str]] = {}
        self._wake_headings: dict[str, tuple[int, int | None]] = {}
        self.checklists = {}
        self._plan_rows: dict[str, int] = {}
        self._job_states = {}
        self.nodes: dict[str, NodePresentation] = {}
        self.turns: dict[str, TurnPresentation] = {}
        self.effect_targets = {}
        self._denied_file_previews = approvals.DeniedFilePreviews()
        self._plugin_reads = PluginReadStatus()
        self._owner_activity = OwnerActivityProjection()
        self._call_paths = ToolCallPaths(grade_history)
        self._speeds = TurnSpeeds()
        self.inline_reads = InlineReads()
        self.effect_indices: dict[str, int] = {}
        self._effect_by_block: dict[int, str] = {}
        # Block of each Core turn's first reply: a turn whose calls left no tool row counts there.
        self._reply_blocks: dict[int, str] = {}
        self._panel_rows = PanelRows()
        # Sequences of the messages a side agent answered the owner's own question with.
        self._side_answers: set[int] = set()
        # Workspace files a Core answer links to: a prompt that carries one never folds it away.
        self._cited_files: set[str] = set()
        # Tool call → its proposal effect, and the effects/tool rows the runtime replaced (qha31).
        self._tool_effects: dict[tuple, str] = {}
        self._waits = OwnerWaits()
        self._superseded_effects: set[str] = set()
        # Effects whose extension access the owner revoked before they ran (`effect.invalidated`, qha43).
        self._revoked_effects: set[str] = set()
        # Revoked effects something still tried to apply: only these show `Read refused`.
        self._refused_effects: set[str] = set()
        self._replaced_tools: set[int] = set()
        self._retries = ToolRetries()
        self._effect_turns: dict[str, str] = {}
        self._auto_completed_effects: set[str] = set()
        self._effect_words = EffectWords()
        self.effect_decisions: dict[str, approvals.Decision] = {}
        self._approval_sources: dict[int, str] = {}
        # The cause of the newest wake of Core, until the turn it starts is reserved.
        self._core_wake: str | None = None
        # Sender of each agent message by sequence, and the sender of the one that woke Core.
        self._message_senders: dict[int, str] = {}
        self._core_wake_sender: str | None = None
        # Steer input id → its block, while the steer waits for delivery.
        self._steer_blocks: dict[str, int] = {}
        # Steer input id → "You → audit", for a message into a subagent's running turn.
        self._agent_steers: dict[str, str] = {}
        self._approval_notice_turns: dict[str, str] = {}
        self._approval_notices: dict[str, list[int]] = {}
        self._carded: frozenset[str] = frozenset()  # The proposals whose cards are on screen.
        # Effects whose turn ended with the owner's decision still open.
        self._open_after_turn: set[str] = set()
        self.slash_steers = set()
        # Input id -> its text, held until a terminal disposition, so a withdrawal shows it.
        self.input_texts: dict[str, str] = {}
        # Input id -> its "You" block, relabelled when a side agent's turn answers it.
        self._input_blocks: dict[str, int] = {}
        # Messages of the queue: they stand above the message box and enter the talk when their turn begins.
        self._queued: frozenset[str] = frozenset()
        self._macros = ConversationMacros()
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

    def _add_once(self, style: str, speaker: str, text: str) -> None:
        """A row that would only repeat the one above it is left out."""
        if self.blocks[-1:] != [(style, speaker, [text])]:
            self._add(style, speaker, text)

    def _add_failure(self, what: str, code: object) -> None:
        """`Approval refused · too many open approvals`; WHAT alone for a code without words."""
        why = known_refusal(code) if isinstance(code, str) else None
        self._add("error", what if why else "", why or what)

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

    def _automation_call(self, turn: str | None) -> str | None:
        """What TURN's newest automation call that is still open asked for: `deploy`."""
        for (owner, _), block in reversed(self.tool_indices.items()):
            _, tool, _ = self.tools_by_block[block]
            if owner == turn and tool["target"] == "temper_automation" and tool["state"] in (RUNNING, WAITING):
                return tool.get("subject")
        return None

    def running_words(self, turn: str) -> str:
        """What TURN's newest running call does, as its row says it; "" when none runs."""
        for (owner, _), block in reversed(self.tool_indices.items()):
            _, tool, _ = self.tools_by_block[block]
            if owner == turn and tool["state"] == RUNNING:
                return running_words(tool)
        return ""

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

    def _show_open_decisions(self, turn: str) -> None:
        """TURN ended with cards still undecided: each says so under the reply, where its decision
        then settles, so the final reply never reads as if nothing were left to decide (07B)."""
        for effect, block in tuple(self.effect_indices.items()):
            if self._effect_turns.get(effect) != turn or self.blocks[block][0] != "approval":
                continue
            target = self.blocks[block][2][0]
            self._release_effect_row(effect)
            self._open_after_turn.add(effect)
            self._set_effect(effect, "approval", "Decision pending", target)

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

    def _mark_stale(self, note: TurnNote) -> None:
        """A newer Codex turn is under review: the row of a note about an earlier one says so."""
        if (block := self._sequence_blocks.get(note.sequence)) is not None:
            style, speaker, parts = self.blocks[block]
            self.blocks[block] = (style, f"{speaker.removesuffix(f' · {STALE}')} · {STALE}", parts)
            self._dirty = min(self._dirty, block)

    def _actor_for(self, role):
        return _actor(role, self.nodes.get(role))

    def _address_input(self, input_id: object, role: object, sequence: int) -> None:
        """Name the agent a "You" block went to when a side or subagent turn answers it, above that turn."""
        if not isinstance(input_id, str) or (index := self._input_blocks.pop(input_id, None)) is None:
            return
        style, name = self._actor_for(role)
        block_style, speaker, parts = self.blocks[index]
        if block_style != "user":
            return
        if style != "core":
            self.blocks[index] = (block_style, f"{speaker} → {name}", parts)
            self._dirty = min(self._dirty, index)
        self._place_prompt_at_its_turn(index, sequence)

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
        self._speeds.observe(event)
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
            if event["payload"].get("role") == "core":
                self._failed_turn = None
        if isinstance(event.transcript, ToolStarted):
            self._work_start.setdefault(turn, now)
            self._pending_work.setdefault(turn, []).append((turn, event.transcript.tool_id))
        elif isinstance(event.transcript, (MessageCompleted, TurnFinished)):
            # Core may write between two calls: the turn's one summary counts from the turn's start, not from that text.
            ended = isinstance(event.transcript, TurnFinished)
            start = self._work_start.pop(turn, None) if ended else self._work_start.get(turn)
            elapsed = max(0, int(now - start)) if now is not None and start is not None else None
            calls = self._pending_work.pop(turn, ())
            for key in calls:
                self._work_times[key] = elapsed
            if elapsed is not None and (heading := self._wake_headings.get(turn)) is not None:
                self._wake_headings[turn] = heading[0], elapsed
                words = _WAKE_MARKERS["delegation.settled"]
                if elapsed and not any(key[0] == turn for key in self._work_times):
                    # Without a tool call no `Worked for` row follows, so the heading has the wake turn's time;
                    # a time below one second says nothing.
                    duration = f"{elapsed // 60}m" if elapsed >= 60 else f"{elapsed}s"
                    words = f"{words.removesuffix(' ›')} · {duration} ›"
                self.blocks[heading[0]] = ("muted", "", [words])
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
        self._move_block(last, bisect_right(self._block_keys, key, 0, last))

    def _place_prompt_at_its_turn(self, index: int, sequence: int) -> None:
        """A prompt that waited in the queue reads above its own answer, not above the one it waited for."""
        last = len(self._block_keys) - 1
        if index < last:
            self._block_keys[index] = committed_key(sequence)
            self._move_block(index, last)

    def _move_block(self, source: int, position: int) -> None:
        if position == source:
            return
        for items in (self.blocks, self._block_sequences, self._block_keys):
            items.insert(position, items.pop(source))

        def moved(index: int) -> int:
            if index == source:
                return position
            if source < index <= position:
                return index - 1
            return index + 1 if position <= index < source else index

        self.tool_indices = {tool: moved(block) for tool, block in self.tool_indices.items()}
        self._tool_keys = {moved(block): tool for block, tool in self._tool_keys.items()}
        self.effect_indices = {effect: moved(block) for effect, block in self.effect_indices.items()}
        self._effect_by_block = {moved(block): effect for block, effect in self._effect_by_block.items()}
        self._reply_blocks = {moved(block): turn for block, turn in self._reply_blocks.items()}
        if self._automations is not None:
            self._automations.move(moved)
        self._panel_rows.blocks = {key: moved(block) for key, block in self._panel_rows.blocks.items()}
        self._replaced_tools = {moved(block) for block in self._replaced_tools}
        self._sequence_blocks = {seq: moved(block) for seq, block in self._sequence_blocks.items()}
        self._steer_blocks = {key: moved(block) for key, block in self._steer_blocks.items()}
        self._input_blocks = {key: moved(block) for key, block in self._input_blocks.items()}
        self._wake_headings = {turn: (moved(block), seconds) for turn, (block, seconds) in self._wake_headings.items()}
        if self._waiting_block is not None:
            self._waiting_block = moved(self._waiting_block)
        self.tools_by_block = {moved(block): tool for block, tool in self.tools_by_block.items()}
        self.tool_links = {moved(block): link for block, link in self.tool_links.items()}
        self.tool_files = {moved(block): paths for block, paths in self.tool_files.items()}
        self._rendered = {moved(block): rendered for block, rendered in self._rendered.items()}
        self.protected_tools = {moved(block) for block in self.protected_tools}
        self._dirty = min(self._dirty, source, position)

    @cached_property
    def _side_failures(self) -> SideFailures:
        from .side_failures import SideFailures

        return SideFailures()

    def _automation_talk(self) -> AutomationTalk:
        if self._automations is None:
            from .automation_talk import AutomationTalk

            self._automations = AutomationTalk()
        return self._automations

    def _automation_card(self, index: int, style: str) -> TalkCard | None:
        if self._automations is None or index not in self._automations.cards:
            return None
        from .automation_talk import CARD

        return self._automations.cards[index] if style == CARD else None

    def _observe(self, event: RenderEvent) -> None:
        kind = event.kind
        data = event["payload"]
        if self.core_only and event.wire["kind"] in ("automation.changed", "monitor.created"):
            from .automation_inline import made_by_event
            from .automation_talk import CARD

            if (made := made_by_event(event.wire)) is not None:
                self._automation_talk().add(len(self.blocks), made)
                self._add(CARD, "", made.label or made.id)
        for note in self._turn_notes.observe(event):
            self._mark_stale(note)
        identity = event.get("turn") or data.get("id")
        turn = self.turns.get(identity)
        role = data.get("role") or (turn.role if turn is not None else event.get("actor"))
        denied_preview = self._denied_file_previews.observe(event)
        self._effect_words.observe(event.wire, self._automation_call(event.turn) if kind == EventKind.EFFECT_PROPOSED else None)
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
            if activity.header == "Memory":
                from .memory_labels import memory_command_echo

                if (echo := memory_command_echo(kind, data)) is not None:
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
            # The label names the fault by code and the field: `/event` shows it.
            self._add("error", "Unreadable event", f"#{event.sequence}")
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
            self._address_input(cause.get("id") if cause.get("kind") == "input" else None, role, event["seq"])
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
            text = received_text(event)
            if isinstance(input_id := data.get("id"), str):
                self.input_texts[input_id] = text
            steer = data.get("delivery") == "turn_only"
            if steer and (data.get("from") != "owner" or data.get("operation") in self.slash_steers):
                return
            if isinstance(input_id, str):
                self._input_blocks[input_id] = len(self.blocks)
                if steer:
                    self._steer_blocks[input_id] = len(self.blocks)
            speaker = STEER_QUEUED if steer else "You"
            if steer and isinstance(input_id, str) and self._actor_for(data.get("target"))[0] != "core":
                self._agent_steers[input_id] = f"You → {data['target']}"
                speaker = f"{self._agent_steers[input_id]} · {MESSAGE_LABELS[OwnerSteerStatus.PENDING]}"
            self._add("user", speaker, text)
        elif kind in INPUT_TERMINAL_KINDS and (addressed := self._agent_steers.pop(data.get("id"), None)) is not None:
            self.input_texts.pop(data["id"], None)
            block, record = self._steer_blocks.pop(data["id"]), owner_steer_record(event)
            status = record.status if record is not None else OwnerSteerStatus.UNKNOWN
            read = status is OwnerSteerStatus.DELIVERED
            self._relabel(block, addressed if read else f"{addressed} · {MESSAGE_LABELS[status]}")
        elif kind in INPUT_TERMINAL_KINDS:
            preview = self.input_texts.pop(data.get("id"), None)
            steer_id = data.get("id")
            if (steer_block := self._steer_blocks.get(steer_id)) is not None:
                # A rejected steer and its replacement prompt have separate input IDs.
                # Only the original disposition changes this label, even after a replay.
                outcome = data.get("outcome", "delivered")
                if kind == EventKind.INPUT_QUARANTINED:
                    label = "Steer · rejected" if outcome == "rejected" else "Steer · delivery unknown"
                elif kind == EventKind.INPUT_WITHDRAWN:
                    label = "Steer · withdrawn"
                elif kind == EventKind.INPUT_STEERED and outcome == "delivered":
                    label = STEER_SPEAKER
                elif kind == EventKind.INPUT_NOT_DELIVERED or (
                    kind == EventKind.INPUT_STEERED and outcome in {"not_delivered", "rejected", "expired"}
                ):
                    label = STEER_NOT_DELIVERED
                else:
                    label = None
                if label is not None:
                    self._relabel(steer_block, label)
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
                ("/steer ", "/ask ")
            ):
                self.slash_steers.add(data.get("operation"))
            self._add("user", "You", data.get("summary"))
        elif kind == EventKind.SIDE_RECOMMENDATION and not self.core_only:
            self._add("side", AGENT_NAMES["side"], data.get("summary"))
        elif kind in (EventKind.RESEARCH_COMPARISON, EventKind.RESEARCH_COMPARISON_REJECTED):
            from .research_comparison import item as comparison_item

            if observation := comparison_item(event):
                self._add("status", observation.get("label", "Experiment"), observation["text"])
        elif kind in (EventKind.GOAL_CHANGED, EventKind.PLAN_UPDATED):
            from .run_plan import summary

            line = summary(data)
            if kind == EventKind.PLAN_UPDATED and event.turn:
                row = self._plan_rows.setdefault(event.turn, len(self.blocks))
                if row < len(self.blocks):
                    self.blocks[row] = ("status", "", [line])
                    self._dirty = min(self._dirty, row)
                else:
                    self._add("status", "", line)
            else:
                self._add("status", "", line)
        elif kind == EventKind.AGENT_UI_CHANGED:
            if (change := panel_change(data)) is not None:
                self._show_panels(change, event.turn)
            by_agent = (event.get("actor_ref") or {}).get("kind") == "agent"
            if by_agent and data["action"] == "notice":
                self._add("status", "Agent notice", data["text"])
            elif by_agent and data["action"] == "checklist":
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
                # The same clock as every other row and list on this screen.
                label = f"{label} · {approvals.local_clock(committed_at)}"
            if (note := self._turn_notes.of(event["seq"])) is not None:
                label = f"{label} · {note.words(stale=self._turn_notes.stale(note))}"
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
                if (
                    data["role"] == "manager" and cause == "tool.approval_pending"
                    and (effect := self._approval_sources.get(trigger["signal"]["seq"])) is not None
                ):
                    self._approval_sources[event["seq"]] = effect
            elif trigger.get("monitor"):
                cause = f"monitor {trigger['monitor']['monitor']['id']}"
            else:
                cause = woken_by_label(trigger) or "deadline"
            if data["role"] == "core":
                self._core_wake = "agent.message" if trigger.get("message") else cause
                message = trigger.get("message")
                self._core_wake_sender = (
                    self._message_senders.get(message.get("seq")) if isinstance(message, dict) else None)
            if not self.core_only:
                # The native scheduler's recurring cadence is operational trace data.
                if data["key"] == "cadence" and "deadline" in trigger:
                    return
                self._add("status", "", f"{self._actor_for(data['role'])[1]} woken · {cause if trigger.get('monitor') else event_words(cause)}")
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
            grant = standing_approvals.read_grant(data, "approval.grant.set", seq=event["seq"])
            self._add("error", "Auto-approve", standing_approvals.set_line(grant))
        elif kind == EventKind.APPROVAL_GRANT_CLEARED:
            self._add("status", "Auto-approve", standing_approvals.cleared_line(data["reason"]))
        elif kind in (EventKind.BOX_STARTED, EventKind.BOX_COPIED_BACK, EventKind.BOX_AGENT_STARTED, EventKind.BOX_AGENT_FINISHED,
                      EventKind.BOX_AGENT_COPIED_BACK):
            self._add("status", "Box", agent_box.event_line(kind, data))
        elif kind == EventKind.SESSION_LABEL_RAISED:
            self._add("status", "Label", f"This session may have read a file that you labelled {data['label']}. Its text counts as {data['label']} from now on")
        elif kind == EventKind.FOLDER_GRANTED:
            self._add("status", "Extra folder", extra_folder.granted_line(data))
        elif kind == EventKind.FOLDER_REMOVED:
            self._add("status", "Extra folder", extra_folder.removed_line(data))
        elif kind == EventKind.PROVIDER_PAUSED:
            account = by_provider(data["provider"]) if data["reason"] == SIGN_IN_REQUIRED else None
            if account is not None:
                self._add("error", account.label, f"{account.absent} · turns wait")
            else:
                self._add("error", "Provider paused",
                          " · ".join((data["provider"], refusal_words(data["reason"]), "turns wait", "/resume")))
        elif kind == EventKind.PROVIDER_RESUMED and data["reason"] == NOTHING_WAITS:
            # The wait is over, by a move or a withdrawal. Its account may still be signed out.
            account = by_provider(data["provider"])
            self._add("status", data["provider"] if account is None else account.label, "No message waits")
        elif kind == EventKind.PROVIDER_RESUMED:
            self._add("status", "Provider resumed", " · ".join((data["provider"], refusal_words(data["reason"]))))
        elif kind == EventKind.ADVISOR_REVIEW_FINISHED:
            from .review_figures import review_rows

            for row in review_rows(data):
                self._add(*row)
        elif kind == EventKind.ADVISOR_REVIEW_INCOMPLETE:
            self._add("error", "Advisor", "Review incomplete")
        elif kind == EventKind.ADVISOR_HANDOFF_INCLUDED:
            self._add_once("status", "Advisor", "Included in Core’s request")
        elif kind == EventKind.ADVISOR_HANDOFF_RESOLVED:
            self._add("status", "Core", data["disposition"].replace("_", " ").capitalize())
        elif kind == EventKind.ADVISOR_DECISION_ADVANCED:
            self._add("status", "Core", "Advance recorded")
        elif kind == EventKind.ADVISOR_DECISION_BLOCKED:
            self._add("status", "Core", ADVANCE_BLOCKED_WORDS.get(data["reason"], "Advance pending"))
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
                from .side_message_ids import plain_side_message

                destination = "You" if addressed_to_you else self._actor_for(recipient)[1]
                summary = data.get("summary")
                self._add(style, f"{sender}{_TO_CORE if addressed_to_core else f' → {destination}'}{stale_mark(data)}",
                          plain_side_message(side_message_words(advice_text(data)), self._owner_activity.job_names)
                          if isinstance(summary, str) else summary)
        elif self.core_only and kind in {
            EventKind.CORE_NOTIFICATION_REQUESTED, EventKind.NOTIFICATION_REQUESTED,
            EventKind.CORE_USER_NOTIFIED,
        }:
            self._add("side", f"{AGENT_NAMES['side']} → You", data.get("summary"))
        elif kind == EventKind.CONFIG_CHANGED and data["field"] == "model" and not self.core_only:
            scope, model = data["scope"], data["to"]
            self._add(
                "status",
                self._actor_for(scope["role"])[1],
                "Model · " + " ".join(filter(None, (model["model"] or "provider default", model["effort"]))),
            )
        elif kind == EventKind.CONTEXT_CHECKPOINT:
            from .context_checkpoint import saved_checkpoint

            if marker := saved_checkpoint(event):
                self._add("divider", "", str(marker["text"]))
        elif kind == EventKind.CONTEXT_COMPACTED and (
            not self.core_only or self._actor_for(role)[0] == "core"
        ):
            before, after = data["estimated_tokens_before"], data["estimated_tokens_after"]
            self._add("divider", "", f"Context compacted · {before:,}→{after:,} tokens")
        elif kind == EventKind.HISTORY_CARRIED:
            from .carried_history import carried_row

            if (carried := carried_row(data)) is not None:
                self._add(*carried)
        elif kind == EventKind.RUN_FORKED:
            from .carried_history import forked_words

            self._add("divider", "", forked_words(data))
        elif is_file_edit(event):
            if kind == EventKind.EFFECT_PROPOSED:
                self._add("user", "You", data.get("summary"))
            elif self._show_turn(identity, role):
                self._add("error", "Edit rejected", failed_line("", str(data.get("fault") or "")))
        elif kind == EventKind.EFFECT_PROPOSED:
            from .turn_status import NEEDS_YOU

            effect = data.get("effect")
            target = self._effect_words.request(effect) or approvals.effect_target_label(data.get("target"))
            if effect:
                self._auto_completed_effects.discard(effect)
                if target:
                    self.effect_targets[effect] = target
                if event.turn:
                    self._effect_turns[effect] = event.turn
                if target:
                    self._mark_replaced(effect, target)
            self._set_effect(effect, "approval", NEEDS_YOU, target or effect)
        elif kind == EventKind.EFFECT_APPROVAL_REFUSED:
            # An approve that reached a proposal no longer current (07B): one notice row.
            target = approvals.effect_target_label(self.effect_targets.get(data.get("proposal") or "", ""))
            words = _APPROVAL_REFUSED.get(str(data.get("reason")))
            if words and target:
                self._add("status", "Approval refused", f"{target} · {words}")
        elif kind in _OWNER_DECISIONS or (
            kind in approvals.DECISION_EVENT_KINDS and self._show_turn(identity, role)
        ):
            decision = approvals.decision(event, self.effect_targets)
            effect = data.get("effect") if kind in _OWNER_DECISIONS else None
            if (automation := self._effect_words.automation(effect)) is not None:
                decision = replace(decision, actor=automation)
            path = (
                self._extension_read_label(effect) or self._effect_words.request(effect)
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
            if effect and kind != EventKind.EFFECT_SUPERSEDED:
                self._set_effect(effect, "muted" if decision.told else "status", "", self._effect_words.line(
                    effect, _DECISION_ENDS[kind], path, data,
                    self._plugin_reads.context(effect)))
            else:
                # The runtime's fact wins over the client's own inference: one `Replaced · <file>` row.
                detail = path if kind == EventKind.EFFECT_SUPERSEDED else decision.detail().replace(decision.path, path, 1)
                self._set_effect(effect, "muted" if decision.auto_approved else "status", decision.verdict, detail)
        elif (end := EffectEnd.of(kind, data)) is not None and isinstance(effect := data.get("effect"), str):
            decision = self.effect_decisions.get(effect)
            approved = decision is not None and decision.verdict == "Approved"
            if event.turn:
                self._effect_turns.setdefault(effect, event.turn)
            if approved and end is EffectEnd.DONE:
                self._auto_completed_effects.add(effect)
            else:
                self._auto_completed_effects.discard(effect)
            if approved and end is EffectEnd.NOT_DONE:
                # The owner's approval stays on record above the refusal (qfv43: it vanished).
                self._keep_effect_row(effect)
            self._set_effect(effect, "muted" if end is EffectEnd.DONE else "status", "", self._effect_words.line(
                effect, end, self.effect_targets.get(effect), data, self._plugin_reads.context(effect)))
        elif kind == EventKind.SIDE_INTERVENTION_UNRESOLVED:
            self._add_failure("Advisor recommendation not delivered", data.get("reason") or data.get("outcome"))
        elif kind == EventKind.ADVICE_COMPLETED:
            # A failed advice job is a side agent's advice that never reached Core or the
            # user (SYN-6469): always visible, with its typed reason. Done jobs stay silent.
            # Journals from before the job's role: the turn it became has it, and one that never ran was a review.
            ran = self.turns.get(data["job"])
            if (row := job_row(data, *self._actor_for(data.get("role") or getattr(ran, "role", None) or "advisor"))):
                self._add_once(*row)
        elif kind == EventKind.AGENT_STALLED:
            stall = Stall.decode(data)
            self._add("agent-warning", f"◆ {self._actor_for(stall.role)[1]} stalled", stall.label)
        elif kind == EventKind.ROW_SET_ASIDE:
            from .set_aside import SetAside

            self._add("error", *SetAside.decode(data).words)
        elif kind == EventKind.AGENT_MESSAGE_REFUSED:
            name = self._actor_for(data.get("from"))[1]
            self._add_failure(f"{name} message refused", data.get("reason") or data["refusal"]["code"])
        elif kind == EventKind.DELEGATION_REFUSED:
            refusal = DelegationRefusal.from_event(data)
            if refusal is not None:
                # The call's own row says that it was refused and why, and the list of agents what can start now.
                # A call without a row is counted here, so the calls on screen add up (qfg23: "1 tool call" for two).
                if not any(turn == event.turn and self.tools_by_block[block][1]["target"].endswith("delegate_subagents")
                           for (turn, _), block in self.tool_indices.items()):
                    self._add("status", "Subagent limit", " · ".join(("1 call refused", *refusal.labels())))
            elif not self.core_only or data.get("parent") == "core":
                self._add("status", "Delegation declined", "Assignment unavailable")
        elif kind == EventKind.APPROVAL_REFUSED:
            self._add_failure("Approval refused", data["refusal"]["code"])
        elif kind == EventKind.TURN_STEER_REFUSED:
            if data["code"] == "active_turn_not_steerable" and data.get("requeued_as"):
                self._add("status", "Follow-up", "Moved to the next turn")
            else:
                requeued = "requeued as a message" if data.get("requeued_as") else None
                why = " · ".join(filter(None, (known_refusal(data["code"]), requeued)))
                self._add("error", "Steer refused" if why else "", why or "Steer refused")
        elif kind == EventKind.UNKNOWN:
            self._add("status", "Unknown event", f"#{event.sequence}")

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
            if isinstance(payload, TurnFinished) and self._actor_for(role)[0] == "side":
                from .turn_failure import failed_turn

                style, cause = failed_turn(event["payload"])
                if self._side_failures.tell(role, event["payload"], payload.outcome, cause):
                    self._add(style, self._actor_for(role)[1], cause)
            return
        match payload:
            case MessageCompleted():
                expected = self._next_message_index.get(identity, payload.index)
                key = (identity, payload.message_id)
                # A parked Temper turn can emit another provider response. Its
                # message indices restart at zero while journal sequence and IDs
                # still distinguish its messages from the earlier response.
                if payload.index not in (0, expected) or key in self.completed_messages:
                    self._add("error", "Message out of order", f"#{event.sequence}")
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
                if style == "side" and turn is not None and turn.owner_input:
                    self._side_answers.add(event.sequence)
                if style == "core" and len(self.blocks) > before and identity not in self._reply_blocks.values():
                    self._reply_blocks[before] = identity
                # Every file citation contains the literal link delimiter. Rendering is independent.
                if style == "core" and "](" in payload.text:
                    from .live_markdown import cited_files

                    if cited := cited_files(payload.text) - self._cited_files:
                        self._cited_files |= cited
                        self._dirty = 0  # re-render the prompts that carry those files
            case ReasoningSummary():
                self._add("activity", "", payload.text)
            case CheckpointWritten():
                from .context_checkpoint import CHECKPOINT_LABEL

                self._add("activity", "", f"{CHECKPOINT_LABEL} · /event {event.sequence}")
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
                    self._add("error", "Tool result out of order", f"#{event.sequence}")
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
                match payload.outcome:
                    case TurnOutcome.COMPLETED:
                        self._show_open_decisions(identity)
                    case TurnOutcome.CANCELLED:
                        data = event["payload"]
                        label = payload.cancelled_label
                        if data["outcome"].get("reason") == "budget" and data.get("fault"):
                            from .turn_failure import turn_failure_label

                            label = turn_failure_label(data)
                        self._add("status", speaker, label)
                    case TurnOutcome.FAILED | TurnOutcome.REFUSED:
                        from .turn_failure import failed_turn, turn_failure_meta

                        style, cause = failed_turn(event["payload"])
                        fault_obj = event["payload"].get("fault")
                        meta = turn_failure_meta(fault_obj)
                        text = f"{cause}\n{meta}" if meta else cause
                        self._add(style, speaker, text)
                        if role == "core":
                            self._failed_turn = identity
                    case TurnOutcome.UNKNOWN:
                        self._add("status", speaker, "Ended")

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
        waited = self._waits.observe(kind, event.turn, data)
        # A denied or put off call never runs: its row waits until the call ends.
        if waited is not None and kind not in (EventKind.EFFECT_DENIED, EventKind.EFFECT_DEFERRED) and (block := self.tool_indices.get(waited)) is not None:
            self._settle_tool_effect(block)
        if kind in ("tool.settled", "tool.approval_pending"):
            # `tool.approval_pending` links the call before a revoke can arrive (qha43).
            call, effect = data.get("call_id"), data.get("effect_id")
            if isinstance(call, str) and isinstance(effect, str) and effect:
                self._tool_effects[(event.turn, call)] = effect
                if (block := self.tool_indices.get((event.turn, call))) is not None:
                    self._settle_tool_effect(block)
        elif kind == EventKind.EFFECT_REFUSED and isinstance(effect := data.get("effect"), str):
            self._refused_effects.add(effect)
        elif (effect := self._command_results.observe(kind, data)) is not None:
            # A command that failed never reads like one that succeeded.
            for call, linked in self._tool_effects.items():
                if linked == effect and (block := self.tool_indices.get(call)) is not None:
                    self._settle_tool_effect(block)
        elif kind in (EventKind.EFFECT_SUPERSEDED, approvals.EFFECT_INVALIDATED) and isinstance(
            effect := data.get("effect"), str
        ):
            if kind == EventKind.EFFECT_SUPERSEDED:
                self._superseded_effects.add(effect)
            elif data.get("reason") == "grant_revoked":
                self._revoked_effects.add(effect)
                # A read revoked while it still awaited approval (qna43): its `Needs you` row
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
        state = self._waits.state(self._tool_keys[block], tool["state"])
        if replaced and state in {"declined", RUNNING, WAITING, "superseded"}:
            state = "replaced"
        if effect in self._revoked_effects and tool["state"] in {"failed", "declined", RUNNING, WAITING}:
            state = "revoked"  # stays Revoked when the refused execute finishes it (qha43)
        # A withdrawn proposal also finishes as declined. The journal records who withdrew it.
        decision = self.effect_decisions.get(effect) if effect else None
        preview = () if state == "replaced" else tool["preview"]
        if state == "declined" and decision is not None and decision.cancelled_by:
            state = "cancelled"
            preview = tuple(line for line in preview if line.strip() != "Owner declined workspace change")
        if state == "revoked" and effect not in self._refused_effects:
            # A revoke the runtime settled at once (no apply): the Revoked row says it all;
            # its `Refused (plugin_grant_revoked)` preview would repeat it (a4854cda3).
            preview = tuple(line for line in preview if not is_refusal(line, "plugin_grant_revoked"))
        exit_code = self._command_results.exits.get(effect, tool["exit_code"])
        if (subject, state, preview, exit_code) != (tool.get("subject"), tool["state"], tuple(tool["preview"]), tool["exit_code"]):
            self.tools_by_block[block] = identity, {**tool, "subject": subject or None, "state": state,
                                                    "preview": preview, "exit_code": exit_code}, sequence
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
        idle = not_needed(finish.preview)
        self.tools_by_block[block] = identity, {
            "target": tool["target"], "subject": tool.get("subject"), "state": NOT_NEEDED if idle else finish.outcome,
            "exit_code": finish.exit_code, "duration_ms": finish.duration_ms,
            "preview": () if idle else finish.preview, "omitted_lines": finish.omitted_lines,
        }, sequence
        for call in self._retries.finished(identity, self._tool_keys[block][1], self.tools_by_block[block][1]):
            refused = self.tool_indices[identity, call]
            _, first, at = self.tools_by_block[refused]
            self.tools_by_block[refused] = identity, first | {"state": RETRIED, "preview": (), "omitted_lines": 0}, at
            self._dirty = min(self._dirty, refused)

    def _show_panels(self, change: PanelChange, turn: str | None) -> None:
        """Each panel that is there has one row; the row of a panel that is gone goes too."""
        rows, key = self._panel_rows, change.written
        shown = self.turns.get(turn)
        if key is not None and rows.place(key, turn, core=shown is not None and shown.role == "core") is Place.HERE:
            if (earlier := rows.blocks.get(key)) is not None:
                self.blocks[earlier] = ("muted", "", [])
                self._tool_keys.pop(earlier, None)
                self._dirty = min(self._dirty, earlier)
            block = rows.blocks[key] = len(self.blocks)
            self._tool_keys[block] = key
            self.blocks.append(("muted", "Panel", []))
        for panel, block in rows.blocks.items():
            title = change.titles.get(panel)
            parts = [] if title is None else [f"{title} ›"]
            if self.blocks[block][2] != parts:
                self.blocks[block] = ("muted", "Panel", parts)
                self._dirty = min(self._dirty, block)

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
            earlier: list[Definition] = []
            segments = self._live_segments(stream)
            for place, (index, parts) in enumerate(segments):
                block = (style, speaker, parts)
                key = index, style, speaker
                state = self._live_markdown.get(key)
                prose = min(width, self.prose_width)
                if state is None or state.width != prose or state.code_width != width:
                    from .live_markdown import LiveMarkdown

                    state = LiveMarkdown(prose, width)
                live[key] = state
                pending.setdefault(index, []).append(self._render_block(
                    index, block, state, width, self._macros.before(index, block).with_all(earlier, Owner.AGENT),
                ))
                if place + 1 < len(segments):
                    from .transcript_markdown import definitions_in

                    earlier.extend(definitions_in("".join(parts)))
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
        carded: frozenset[str] = frozenset(), consolidate_tools: bool = False,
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
        if carded != self._carded:
            for effect in carded ^ self._carded:
                if (block_index := self.effect_indices.get(effect)) is not None:
                    self._dirty = min(self._dirty, block_index)
            self._carded = carded
        frame = self._frame
        groups = tuple(activity_groups)
        self._macros.follow(self.blocks, self._dirty)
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
                expanded_auto_groups=expanded_auto_groups, unfolded=self._failed_turn, speeds=self._speeds,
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
                *self._render_block(index, block, None, width, self._macros_for(index, block)),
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
                cards = self._cards_at(index)
                if cards:
                    from .result_card_rows import result_rows

                # Inside the rows of its call, so a closed group hides it with the call.
                for card in cards:
                    if not card.stands:
                        rows.extend(result_rows(card, width))
                if link := self.tool_links.get(index):
                    anchor, kind, parent = link
                    _, tool, _ = self.tools_by_block[index]
                    settled = (
                        tool["state"] in (ToolOutcome.COMPLETED, RETRIED, NOT_NEEDED) and tool["exit_code"] in (None, 0)
                        and index not in self.protected_tools
                    )
                    success = settled and index not in self.tool_files
                    frame.set_tool(index, ToolRows(
                        anchor, parent, kind, success, content_start, len(rows),
                        settled=settled, target=tool["target"],
                    ))
                # Below the rows that a closed group hides, so a view stays where it was made.
                if views := self._views_at(index):
                    from .inline_view_rows import inline_rows

                    for view in views:
                        rows.extend(inline_rows(view, width))
                for card in cards:
                    if card.stands:
                        rows.extend(result_rows(card, width))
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

    def latest_answer(self) -> LatestAnswer | None:
        """The final Core block, or the side agent's block that answers the owner's latest question.

        Skips earlier progress before a child completed; a side agent's unasked note is no answer.
        """
        for index in range(len(self.blocks) - 1, -1, -1):
            style, speaker, _ = self.blocks[index]
            sequence = self._block_sequences[index]
            if style == "user":
                break
            if style == "core" or (style == "side" and sequence in self._side_answers):
                span = self.block_rows.get(sequence)
                return LatestAnswer(span[0], style, speaker) if span else None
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
                *self._render_block(index, block, None, width, self._macros_for(index, block)),
            )
            self._caught_up += 1
            return budget - 1
        deferred.add(index)
        return budget

    def _is_suppressed_approval(self, index: int, style: str) -> bool:
        effect = self._effect_by_block.get(index)
        return (
            style == "approval"
            and effect is not None
            and effect in self._carded
            and effect not in self._open_after_turn
        )

    def _validity(self, index, block):
        """Inputs besides the block itself that its rows depend on."""
        if block[0] == "tool":
            _, tool, sequence = self.tools_by_block[index]
            return sequence, tool, self.tool_files.get(index)
        if card := self._automation_card(index, block[0]):
            return card
        if block[0] == "approval":
            return self._is_suppressed_approval(index, block[0])
        if block[0] == "user":
            return len(self._cited_files), self._is_queued(index)
        return self._macros_for(index, block)

    def _is_queued(self, index: int) -> bool:
        return any(self._input_blocks.get(identity) == index for identity in self._queued)

    def hold_queued(self, queued: frozenset[str]) -> None:
        """The messages that the queue above the message box lists. The talk does not show them a second time."""
        if changed := [self._input_blocks[key] for key in queued ^ self._queued if key in self._input_blocks]:
            self._dirty = min(self._dirty, *changed)
        self._queued = queued

    def hold_manuscript(self, scope: Scope) -> None:
        """The macros of the project's manuscript, which hold in the whole conversation."""
        if self._macros.hold_manuscript(scope):
            self._dirty = 0

    def hold_automations(self, view: AutomationsView, through: int) -> bool:
        """The list of automations, read after the event THROUGH. Only the cards that changed are drawn again."""
        changed = self._automation_talk().hold(view, through)
        self._dirty = min(self._dirty, *changed) if changed else self._dirty
        return bool(changed)

    def hold_inline(self, views: InlineViews) -> None:
        """The live views as they are now. Only the calls whose views changed are drawn again."""
        changed = {key for key in {*views, *self._inline} if views.get(key) != self._inline.get(key)}
        self._inline = views
        for key in changed:
            if (index := self.tool_indices.get(key)) is not None:
                self._dirty = min(self._dirty, index)

    def hold_results(self, cards: ResultCards, *, ticked: bool = False) -> None:
        """The cards of connected tools as they are now. A clock that moved draws only the cards that run."""
        changed = {key for key in {*cards, *self._results} if cards.get(key) != self._results.get(key)}
        if ticked:
            changed |= {key for key, held in cards.items() if any(card.since is not None for card in held)}
        self._results = cards
        for key in changed:
            if (index := self.tool_indices.get(key)) is not None:
                self._dirty = min(self._dirty, index)

    def _cards_at(self, index: int) -> tuple[Card, ...]:
        return self._results.get(self._tool_keys.get(index), ()) if self._results else ()

    def _views_at(self, index: int) -> tuple[InlineView, ...]:
        return self._inline.get(self._tool_keys.get(index), ()) if self._inline else ()

    def _macros_for(self, index, block) -> Scope:
        """What BLOCK can use of the macros defined before it: a new one that it does not use never renders it again."""
        if not self.core_only or block[0] not in {"core", "side", "agent"}:
            return NO_MACROS
        return self._macros.before(index, block).for_text("".join(block[2]))

    def _render_block(self, index, block, live: LiveMarkdown | None, width, scope: Scope):
        """Return style and rows for one block; `live` carries a streaming block's state, SCOPE the macros before it.

        In the Core transcript a side agent's or subagent's text opens with its name.
        """
        if block[0] == "user" and self._is_queued(index):
            return block[0], ()
        style, rows = self._render_block_body(index, block, live, width, scope)
        speaker = block[1]
        if self.core_only and rows and style in {"side", "agent"} and speaker and not self._lead(block):
            header = Row(style, fit_cells(speaker, min(width, self.prose_width)))
            return style, (header, *rows)
        return style, rows

    def _lead(self, block) -> str:
        """The marker a Core-transcript user block paints before its text."""
        style, speaker, _ = block
        if self.core_only and style == "side" and speaker and _TO_CORE in speaker:
            return f"{speaker} › "
        return f"{speaker} › " if self.core_only and style == "user" and speaker else ""

    def _render_block_body(self, index, block, live: LiveMarkdown | None, width, scope: Scope):
        style, speaker, parts = block
        if self._is_suppressed_approval(index, style):
            return style, ()
        text = "".join(parts)
        if style == "core":
            # `[used:id]` is Core's word to this screen: F3 shows it as the subagent's state, not as text.
            text = without_handoff_markers(text) if live is None else without_live_handoff_markers(text)
        if not text.strip():
            return style, ()
        if style == "tool":
            _, tool, sequence = self.tools_by_block[index]
            return style, tuple(Row(*row) for row in tool_rows(tool, width, sequence, self.tool_files.get(index, ())))
        if card := self._automation_card(index, style):
            from .automation_talk import card_rows

            return style, card_rows(card, width)
        prose = min(width, self.prose_width)
        if style == "side" and (lead := self._lead(block)):
            # `Manager → Core › text`: one block, wrapped under its label, never markdown-headed.
            from .transcript_markdown import inline_formulas

            if (shown := inline_formulas(text, scope)) != text:
                spans = tuple((Span(line),) for line in wrap_text(lead + shown, prose))
                return style, tuple(Row(style, line) for line in sourced_markdown(text, spans))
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
            used = scope.for_text(settled)
            after = scope
            if tail:
                from .transcript_markdown import definitions_in

                after = scope.with_all(definitions_in(settled), Owner.AGENT)
            if live is not None and live.open_fence:
                # The open fence's code wraps at the pane width, the prose above it does not.
                cut = live.fence_start - len(settled)
                return style, _with_tail(style, _with_tail(
                    style, _settled_rows(style, plain, prefix + settled, width, prose, used),
                    live.wrap(plain, prefix + tail[:cut].removesuffix("\n"), gutter=prefix)
                    if tail[:cut].strip() else (),
                ), live.code(plain, tail[cut:]))
            if live is not None:
                text = settled + tail
            if _MARKDOWN_SYNTAX.search(settled):
                rows = [Row(style, line) for line in _markdown_block_rows(settled, width, prose, used)]
                return style, _with_tail(style, tuple(rows), _tail_rows(style, plain, prefix, tail, live, prose, after))
            if live is not None:
                if not _MARKDOWN_SYNTAX.search(tail):
                    return style, live.wrap(plain, prefix + text, gutter=prefix)
                return style, _with_tail(
                    style, _settled_rows(style, plain, prefix + settled, width, prose, used),
                    _tail_rows(style, plain, "" if settled else prefix, tail, live, prose, after),
                )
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
def _settled_rows(style, plain, settled, width, prose, scope):
    """Rows of a live block's settled text above an open fence (unchanged while it grows)."""
    if _MARKDOWN_SYNTAX.search(settled):
        return tuple(Row(style, line) for line in _markdown_block_rows(settled, width, prose, scope))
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
    return "Scheduled check ›" if cause == "deadline" else f"{cause} ›" if cause in WOKEN_BY_LABELS.values() else "Woken ›"


# The label suffix of a side agent's message addressed to Core in the Core transcript.
_TO_CORE = " → Core"

# `panel_update receipt: {"status":"mounted","panel_id":"live-open-reviews",…}. Mounted …`
_TOOL_RECEIPT = re.compile(r"\s*(?P<tool>[a-z][a-z_]*) receipt:\s*(?P<body>\{.*?\})(?=\.?\s|\.?$)", re.DOTALL)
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

# A tail longer than this streams as plain text: laying it out on every delta would cost a frame.
_LIVE_MARKDOWN_CHARS = LIMITS.live_markdown_chars_max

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


def _tail_rows(style, plain, prefix, tail, live, prose, scope):
    """The unfinished end of a streaming reply, laid out as it will be once it is finished."""
    if not tail:
        return ()
    from .live_markdown import plain_inline
    from .transcript_markdown import held_back

    tail = held_back(tail).rstrip()
    if not tail.strip():
        return ()
    if len(tail) > _LIVE_MARKDOWN_CHARS or not _MARKDOWN_SYNTAX.search(tail):
        return live.wrap(plain, prefix + plain_inline(tail), gutter=prefix)
    return tuple(Row(style, line) for line in _markdown_rows(tail, prose, scope.for_text(tail)))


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


def _settled_markdown(text: str) -> tuple[str, str]:
    from .live_markdown import settled_markdown

    return settled_markdown(text)


def conversation_rows(events, width, *, core_only=False, live_transcript=None):
    """Return styled text or Markdown segments for an ordered run history."""
    projection = ConversationProjection(
        core_only=core_only,
        stream_anchors=live_transcript.stream_anchors if live_transcript is not None else None,
    )
    for event in events:
        projection.observe(event)
    return list(projection.rows(width, live_transcript=live_transcript))


def __getattr__(name: str):
    if name in ("failed_turn", "turn_failure_label"):
        from . import turn_failure

        value = getattr(turn_failure, name)
    elif name == "memory_command_echo":
        from .memory_labels import memory_command_echo as value
    elif name in ("carried_row", "forked_words"):
        from . import carried_history

        value = getattr(carried_history, name)
    elif name in ("CHECKPOINT_LABEL", "saved_checkpoint"):
        from . import context_checkpoint

        value = getattr(context_checkpoint, name)
    elif name == "SetAside":
        from .set_aside import SetAside as value
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
