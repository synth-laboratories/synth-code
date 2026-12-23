"""Bounded push-to-curses coordination for mounted and inline plugin views."""

from __future__ import annotations

import curses
import json
import os
import shlex
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from . import ui_trace
from .activity_grouping import AUTO_GROUP_PREFIX
from .approvals import (
    NOT_CONFIRMED,
    ApprovalKey,
    ApprovalQueue,
    ApprovalsUnavailable,
    Decided,
    DecisionRequest,
    DecisionResult,
    run_decision,
)
from .automation_model import Snapshot
from .blocks import BLOCK_SURFACE_PREFIX
from .cards_due import CardsDue, changes_cards
from .cells import cell_width
from .client import Rejected
from .edition import Edition, SubagentsPack, side_agents_available
from .fault_words import failed_line
from .file_edit_facts import is_file_edit
from .input_owner import APPROVAL_KEYS
from .job_surface import JOB_PACKS, project_job
from .job_tray import JobRow
from .labels import code_label
from .limits import LIMITS
from .live_job_updates import LiveJobUpdates
from .live_turns import submit, wake_after
from .omission import fit_rows, more_marker
from .panel_mux_runner import PanelMuxError
from .panel_screenshot import (
    capture_multiplexer_overview_screenshot,
    capture_panel_screenshot,
)
from .paused_measurement import PANEL_POLL_MS, PausedMeasurements
from .plugin_host import SurfaceHost
from .rex_protocol import ProgramStatus
from .rex_tool_selection import RexToolSelection
from .rex_view import float_tool, job_action
from .source_measurement import SourceMeasurement
from .surface_adapters import TuiHostAdapter
from .surface_graph import (
    SceneSpec,
    SurfaceGraphError,
    SurfaceGraphStore,
    SurfaceRecord,
    SurfaceVisibility,
    TrustState,
)
from .surface_lua import (
    LuaScriptSource,
    LuaSurfaceOrchestrator,
    SurfaceLuaError,
    redact_surface_text,
    verify_lua_syntax,
)
from .surface_runtime import (
    SurfaceRuntime,
    _map_placement,
    _surface_record_to_panel_dict,
    refresh_session_panels,
)
from .terminal_agent_ui import AgentUi
from .terminal_glyph_preview import GlyphPreview
from .terminal_notices import DesktopNotices
from .tool_follow import ToolAction, ToolFollow, ToolRecords
from .ui_worker import PENDING, CallKind, Failed, UiJob, UiWorker, WorkerBusy
from .view import InputEventKind, fit_cells
from .views import Extent, Slot, ViewFrame
from .views.tiling import WIDE_COLUMNS

_LAYOUT_EVENTS = {
    "approval.requested",
    "approval.resolved",
    "approval.closed",
    "effect.proposed",
    "effect.approved",
    "effect.denied",
    "effect.deferred",
    "effect.superseded",
    "effect.approval.refused",
    "effect.refused",
    "effect.settled",
    "turn.finished",
}
_SOURCE_REQUESTS_MAX = LIMITS.source_snapshot_requests_max


HIDDEN_PANEL_KIND = "Panel"


def compact_panel_rows(capacity: int) -> int:
    """Rows of the panel band above the composer: three on a 24-row terminal, more when taller."""
    scaled = min(LIMITS.compact_panel_rows_tall_max, capacity // LIMITS.compact_panel_capacity_rows_per_row)
    return min(max(LIMITS.compact_panel_rows_max, scaled), capacity // 3)


def hidden_mounts_notice(names: list[str], *, size_bound: bool = True) -> str:
    """One muted row naming, by human name, the mounts the router had no room to place.

    ``names`` are display names, never mount ids; repeats collapse to ``Name ×N``.
    ``size_bound`` is true only when a taller terminal would give the band more rows.
    """
    counts = Counter(names)
    shown = ", ".join(name if count == 1 else f"{name} ×{count}" for name, count in counts.items())
    if not size_bound:
        noun = "panel" if len(names) == 1 else "panels"
        return f"{len(names)} {noun} hidden · {shown}"
    noun = "panel" if len(names) == 1 else "panels"
    return f"{len(names)} {noun} hidden · no room at this size · {shown}"


def hidden_mounts_badge(mount_ids: list[str]) -> str:
    """The header badge naming how many mounts an approval, overlay, mode or menu is hiding."""
    noun = "panel" if len(mount_ids) == 1 else "panels"
    return f"{len(mount_ids)} {noun} hidden" if mount_ids else ""


def plugin_host_notices(host: SurfaceHost) -> list[str]:
    """Muted rows for plugin-host cuts the owner must see: refused sources and dropped receipt pins."""
    rows = []
    if (refused := host.last_refused) is not None:
        noun = "source" if host.sources_refused == 1 else "sources"
        rows.append(
            f"{host.sources_refused} panel {noun} left out · at most {refused.maximum} at once"
        )
    if evicted := host.receipt_pins_evicted:
        noun = "" if evicted == 1 else "s"
        rows.append(
            f"{evicted} older pinned result{noun} dropped"
            f" · at most {LIMITS.plugin_host_receipt_pins_max} at once"
        )
    return rows


def _fetch_approvals(client, workspace) -> ApprovalQueue:
    queue = ApprovalQueue()
    queue.sync(client, workspace)
    return queue


@dataclass(frozen=True, slots=True)
class _InFlightDecision:
    """An approve/deny running on the worker, with the trace facts of the key that started it."""

    request: DecisionRequest
    job: UiJob[DecisionResult]
    source: str
    key: str
    input_kind: InputEventKind


def _inline(fn, *args, **kwargs) -> Future:
    """Submitter that runs on the caller's thread: for headless callers and tests only."""
    future: Future = Future()
    try:
        future.set_result(fn(*args, **kwargs))
    except Exception as error:  # noqa: BLE001 - handed to UiJob.outcome, which classifies or re-raises it
        future.set_exception(error)
    return future


class SnapshotFault(Enum):
    """Why a source snapshot could not hydrate its panel."""

    UNREACHABLE = "unreachable"  # the daemon request failed in transport
    MALFORMED = "malformed"  # the daemon answered with a snapshot the host could not read


class SnapshotFailed(RuntimeError):
    """A source snapshot failed; its panel falls back to live frames and the owner sees why."""

    code = "source_snapshot_failed"

    def __init__(self, source: str, cause: OSError | ValueError | KeyError | TypeError):
        self.fault = SnapshotFault.UNREACHABLE if isinstance(cause, OSError) else SnapshotFault.MALFORMED
        super().__init__(failed_line("Panel not updated", cause))
        self.source = source
        self.cause = cause


class TerminalExit(Enum):
    RELOAD = "reload"


class TerminalSurfaces:
    def __init__(
        self, client, wake: Callable[[], None], host: SurfaceHost | None = None, *, workspace=None,
        worker: UiWorker | None = None,
        rex_server: str | None = None,
        subagents_pack: Callable[[], SubagentsPack] = lambda: SubagentsPack.OFF,
        automations: Callable[[], Snapshot | None] = lambda: None,
    ):
        self.client = client
        # The run's subagents pack switch (SYN-6299): a pack-off public run opens no side panel.
        self.subagents_pack = subagents_pack
        self._tray_request: Future | None = None
        self._tray_refresh = 0.0
        self._tray_items: tuple[SurfaceRecord, ...] = ()
        # The terminal passes its threaded worker; without one, decisions run inline.
        self.worker = UiWorker(_inline) if worker is None else worker
        self._decision: _InFlightDecision | None = None
        self._decision_message: str | None = None
        self.workspace = workspace
        self.paused_measurements = PausedMeasurements(
            client, automations, lambda read: self.worker.submit(CallKind.DAEMON, read).future,
        )
        self.agent_ui = AgentUi()
        self._agent_write: Future | None = None
        self.host = (
            SurfaceHost(run=getattr(client, "run", None)) if host is None else host
        )
        self.glyph_preview = GlyphPreview(client, self.agent_ui, self.host)
        self.program_status = ProgramStatus.connect(
            client,
            server=rex_server,
            cwd=None if workspace is None else Path(workspace).resolve(),
        )
        self.rex_tools = (
            RexToolSelection.connect(sys.stdout)
            if self.program_status is not None and getattr(self.program_status, "status_enabled", True)
            else None
        )
        self.wake = wake
        # Header badge while protected UI (approval, overlay, mode, slash menu) hides mounts.
        self.hidden_badge = ""
        self._observe: Future | None = None
        self._write: Future | None = None
        self._sources: dict[str, tuple[int, Future]] = {}
        self._hydrated: set[str] = set()
        self._source_index: set[str] | None = None
        self._dirty = False
        self._online = False
        self._catching_up = False
        self._epoch = 0
        self._focus_generation = 0
        self._observe_focus_generation = 0
        self._write_focus_generation = 0
        self.frame: ViewFrame | None = None
        self.status = ""
        self.side_panel_requested = False
        self.group_focus: str | None = None
        self.auto_group_expanded: set[str] = set()
        self.tool_follow = ToolFollow()
        self._tool_records: ToolRecords | None = None
        self._tool_records_key = None
        self._float_tool: Future | None = None
        self._job_updates = LiveJobUpdates()
        self._desktop_notices = DesktopNotices(sys.stdout)
        self.approvals = ApprovalQueue()
        self.cards_due = CardsDue()
        self._approvals_dirty = False
        self._approvals_sync: Future | None = None
        # Local decisions made; a sync launched before the latest one may predate it.
        self._approvals_decided = 0
        self._approvals_sync_decided = 0
        self.approvals_unavailable: ApprovalsUnavailable | None = None
        # The latest source snapshot that failed; None once nothing has failed.
        self.snapshot_failure: SnapshotFailed | None = None

    def close_cleanly(self) -> None:
        close = getattr(self.program_status, "close_cleanly", None)
        if callable(close):
            close()

    def refresh_resume(self) -> None:
        report = getattr(self.program_status, "report_resume", None)
        if callable(report):
            report()

    @property
    def edition(self) -> Edition:
        # A client that never reported its edition gets the narrower public privileges.
        return getattr(self.client, "edition", Edition.PUBLIC)

    def _request(self, op: str, **fields) -> Future:
        return wake_after(submit(self.client.send, op, **fields), self.wake)

    def observe(self, frame) -> None:
        self.agent_ui.observe(frame)
        kind = frame["type"]
        if kind in {"resyncing", "refused", "disconnected"}:
            self.host.disconnected()
            self._job_updates.pending.clear()
            self._hydrated.clear()
            self._source_index = None
            self._online = False
            self._catching_up = False
            self._epoch += 1
        elif kind == "history":
            self._catching_up = True
            metadata = frame.get("state") or frame["history"]
            if (view_state := metadata.get("view_state")) is not None:
                self.host.set_layout(view_state)
            self._approvals_dirty = True
            self.cards_due.expect(frame["history"].get("approvals", ()))
            for asked in frame["history"].get("approvals", ()):
                self.approvals.asked(asked)
            if frame["history"].get("approvals"):
                self.host.approval_pending = True
                self._focus_generation += 1
            self.host.seed_receipt_pins(metadata.get("tool_pins", ()))
            self.host.seed_answers(frame["history"])
            if "sources" in metadata:
                # Index entries omit views. Declared producers are renderable only
                # after their full registration is hydrated from a source snapshot.
                self._source_index = {source["source"] for source in metadata["sources"]}
            for source in metadata.get("sources", ()):
                self.host.registration(source)
        elif kind == "caught_up":
            self._catching_up = False
            self._dirty = self._online = True
        elif kind == "event":
            event = frame["event"]
            self._desktop_notices.observe(event, online=self._online)
            if changes_cards(event["kind"]):
                self._approvals_dirty = True
                self.cards_due.expect((event,))
                self.approvals.asked(event)
                self.approvals.observe(event)
            if is_file_edit(event):
                return
            self.host.event(event)
            if event["kind"] == "source.registered":
                source_id = event.get("payload", {}).get("source")
                if isinstance(source_id, str):
                    self._hydrated.discard(source_id)
                    if self._source_index is not None:
                        self._source_index.add(source_id)
            if (
                event["kind"] == "agent.panel_requested"
                and event["payload"]["panel"] == "side_agent"
                and self._online
                and side_agents_available(self.edition, self.subagents_pack())
            ):
                self.side_panel_requested = True
            if event["kind"] in _LAYOUT_EVENTS:
                self._focus_generation += 1
                self._dirty = True
            if event["kind"] in {"approval.requested", "effect.proposed"}:
                self.host.approval_pending = True
        elif kind == "live":
            body = frame["frame"]
            if body.get("kind") == "view.changed":
                if "layout" in body:
                    self.host.set_layout(body)
                elif body["revision"] >= self.host.layout.revision:
                    self._dirty = True
            elif self._coalesced_job_frame(body):
                self._job_updates.retain(body)
            else:
                self.host.live(body)

    def _coalesced_job_frame(self, body) -> bool:
        if body.get("kind") != "source.frame":
            return False
        frame = body.get("frame")
        identity = body.get("source")
        if not isinstance(frame, dict) or not isinstance(identity, str):
            return False
        revision = frame.get("revision")
        if frame.get("mode") != "latest_value" or type(revision) is not int or revision < 0:
            return False
        source = self.host.sources.get(identity)
        return source is not None and source.pack.manifest.id in JOB_PACKS

    def live_timeout_ms(self, now: float) -> int | None:
        updates = self._job_updates.timeout_ms(now)
        click = self.rex_tools.timeout_ms(now) if self.rex_tools is not None else None
        pause = PANEL_POLL_MS if self.workspace is not None and any(
            source.registration_sha256 is not None and "measurement" in source.facts.get("state", {})
            for mount in self.host.layout.mounts if (source := self.host.declared.get(mount.source_id)) is not None
        ) else None
        return min((timeout for timeout in (updates, click, pause) if timeout is not None), default=None)

    def select_rex_tool(self, visible: dict, *, permitted: bool) -> bool:
        if self.rex_tools is None:
            return False
        key = self.rex_tools.selection(time.monotonic())
        if key in visible and permitted and not self.approval_pending:
            self.group_focus = None
            self.tool_follow.selected = key
            return True
        return False

    @property
    def approval_pending(self) -> bool:
        """A card is queued, or the daemon focused an approval surface."""
        return bool(self.approvals.cards) or self.host.approval_pending

    def _approval_state(self) -> str:
        if not self.approvals.cards:
            return "empty"
        return "diff" if self.approvals.full else "card"

    def approval_key(
        self, key: str, *, painted: tuple[str, str] | None, input_kind: InputEventKind
    ) -> str | None:
        """Apply a key only to the effect/digest that was actually painted."""
        card = self.approvals.focused
        if card is None or key not in APPROVAL_KEYS:
            return None
        matched = painted == (card.effect, card.digest)
        if not matched or input_kind is not InputEventKind.KEY:
            return None
        source = self._approval_state()
        request = self.approvals.begin(key)
        if isinstance(request, str):
            return request  # refused: a decision is in flight; no state changed
        if request is None:
            # A card that hides a part takes no approval yet: that key did nothing.
            if key == ApprovalKey.VIEW.value or (card.effect, card.digest) not in self.approvals.unread:
                ui_trace.emit("approval", "view", source=source, target=self._approval_state(),
                              key=key, painted=matched, input_kind=input_kind)
            return None
        try:
            job = self.worker.submit(CallKind.DAEMON, run_decision, self.client, request)
        except WorkerBusy as busy:
            self.approvals.deciding = None
            return str(busy)
        # A sync launched before this decision may still list the card: discard it.
        self._approvals_decided += 1
        self._decision = _InFlightDecision(request, job, source, key, input_kind)
        settled = self._drain_decision()
        return settled if settled is not None else self.approvals.status

    def _drain_decision(self) -> str | None:
        """Fold a finished decision into the queue; return its status line once."""
        if self._decision is None:
            return None
        flight = self._decision
        request = flight.request
        outcome = flight.job.outcome()
        if outcome is PENDING:
            return None
        self._decision = None
        self.cards_due.effects |= {request.effect}  # Its card goes now, its row comes with the fact.
        if isinstance(outcome, Failed):
            self.approvals.deciding = None
            message = f"{NOT_CONFIRMED[request.verdict]} · {request.target} · {outcome}"
        else:
            message = self.approvals.settle(request, outcome.value)
        # The decision changed daemon state; a sync launched while it ran may predate it.
        self._approvals_decided += 1
        # Classify by the daemon's typed result, not the card count: a sync may already have
        # removed the decided card, and that approval still happened.
        decided = not isinstance(outcome, Failed) and isinstance(outcome.value, Decided)
        action = request.verdict.value if decided else "stale"
        ui_trace.emit("approval", action, source=flight.source, target=self._approval_state(),
                      key=flight.key, painted=True, input_kind=flight.input_kind)
        self._approvals_dirty = True
        return message

    def carded(self, *, covered: bool) -> frozenset[str]:
        """The proposals that get no row in the talk. A card on screen, not COVERED by a page, speaks for
        the ones behind it, and nothing stands in for a card on its way."""
        shown = () if covered else self.approvals.cards
        return self.cards_due.effects | {card.effect for card in shown}

    def take_decision_message(self) -> str | None:
        """The status line of a decision that finished since the last frame, if any."""
        message, self._decision_message = self._decision_message, None
        return message

    def _update_approvals(self) -> None:
        if self._approvals_sync is not None and self._approvals_sync.done():
            future, self._approvals_sync = self._approvals_sync, None
            try:
                queue = future.result()
                if self._approvals_sync_decided != self._approvals_decided:
                    # Read before a local decision: it would resurrect the decided card.
                    # The decision marked the queue dirty, so a fresh sync follows below.
                    queue = None
            except ApprovalsUnavailable as error:
                # Keep the last good cards and the shared status; the queue reports its own outage.
                self.approvals_unavailable = error
            else:
                self.approvals_unavailable = None
                if queue is not None:
                    queue.carry(self.approvals)
                if queue is not None and queue.cards != self.approvals.cards:
                    source = self._approval_state()
                    # A changed queue opens on the summary card (specs/ui_approval.toml: sync
                    # from details lands on card or empty). Keeping the details page across it
                    # showed a peer's approval of the focused card as an unannounced diff→diff.
                    queue.deciding = self.approvals.deciding
                    self.approvals = queue
                    ui_trace.emit("approval", "sync", source=source, target=self._approval_state())
            if not self._approvals_dirty:
                self.cards_due.effects = frozenset()
        if self._approvals_dirty and self._approvals_sync is None:
            self._approvals_dirty = False
            self._approvals_sync_decided = self._approvals_decided
            self._approvals_sync = wake_after(
                submit(_fetch_approvals, self.client, self.workspace), self.wake
            )

    def _is_unregistered_source_refusal(self, identity: str, error: Exception) -> bool:
        return (
            isinstance(error, Rejected)
            and (error.refusal or {}).get("code") == "unknown_source"
            and identity not in self.host.sources
        )

    def update(self) -> None:
        for body in self._job_updates.drain(time.monotonic()):
            self.host.live(body)
        if self._float_tool is not None and self._float_tool.done():
            future, self._float_tool = self._float_tool, None
            try:
                future.result()
            except (OSError, ValueError, TimeoutError) as error:
                self.status = failed_line("Not floated", error)
        if (message := self._drain_decision()) is not None:
            self._decision_message = message
        self._update_approvals()
        if self._agent_write is not None and self._agent_write.done():
            request, self._agent_write = self._agent_write, None
            try:
                request.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.status = failed_line("Panels not changed", error)
        if self._write is not None and self._write.done():
            future, self._write = self._write, None
            self._accept_layout(
                future, report=True, focus_generation=self._write_focus_generation
            )
        if self._observe is not None and self._observe.done():
            future, self._observe = self._observe, None
            if self._online:
                self._accept_layout(
                    future,
                    report=False,
                    focus_generation=self._observe_focus_generation,
                )
        if self._online and self._dirty and self._observe is None:
            self._dirty = False
            self._observe_focus_generation = self._focus_generation
            self._observe = self._request("ui_manage", action="observe", args={})
        for identity, (epoch, future) in tuple(self._sources.items()):
            if not future.done():
                continue
            del self._sources[identity]
            if epoch != self._epoch:
                continue
            try:
                self.host.snapshot(future.result())
            except (OSError, ValueError, KeyError, TypeError) as error:
                if not self._is_unregistered_source_refusal(identity, error):
                    self.snapshot_failure = SnapshotFailed(identity, error)
                    self.status = str(self.snapshot_failure)
                    if identity in self.host.sources:
                        self.host.sources[identity].reset_live()
                        self.host.generation += 1
            self._hydrated.add(identity)
        if not self._online:
            return
        needed = dict.fromkeys(mount.source_id for mount in self.host.layout.mounts)
        needed.update(dict.fromkeys(source for _, _, source, _ in self.host.pin_bindings()))
        needed.update(dict.fromkeys(self.host.companion_sources()))
        needed.update(dict.fromkeys(self.agent_ui.source_ids()))
        needed.update(dict.fromkeys(
            name for name, source in self.host.sources.items() if source.pack.manifest.id == "jobs"
        ))
        if self.program_status is not None and getattr(self.program_status, "status_enabled", True):
            needed.update(dict.fromkeys(
                name for name, source in self.host.sources.items() if source.pack.launch_receipts
            ))
            self.program_status.update(self.host.sources, self.approval_pending)
        if self._source_index is not None:
            needed = dict.fromkeys(identity for identity in needed if identity in self._source_index)
        self._hydrated.intersection_update(needed)
        for identity in needed:
            if len(self._sources) >= _SOURCE_REQUESTS_MAX:
                break
            if identity not in self._hydrated and identity not in self._sources:
                self._sources[identity] = (
                    self._epoch,
                    self._request("source.snapshot", source=identity),
                )

    def _accept_layout(
        self, future: Future, *, report: bool, focus_generation: int
    ) -> None:
        try:
            result = future.result()
            if "preview" in result:
                candidate = result["preview"]["layout"]
                panels = len(candidate["mounts"])
                self.status = f"Preview · {code_label(candidate['tiling'])} · {panels} panel{'' if panels == 1 else 's'}"
                return
            previous_pending = self.host.approval_pending
            self.host.set_layout(result)
            if focus_generation != self._focus_generation and previous_pending:
                self.host.approval_pending = True
            if report:
                self.status = f"Layout · {code_label(self.host.layout.tiling.value)}"
        except (OSError, ValueError, KeyError, TypeError) as error:
            if report:
                self.status = failed_line("Layout not changed", error)

    @property
    def side(self) -> bool:
        return self.agent_ui.wide or any(
            mount.slot
            in (Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM, Slot.REX_RIGHT, Slot.REX_BELOW)
            for mount in self.host.layout.mounts
        )

    def compose_frame(self, width, panes, view, *, legacy, protected, inspecting,
                      allow_agent, stop_pending, timeline, current_turn, live,
                      draft_active: bool = False):
        """Compose terminal mounts and return the exact approval identities shown."""
        from .terminal_layout import approval_rows

        content_width = panes.core_width
        mounted_side, mounted_inline = self.compose(width, panes, view, legacy=legacy,
                                                    protected=protected)
        agent_room = min(LIMITS.agent_rows_max, max(0, view - 4))
        agent_prompt = None
        agent_side = agent_inline = False
        if allow_agent and agent_room and not stop_pending:
            mounted_inline = list(mounted_inline)
            agent = self.agent_ui
            if (prompt := agent.confirmation(content_width)) is not None:
                mounted_inline = [("status", prompt)]
                agent_prompt = agent.revision
                agent_inline = True
            else:
                wide_agent = agent.wide and panes.side_start is not None and not legacy
                if wide_agent:
                    rows = agent.panels_rows(
                        self.host,
                        panes.side_width,
                        view - len(mounted_side),
                        panel_rows=self.glyph_preview.panel_rows,
                    )
                    agent_side = bool(rows)
                    mounted_side += rows
                rows = agent.inline(
                    self.host,
                    timeline,
                    content_width,
                    agent_room - len(mounted_inline),
                    compact=not wide_agent,
                    panel_rows=self.glyph_preview.panel_rows,
                )
                agent_inline = bool(rows)
                mounted_inline += rows
        if current_turn and allow_agent and agent_prompt is None:
            items = self.agent_ui.checklist(current_turn)
            if items is None:
                items = live.active[current_turn].get("checklist", ())
            glyphs = {"pending": "◇", "active": "◆", "done": "✓", "failed": "✗"}
            room = min(LIMITS.agent_rows_max, max(0, view - 5 - len(mounted_inline)))
            if items and room:
                agent_inline = True
                shown, hidden = fit_rows(items, room)
                mounted_inline = list(mounted_inline) + [("status", "Agent checklist")] + [
                    ("detail", f"{glyphs.get(item['state'], '·')} {item['text']}") for item in shown
                ] + ([("muted", more_marker(hidden))] if hidden else [])
        card = self.approvals.focused
        shown_card = None
        if card is not None and not inspecting:
            agent_inline = False
            mounted_inline = approval_rows(
                self.approvals, content_width, view, draft_active=draft_active,
            )
            shown_card = self.approvals.painted_binding([text for _, text in mounted_inline])
        ui_trace.emit("agent", "paint", protected=protected or self.approval_pending,
                      allow_agent=allow_agent, agent_rendered=agent_side or agent_inline)
        return mounted_side, mounted_inline, agent_prompt, shown_card

    def compose(
        self, width, panes, capacity, *, legacy: bool, protected: bool
    ) -> tuple[list, list]:
        regions = {}
        wide = width >= WIDE_COLUMNS and panes.side_start is not None and not legacy
        bottom_offset = 0
        if wide:
            has_top = any(
                mount.slot in {Slot.RIGHT_TOP, Slot.REX_RIGHT}
                for mount in self.host.layout.mounts
            )
            has_bottom = any(
                mount.slot in {Slot.RIGHT_BOTTOM, Slot.REX_BELOW}
                for mount in self.host.layout.mounts
            )
            if has_top and has_bottom:
                bottom_offset = (capacity + 1) // 2
                regions[Slot.RIGHT_TOP] = Extent(panes.side_width, bottom_offset)
                regions[Slot.RIGHT_BOTTOM] = Extent(
                    panes.side_width, capacity - bottom_offset
                )
            elif has_top:
                regions[Slot.RIGHT_TOP] = Extent(panes.side_width, capacity)
            elif has_bottom:
                regions[Slot.RIGHT_BOTTOM] = Extent(panes.side_width, capacity)
        compact_rows = compact_panel_rows(capacity)
        if compact_rows and not protected:
            regions[Slot.COMPOSER_TOP] = Extent(panes.core_width, compact_rows)
        self.hidden_badge = ""
        notices = [] if protected else [("muted", row) for row in plugin_host_notices(self.host)]
        if not self.host.layout.mounts:
            self.frame = None
            return [], notices
        loading_sources = set()
        if self._catching_up or self._online:
            loading_sources = {
                mount.source_id for mount in self.host.layout.mounts
                if self._source_index is None or mount.source_id in self._source_index
            } - self._hydrated
        self.frame = self.host.render(width, regions, loading_sources=loading_sources,
                                           paused_measurements=self.paused_measurements)
        side, compact = [], []
        settled = settled_owned_job_sources(self.host.sources)
        for slot in self.frame.slots:
            placement = slot.placement
            if placement.slot == Slot.COMPOSER_TOP:
                if slot.mount.source_id in settled:
                    # qib7: a finished job's one-line panel above the composer repeated its
                    # transcript row; the row and the footer chip say it, the panel stays mounted.
                    continue
                target, start = compact, placement.row
            elif placement.slot in {Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM}:
                target = side
                start = placement.row + (
                    bottom_offset if placement.slot == Slot.RIGHT_BOTTOM else 0
                )
            else:
                continue
            if len(target) < start + len(slot.lines):
                target.extend([("muted", "")] * (start + len(slot.lines) - len(target)))
            for index, line in enumerate(slot.lines, start):
                target[index] = (line.style.value, line.text)
        if side and len(side) < capacity and (summary := self.host.workspace_summary(self.frame)):
            side.append(("muted", fit_cells(summary, panes.side_width)))
        if self.frame.hidden:
            # Equal mounts can repeat under different ids, so match by object identity.
            unplaced = {id(mount) for mount in self.frame.hidden}
            hidden = [identity for identity, mount in self.host.mount_ids.items() if id(mount) in unplaced]
            if protected:
                # Protected UI owns the inline band; the header badge still says mounts are hidden.
                self.hidden_badge = hidden_mounts_badge(hidden)
            else:
                names = [
                    self.measurement_project(identity, mount.source_id, mount.view_id) or HIDDEN_PANEL_KIND
                    for identity, mount in self.host.mount_ids.items() if id(mount) in unplaced
                ]
                side_bound = not wide and any(
                    mount.slot in {Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM} for mount in self.frame.hidden
                )
                size_bound = compact_rows < LIMITS.compact_panel_rows_tall_max or side_bound
                compact.append(("muted", hidden_mounts_notice(names, size_bound=size_bound)))
        return side, compact + notices

    def navigate(self, key: int | str) -> bool:
        if self.frame is None or self.host.approval_pending:
            return False
        focused = self.host.focus
        visible = {id(slot.mount): slot for slot in self.frame.slots}
        selectable = [
            mount_id
            for mount_id, mount in self.host.mount_ids.items()
            if id(mount) in visible
            and visible[id(mount)].selectable_keys
            and mount.emits is not None
        ]
        if key == 9 and selectable:
            order = [None, *selectable]
            next_focus = (
                order[(order.index(focused) + 1) % len(order)]
                if focused in order
                else None
            )
            target = (
                {"kind": "mount", "mount": next_focus}
                if next_focus
                else {"kind": "composer"}
            )
            self.change("apply", changes=[{"change": "focus", "target": target}])
            return True
        if focused not in selectable or key not in (curses.KEY_UP, curses.KEY_DOWN):
            return False
        slot = visible[id(self.host.mount_ids[focused])]
        binding = slot.mount.emits
        assert binding is not None
        cursor = next(
            (
                cursor.key
                for cursor in self.host.layout.cursors
                if cursor.channel == binding.channel
            ),
            None,
        )
        keys = slot.selectable_keys
        step = 1 if key == curses.KEY_DOWN else -1
        index = (keys.index(cursor) + step) % len(keys) if cursor in keys else 0
        choice = slot.select(keys[index])
        assert choice is not None
        self.change(
            "apply",
            changes=[
                {
                    "change": "select_cursor",
                    "channel": choice.channel,
                    "key": choice.key,
                },
            ],
        )
        return True

    def close_tool(self) -> bool:
        return self.tool_follow.close()

    def _tool_sources(self, keys):
        for turn, tool, source, view in self.host.pin_bindings():
            if (turn, tool) in keys and (registered := self.host.sources.get(source)):
                yield source, view, registered

    def select_tool(self, key: int | str, visible: dict, *, journal=None) -> bool:
        if self.approval_pending:
            self.close_tool()
            return False
        if not self.tool_follow.select(key, visible):
            return False
        self.group_focus = None
        if self.tool_follow.action == ToolAction.FLOAT:
            self.tool_follow.action = None
            if self.program_status is None or not getattr(self.program_status, "status_enabled", True):
                self.status = "Float tool · Rex required"
            elif self._float_tool is None:
                self._float_selected_tool(journal)
        return True

    def _float_selected_tool(self, journal) -> None:
        selected = self.tool_follow.selected
        for _, _, source in self._tool_sources((selected,)):
            if source.pack.manifest.id == "jobs":
                row = JobRow.project(source.fact, source.live)
                if row.identity:
                    self._float_tool = wake_after(submit(self._float_owned_job, row), self.wake)
                    return
        if selected is not None and journal is not None and self.rex_tools is not None:
            records = ToolRecords(journal.timeline, (selected,))
            if sequence := records.records[selected].start_sequence:
                self._float_tool = wake_after(
                    submit(float_tool, self.client, sequence, self.rex_tools.block), self.wake,
                )
                return
        self.status = "Float tool · No retained tool start"

    def _float_owned_job(self, row: JobRow):
        workspace = Path(self.client.send("describe")["target"])
        # job_action also checks the retained block and its session ownership.
        return job_action(self.client, workspace, action="float", operation=row.operation)

    def tool_detail(self, journal, viewport, width: int) -> tuple[str, str] | None:
        if self.approval_pending:
            self.close_tool()
            return None
        action = self.tool_follow.action
        key = self.tool_follow.selected
        if action is None or key is None:
            return None
        follows = action == ToolAction.FOLLOW
        keys = viewport.follow_group(key) if follows else (key,)
        records_key = (keys, journal.cursor, journal.history_before)
        if records_key != self._tool_records_key or self._tool_records is None:
            self._tool_records = ToolRecords(journal.timeline, keys)
            self._tool_records_key = records_key
        output = self._tool_records.text(journal.live.transcript.tools, details=not follows)
        if follows:
            views = []
            for source, _, registered in self._tool_sources(keys):
                plugin = registered.pack.manifest.id
                if plugin not in JOB_PACKS:
                    continue
                row = project_job(plugin, registered.fact, registered.live)
                views.append(f"{row.pill}\n{row.tail}")
                native_views = {
                    "glyph": "glyph-status",
                    "hillclimb": "hillclimb-glyph-canvas"
                    if registered.schema == "hillclimb-glyph-state" else "hillclimb-canvas",
                    "harbor": "harbor-progress",
                }
                if plugin in native_views:
                    lines = self.host.single(native_views[plugin], source, width, 16)
                    views.append("\n".join(line.text for line in lines))
            output = "\n\n".join((*views, output))
        return output, action.value

    @property
    def activity_groups(self):
        owners = self.host.activity_groups
        occupied = {(group["turn"], tool) for group in owners
                    for tool in group.get("tool_ids", (group.get("tool_id"),))}
        owner_ids = {group["group_id"] for group in owners}
        agent = tuple(group for group in self.agent_ui.presentation.get("groups", ())
                      if group["group_id"] not in owner_ids and
                      not any((group["turn"], tool) in occupied for tool in group["tool_ids"]))
        return owners + agent

    def select_group(self, key: int | str, visible: dict[str, int]) -> bool:
        if self.approval_pending or not visible:
            self.group_focus = None
            return False
        ordered = sorted(visible, key=visible.__getitem__)
        selected = self.group_focus in visible
        if key == 7:
            self.group_focus = None if selected else ordered[0]
            return True
        if key == 20 and not selected:  # Ctrl+T targets the latest visible group.
            self.group_focus = ordered[-1]
            selected = True
        if not selected:
            return False
        if key in (curses.KEY_DOWN, curses.KEY_UP):
            step = 1 if key == curses.KEY_DOWN else -1
            self.group_focus = ordered[
                (ordered.index(self.group_focus) + step) % len(ordered)
            ]
            return True
        if key in (10, 13, 20, " "):
            if self.group_focus.startswith(AUTO_GROUP_PREFIX):
                if self.group_focus in self.auto_group_expanded:
                    self.auto_group_expanded.remove(self.group_focus)
                else:
                    self.auto_group_expanded.add(self.group_focus)
                return True
            group = next(
                (
                    group
                    for group in self.activity_groups
                    if group["group_id"] == self.group_focus
                ),
                None,
            )
            if group is not None and group not in self.host.activity_groups:
                self.agent_command("expand_group", id=self.group_focus, expanded=not group["expanded"])
            elif group is not None:
                self.change(
                    "apply",
                    changes=[
                        {
                            "change": "set_activity_expanded",
                            "group_id": self.group_focus,
                            "expanded": not group["expanded"],
                        }
                    ],
                )
            return True
        if isinstance(key, str):
            self.group_focus = None
        return False

    def change(self, action: str, **args) -> None:
        if self._write is not None:
            return
        if action != "observe":
            args["expected_revision"] = self.host.layout.revision
        self._write_focus_generation = self._focus_generation
        self._write = self._request("ui_manage", action=action, args=args)

    def agent_command(self, action: str, **fields) -> None:
        if self._agent_write is None:
            self._agent_write = self._request(
                "agent_ui_owner", action=action,
                expected_revision=self.agent_ui.revision, **fields,
            )

    def command(self, text: str) -> None:
        words = text.split()
        if not words or words == ["observe"]:
            self.change("observe")
        elif words == ["undo"]:
            if self.agent_ui.can_undo:
                self.agent_command("undo")
            else:
                self.change("undo")
        elif (len(words) == 2 and words[0] == "unmount"
              and words[1] in self.agent_ui.panels and words[1] not in self.host.mount_ids):
            self.agent_command("close", id=words[1])
        elif len(words) == 2 and words[0] in {"tiling", "preview"}:
            self.change(
                "apply" if words[0] == "tiling" else "preview",
                changes=[
                    {"change": "set_tiling", "tiling": words[1]},
                ],
            )
        elif words[0] == "group":
            tool_ids = words[3:]
            cap = LIMITS.activity_group_tools_max
            if not 2 <= len(tool_ids) <= cap or len(tool_ids) != len(set(tool_ids)):
                raise ValueError(f"An activity group requires 2–{cap} distinct tool IDs")
            self.change(
                "apply",
                changes=[
                    {
                        "change": "group_tools",
                        "group_id": words[1],
                        "turn": words[2],
                        "tool_ids": tool_ids,
                    }
                ],
            )
        elif len(words) == 2 and words[0] == "ungroup":
            self.change(
                "apply", changes=[{"change": "ungroup_activity", "group_id": words[1]}]
            )
        elif len(words) == 2 and words[0] in {"expand", "collapse"}:
            self.change(
                "apply",
                changes=[
                    {
                        "change": "set_activity_expanded",
                        "group_id": words[1],
                        "expanded": words[0] == "expand",
                    }
                ],
            )
        elif len(words) == 2 and words[0] == "unmount":
            self.change("apply", changes=[{"change": "unmount", "id": words[1]}])
        elif len(words) == 5 and words[0] == "mount":
            _, identity, source, view, slot = words
            self._mount(identity, source, view, slot)
        else:
            raise ValueError("Unknown layout action")

    def _mount(self, identity: str, source: str, view: str, slot: str) -> None:
        actual = self.host.sources.get(source)
        if actual is None:
            # Registered (rex) sources no pack renders: the same sources unmount and undo restore.
            declared = self.host.declared.get(source)
            if declared is None:
                raise ValueError(f"Unknown source {source}")
            if view not in declared.views:
                raise ValueError(f"Unknown view {view} for source {source}")
            mount = {"id": identity, "source_id": source, "view_id": view, "slot": slot,
                     "density": "compact", "emits": None, "consumes": None}
            self.change("apply", changes=[{"change": "mount", "mount": mount}])
            return
        declaration = next(
            (item for item in actual.pack.manifest.views if item.id == view), None
        )
        if declaration is None:
            raise ValueError(f"Unknown view {view} for source {source}")
        self.change(
            "apply",
            changes=[
                {
                    "change": "mount",
                    "mount": {
                        "id": identity,
                        "source_id": source,
                        "view_id": view,
                        "slot": slot,
                        "density": declaration.density.value,
                        "emits": {"channel": declaration.emits[0]}
                        if declaration.emits
                        else None,
                        "consumes": {"channel": declaration.consumes[0]}
                        if declaration.consumes
                        else None,
                    },
                }
            ],
        )

    def live_panel_surfaces(self, *, store_path: Path | str | None = None) -> tuple[SurfaceRecord, ...]:
        """Return live dynamic panel records for footer tray rendering, or ``()`` if absent."""
        rows = read_live_panel_surfaces(client=self.client, store_path=store_path)
        if rows and store_path is None and os.environ.get("REX_BLOCK"):
            from .session_panels import session_active

            active = session_active()
            if active is not None:
                path = resolve_panels_store_path(self.client)
                store = SurfaceGraphStore(path)
                ids = [r.surface_id for r in rows if r.kind.value in ("glyph", "local_app", "rune_app")]
                if ids and store.follow_session(ids, active=active):
                    return tuple(store.list_surfaces(include_retired=False))
        return rows

    def measurement_panel_labels(self, panels: tuple[SurfaceRecord, ...]) -> dict[str, str]:
        labels = {}
        for panel in panels:
            # Owner measurement mounts are registered as "Measurements" for every source; the
            # footer names them by project, else by view ("Queue"), never by that shared title.
            owned = panel.payload.get("managed_by") == "owner_measurement"
            if not (owned or panel.title.startswith("queue-")):
                continue
            source, view = panel.payload.get("source"), panel.payload.get("view")
            if not isinstance(source, str) or not isinstance(view, str):
                continue
            project = self.measurement_project(panel.surface_id, source, view)
            if project is not None:
                labels[panel.surface_id] = project
            elif owned:
                labels[panel.surface_id] = code_label(view)
        return labels

    def measurement_project(self, panel: str, source: str, view: str) -> str | None:
        """The project a measurement panel reports, from its paused or live fact."""
        declared = self.host.declared.get(source)
        if declared is None or view not in declared.views:
            return None
        paused = self.paused_measurements.get(panel, source, view)
        if paused is not None:
            measurement = paused.measurement
        else:
            try:
                measurement = SourceMeasurement.from_fact(declared.facts.get("state", {}).get("measurement"))
            except ValueError:
                return None
        return measurement.project if measurement is not None else None

    def panel_tray(self, submit, now: float) -> tuple[SurfaceRecord, ...]:
        """Keep SQLite and app IPC off the frame loop, with at most one read in flight."""
        if getattr(self.client, "viewer", None) is not None:
            return ()
        if self._tray_request is not None and self._tray_request.done():
            try:
                self._tray_items = self._tray_request.result()
            except (OSError, ValueError, RuntimeError, EOFError):
                self._tray_items = ()
            self._tray_request = None
            self._tray_refresh = now + LIMITS.rex_panel_count_refresh_seconds
        if self._tray_request is None and now >= self._tray_refresh:
            self._tray_request = submit(self.live_panel_surfaces)
        return self._tray_items


# ---------------------------------------------------------------------------
# Interactive TUI `/panels` slash command handler (SUB-489, SUB-494)
# ---------------------------------------------------------------------------

PANELS_USAGE = (
    "Usage: /panels [list [--all|--json] | show ID [--placement PLACEMENT] [--typing] | hide ID | "
    "hide-all [--keep-pinned] | scene NAME [--lua PATH] [--rollback] [--typing] | "
    "screenshot [ID|--overview] [--json] | lua-check PATH [--event EVENT] [--payload JSON] [--json]]"
)
_MAX_LUA_SCRIPT_BYTES = LIMITS.surface_lua_script_bytes  # 256 KiB cap for `/panels lua-check`


def resolve_panels_store_path(
    client: Any = None,
    *,
    store_path: Path | str | None = None,
) -> Path:
    """Resolve the canonical dynamic panel ``SurfaceGraphStore`` JSON path."""
    if getattr(client, "viewer", None) is not None:
        raise ValueError("Panel controls require the session owner.")
    if store_path is not None:
        return Path(store_path)
    if client is not None:
        explicit = getattr(client, "surfaces_store", None)
        if explicit is not None:
            return Path(explicit)
        client_state = getattr(client, "state", None)
        if client_state is not None:
            if callable(getattr(client, "companion", None)):
                directory = refresh_session_panels(client)
                if directory is not None:
                    return directory / "graph.json"
            return Path(client_state) / "surfaces" / "graph.json"
    env_home = os.environ.get("SYNTH_CODE_HOME")
    base = Path(env_home).expanduser() if env_home else (Path.home() / ".synth-code")
    return base / "surfaces" / "graph.json"


def _stat_store_nofollow(store_path: Path) -> os.stat_result | None:
    try:
        info = os.lstat(store_path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("Surface store path must not be a symlink.")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Surface store path must be a regular file.")
    return info


def read_live_panel_surfaces(
    *,
    client: Any = None,
    store_path: Path | str | None = None,
) -> tuple[SurfaceRecord, ...]:
    """An empty or disconnected owner session has no tray."""
    try:
        resolved = resolve_panels_store_path(client, store_path=store_path)
        if _stat_store_nofollow(resolved) is None:
            return ()
        store = SurfaceGraphStore(resolved)
        return tuple(store.list_surfaces(include_retired=False))
    except (OSError, ValueError, RuntimeError, EOFError):
        return ()


def _read_regular_utf8_nofollow(path: Path, *, max_bytes: int, label: str) -> str:
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise ValueError(f"{label} does not exist: {path.name}") from exc
    except OSError as exc:
        raise ValueError(f"Unable to access {label}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file (symlinks refused): {path.name}")
    if info.st_size > max_bytes:
        raise ValueError(f"{label} exceeds maximum size of {max_bytes} bytes: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise ValueError(f"Unable to open {label}: {exc}") from exc
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISREG(finfo.st_mode) or finfo.st_size > max_bytes:
            raise ValueError(f"{label} must be a regular file within {max_bytes} bytes.")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            part = os.read(fd, min(LIMITS.surface_read_chunk_bytes, remaining))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds maximum size of {max_bytes} bytes: {path.name}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} must be valid UTF-8: {exc}") from exc


def _extract_global_store_flag(tokens: list[str]) -> tuple[list[str], Path | None]:
    remaining: list[str] = []
    override: Path | None = None
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--store":
            if idx + 1 >= len(tokens):
                raise ValueError("Missing path after --store")
            override = Path(tokens[idx + 1])
            idx += 2
            continue
        if tok.startswith("--store="):
            value = tok.removeprefix("--store=")
            if not value:
                raise ValueError("Missing path after --store=")
            override = Path(value)
            idx += 1
            continue
        remaining.append(tok)
        idx += 1
    return remaining, override


def _redact_text(text: str) -> str:
    cleaned, _ = redact_surface_text(text)
    return cleaned


# The Mac app has the same words (`VisualPanelTrust.label` in macos/SideAngel/PanelHeader.swift).
_TRUST_WORDS = {
    TrustState.COMPILED_ONLY: "Compiled only",
    TrustState.SEMANTICALLY_VERIFIED: "Verified",
    TrustState.PROVISIONAL_UNDERSTANDING: "Provisional",
    TrustState.TIMED_CREDIT: "Timed credit",
    TrustState.HUMAN_APPROVED: "Approved",
}


def _panel_state(item: Mapping[str, Any], *, block: bool) -> str:
    """What a person has to know about a panel before trusting it. A block shows data, so it needs no review."""
    intent = item.get("intent") if isinstance(item.get("intent"), Mapping) else {}
    if intent.get("visibility") == SurfaceVisibility.RETIRED.value:
        return "Closed"
    if item.get("stale"):
        return "Stale"
    return "" if block else _TRUST_WORDS[TrustState(item.get("trust_state") or TrustState.COMPILED_ONLY)]


def _format_panels_list(snapshot: Mapping[str, Any]) -> str:
    """Each panel by its title, its state in words, and the command that opens it."""
    rows: list[tuple[str, str, str]] = []
    for item in snapshot.get("surfaces") or ():
        if not isinstance(item, Mapping):
            continue
        sid = str(item.get("surface_id") or "")
        block = sid.startswith(BLOCK_SURFACE_PREFIX)
        opens = f"/blocks {sid.removeprefix(BLOCK_SURFACE_PREFIX)}" if block else f"/panels show {sid}"
        rows.append((str(item.get("title") or sid), _panel_state(item, block=block), opens))
    if not rows:
        return "No panels"
    names, states = (max(cell_width(row[column]) for row in rows) for column in (0, 1))
    lines = ["1 panel" if len(rows) == 1 else f"{len(rows)} panels", ""]
    for title, state, opens in rows:
        cells = [(title, names), *([(state, states)] if states else [])]
        lines.append("  ".join([*(text + " " * (width - cell_width(text)) for text, width in cells), opens]))
    return _redact_text("\n".join(lines))


def run_panels_command(
    rest: str,
    *,
    client: Any = None,
    store_path: Path | str | None = None,
    screenshot_dir: Path | str | None = None,
) -> tuple[bool, str]:
    """Dispatch `/panels ...` and return ``(is_overlay, redacted_text)``."""
    try:
        raw_tokens = shlex.split(rest.strip()) if rest.strip() else []
    except ValueError as exc:
        raise ValueError(f"Invalid /panels arguments: {exc}\n{PANELS_USAGE}") from exc

    tokens, store_override = _extract_global_store_flag(raw_tokens)
    resolved_store = resolve_panels_store_path(
        client,
        store_path=store_override if store_override is not None else store_path,
    )
    verb = tokens[0].lower() if tokens else "list"
    args = tokens[1:] if tokens else []

    try:
        if verb == "list":
            include_retired = False
            as_json = False
            for tok in args:
                if tok in {"--all", "--include-retired"}:
                    include_retired = True
                elif tok == "--json":
                    as_json = True
                else:
                    raise ValueError(f"Unknown /panels list option: {tok}\n{PANELS_USAGE}")
            if _stat_store_nofollow(resolved_store) is None:
                empty_snapshot = {"revision": 0, "surfaces": [], "active_scenes": [], "footer_tray": ""}
                if as_json:
                    return True, json.dumps(empty_snapshot, indent=2, sort_keys=True)
                return True, "No panels"
            store = SurfaceGraphStore(resolved_store)
            snapshot = store.redacted_snapshot(include_retired=include_retired)
            tui = TuiHostAdapter(ansi=False)
            tui.sync(snapshot)
            if as_json:
                payload = {**snapshot, "footer_tray": tui.footer_tray}
                return True, _redact_text(json.dumps(payload, indent=2, sort_keys=True))
            return True, _format_panels_list(snapshot)

        if verb == "show":
            surface_id: str | None = None
            user_typing = False
            placement: str | None = None
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok == "--typing":
                    user_typing = True
                    idx += 1
                elif tok == "--placement":
                    if idx + 1 >= len(args):
                        raise ValueError("Missing value after --placement")
                    placement = args[idx + 1]
                    idx += 2
                elif tok.startswith("-"):
                    raise ValueError(f"Unknown /panels show option: {tok}\n{PANELS_USAGE}")
                elif surface_id is None:
                    surface_id = tok
                    idx += 1
                else:
                    raise ValueError("Usage: /panels show ID [--typing] [--placement PLACEMENT]")
            if not surface_id:
                raise ValueError("Usage: /panels show ID [--typing] [--placement PLACEMENT]")
            if _stat_store_nofollow(resolved_store) is None:
                raise ValueError(f"Panel '{surface_id}' not found (no panels registered).")
            store = SurfaceGraphStore(resolved_store)
            anchor, role = _map_placement(placement)
            now = store.get_surface(surface_id)
            # A panel that is on every screen stays there when a person reads it here.
            everywhere = placement is None and now.active_host is None and now.intent.visibility is SurfaceVisibility.VISIBLE
            record = store.show_surface(
                surface_id,
                anchor=anchor,
                role=role,
                host_id="mac_pill" if placement == "beside_pill" else None if everywhere else "tui",
                user_typing=user_typing,
            )
            tui = TuiHostAdapter(ansi=False)
            tui.sync(store.redacted_snapshot())
            status_word = "Badged" if record.badged else "Shown"
            header = (
                f"{status_word} panel '{record.surface_id}' ({record.title}) · "
                f"{code_label(record.intent.visibility.value)}"
            )
            card = tui.overlay_cards.get(record.surface_id)
            if card:
                return True, _redact_text(f"{header}\n\n{card}")
            return False, _redact_text(header)

        if verb == "hide":
            surface_id = None
            minimized = False
            for tok in args:
                if tok == "--minimized":
                    minimized = True
                elif tok.startswith("-"):
                    raise ValueError(f"Unknown /panels hide option: {tok}\n{PANELS_USAGE}")
                elif surface_id is None:
                    surface_id = tok
                else:
                    raise ValueError("Usage: /panels hide ID [--minimized]")
            if not surface_id:
                raise ValueError("Usage: /panels hide ID [--minimized]")
            if _stat_store_nofollow(resolved_store) is None:
                raise ValueError(f"Panel '{surface_id}' not found (no panels registered).")
            store = SurfaceGraphStore(resolved_store)
            record = store.hide_surface(surface_id, minimized=minimized)
            return False, _redact_text(
                f"Hidden panel '{record.surface_id}' ({record.title}) · {code_label(record.intent.visibility.value)}"
            )

        if verb == "hide-all":
            keep_pinned = False
            for tok in args:
                if tok == "--keep-pinned":
                    keep_pinned = True
                else:
                    raise ValueError("Usage: /panels hide-all [--keep-pinned]")
            if _stat_store_nofollow(resolved_store) is None:
                return False, "Hidden 0 visible panel(s)."
            store = SurfaceGraphStore(resolved_store)
            hidden_ids: list[str] = []
            for rec in store.list_surfaces():
                if rec.intent.visibility is SurfaceVisibility.VISIBLE and not (
                    keep_pinned and rec.intent.pinned
                ):
                    store.hide_surface(rec.surface_id)
                    hidden_ids.append(rec.surface_id)
            return False, _redact_text(f"Hidden {len(hidden_ids)} visible panel(s).")

        if verb == "scene":
            scene_name: str | None = None
            lua_path: Path | None = None
            rollback = False
            user_typing = False
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok == "--lua":
                    if idx + 1 >= len(args):
                        raise ValueError("Missing path after --lua")
                    lua_path = Path(args[idx + 1])
                    idx += 2
                elif tok == "--rollback":
                    rollback = True
                    idx += 1
                elif tok == "--typing":
                    user_typing = True
                    idx += 1
                elif tok.startswith("-"):
                    raise ValueError(f"Unknown /panels scene option: {tok}\n{PANELS_USAGE}")
                elif scene_name is None:
                    scene_name = tok
                    idx += 1
                else:
                    raise ValueError("Usage: /panels scene NAME [--lua PATH] [--rollback] [--typing]")
            if not scene_name:
                raise ValueError("Usage: /panels scene NAME [--lua PATH] [--rollback] [--typing]")
            store_exists = _stat_store_nofollow(resolved_store) is not None
            if not store_exists:
                if rollback:
                    raise ValueError(f"Scene '{scene_name}' not found (no panels registered).")
                if scene_name == "quiet" and lua_path is None:
                    return False, "Applied scene 'quiet' (shown=0, badged=0, hidden_warm=0)."
                raise ValueError(f"Scene '{scene_name}' not found (no panels registered).")
            store = SurfaceGraphStore(resolved_store)
            runtime = SurfaceRuntime(store, auto_sync=False)
            if rollback:
                rolled = runtime.restore_scene(scene_name, owned_only=True)
                return False, _redact_text(
                    f"Rolled back scene '{rolled.scene_name}' "
                    f"(restored {len(rolled.restored)} panel(s))."
                )
            if lua_path is not None:
                _ = _read_regular_utf8_nofollow(
                    lua_path, max_bytes=_MAX_LUA_SCRIPT_BYTES, label="Lua script"
                )
                runtime.load_lua_script(lua_path, apply_registration_ops=False)
            if scene_name not in runtime.scenes and scene_name == "quiet":
                live_ids = tuple(rec.surface_id for rec in store.list_surfaces())
                spec = SceneSpec(name="quiet", show=(), warm_hidden=live_ids, owned_only=True)
                runtime.register_scene(spec, persist=False)
            elif scene_name in runtime.scenes:
                spec = runtime.scenes[scene_name]
            else:
                raise ValueError(f"Scene not found: {scene_name}")
            applied = runtime.apply_scene(spec, user_typing=user_typing)
            return False, _redact_text(
                f"Applied scene '{applied.scene_name}' "
                f"(shown={len(applied.shown)}, badged={len(applied.badged)}, "
                f"hidden_warm={len(applied.hidden_warm)})."
            )

        if verb == "screenshot":
            surface_id = None
            overview = False
            include_retired = False
            as_json = False
            shot_dir_override: Path | None = None
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok == "--overview":
                    overview = True
                    idx += 1
                elif tok in {"--all", "--include-retired"}:
                    include_retired = True
                    idx += 1
                elif tok == "--json":
                    as_json = True
                    idx += 1
                elif tok == "--screenshot-dir":
                    if idx + 1 >= len(args):
                        raise ValueError("Missing path after --screenshot-dir")
                    shot_dir_override = Path(args[idx + 1])
                    idx += 2
                elif tok.startswith("-"):
                    raise ValueError(f"Unknown /panels screenshot option: {tok}\n{PANELS_USAGE}")
                elif surface_id is None:
                    surface_id = tok
                    idx += 1
                else:
                    raise ValueError("Usage: /panels screenshot [ID|--overview] [--json]")

            use_overview = overview or surface_id is None
            store_exists = _stat_store_nofollow(resolved_store) is not None
            state_dir = resolved_store.parent
            if shot_dir_override is not None:
                eff_screenshot_dir = shot_dir_override
            elif screenshot_dir is not None:
                eff_screenshot_dir = Path(screenshot_dir)
            elif (
                not (state_dir / "panel_screenshots" / "index.json").is_file()
                and state_dir.name == "surfaces"
                and (state_dir.parent / "panel_screenshots" / "index.json").is_file()
            ):
                eff_screenshot_dir = state_dir.parent / "panel_screenshots"
            else:
                eff_screenshot_dir = None

            if use_overview:
                panel_dicts: list[dict[str, Any]] = []
                if store_exists:
                    store = SurfaceGraphStore(resolved_store)
                    for rec in store.list_surfaces(include_retired=include_retired):
                        panel_dicts.append(_surface_record_to_panel_dict(rec))
                shot = capture_multiplexer_overview_screenshot(state_dir, panel_dicts)
                receipt = shot.to_dict(include_base64=False)
                receipt["overview"] = True
                receipt["panel_count"] = len(panel_dicts)
                if as_json:
                    return True, _redact_text(json.dumps(receipt, indent=2, sort_keys=True))
                lines = [
                    (
                        f"Captured overview screenshot ({len(panel_dicts)} panel(s), "
                        f"source={shot.source_mode}, stale={bool(shot.status_summary.get('stale'))})"
                    ),
                    f"Path: {shot.path}",
                    f"SHA-256: {shot.sha256}",
                    f"Size: {shot.width}x{shot.height} ({shot.byte_size} bytes)",
                ]
                return True, _redact_text("\n".join(lines))

            if not store_exists:
                raise ValueError(f"Panel '{surface_id}' not found (no panels registered).")
            store = SurfaceGraphStore(resolved_store)
            record = store.get_surface(surface_id)
            panel_dict = _surface_record_to_panel_dict(record)
            shot = capture_panel_screenshot(
                state_dir,
                panel_dict,
                screenshot_dir=eff_screenshot_dir,
            )
            receipt = shot.to_dict(include_base64=False)
            receipt["overview"] = False
            receipt["surface_id"] = record.surface_id
            if as_json:
                return True, _redact_text(json.dumps(receipt, indent=2, sort_keys=True))
            lines = [
                f"Captured panel screenshot '{record.surface_id}' ({record.title})",
                f"Source · {code_label(str(shot.source_mode))} · {code_label(record.trust_state.value)}" + (" · Out of date" if record.stale else ""),
                f"Path: {shot.path}",
                f"SHA-256: {shot.sha256}",
                f"Size: {shot.width}x{shot.height} ({shot.byte_size} bytes)",
            ]
            return True, _redact_text("\n".join(lines))

        if verb == "lua-check":
            script_arg: str | None = None
            event_type: str | None = None
            payload_raw: str | None = None
            as_json = False
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok == "--event":
                    if idx + 1 >= len(args):
                        raise ValueError("Missing value after --event")
                    event_type = args[idx + 1]
                    idx += 2
                elif tok == "--payload":
                    if idx + 1 >= len(args):
                        raise ValueError("Missing JSON object after --payload")
                    payload_raw = args[idx + 1]
                    idx += 2
                elif tok == "--json":
                    as_json = True
                    idx += 1
                elif tok.startswith("-"):
                    raise ValueError(f"Unknown /panels lua-check option: {tok}\n{PANELS_USAGE}")
                elif script_arg is None:
                    script_arg = tok
                    idx += 1
                else:
                    raise ValueError(
                        "Usage: /panels lua-check PATH [--event EVENT] [--payload JSON] [--json]"
                    )
            if not script_arg:
                raise ValueError(
                    "Usage: /panels lua-check PATH [--event EVENT] [--payload JSON] [--json]"
                )
            script_path = Path(script_arg)
            script_text = _read_regular_utf8_nofollow(
                script_path, max_bytes=_MAX_LUA_SCRIPT_BYTES, label="Lua script"
            )
            script_src = LuaScriptSource(
                name=script_path.name,
                source=script_text,
                origin="pack",
                path=str(script_path),
            )
            syntax_res = verify_lua_syntax(script_src.source, source_name=script_src.name)
            orch = LuaSurfaceOrchestrator()
            reg_plan = orch.load_script(script_src)

            event_payload: dict[str, Any] = {}
            if payload_raw is not None:
                try:
                    parsed = json.loads(payload_raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"--payload must be a valid JSON object: {exc}") from exc
                if not isinstance(parsed, Mapping):
                    raise ValueError("--payload must decode to a JSON object.")
                event_payload = dict(parsed)

            preview_dict: dict[str, Any] | None = None
            if event_type:
                state_ctx: dict[str, Any] = {}
                if _stat_store_nofollow(resolved_store) is not None:
                    snap = SurfaceGraphStore(resolved_store).redacted_snapshot()
                    state_ctx = {
                        "surfaces": {
                            s["surface_id"]: s
                            for s in snap.get("surfaces", ())
                            if isinstance(s, Mapping) and "surface_id" in s
                        },
                        "active_scenes": list(snap.get("active_scenes", ())),
                    }
                ev_str = event_type.strip()
                if ev_str.startswith("mcp:") and "/" in ev_str.removeprefix("mcp:"):
                    server, ev_name = ev_str.removeprefix("mcp:").split("/", 1)
                    preview_plan = orch.route_mcp_event(
                        server,
                        ev_name,
                        event_payload,
                        dry_run=True,
                        state=state_ctx,
                    )
                else:
                    preview_plan = orch.dispatch_event(
                        ev_str,
                        event_payload,
                        dry_run=True,
                        state=state_ctx,
                    )
                preview_dict = preview_plan.to_redacted_dict()

            result_payload: dict[str, Any] = {
                "ok": True,
                "dry_run": True,
                "script": script_src.to_dict(),
                "syntax": syntax_res.to_dict(),
                "declarations": {
                    "scenes": [s.to_dict() for s in reg_plan.scenes],
                    "hooks": [h.to_dict() for h in reg_plan.hooks],
                    "keybinds": [k.to_dict() for k in reg_plan.keybinds],
                    "matches": [m.to_dict() for m in reg_plan.matches],
                    "registration_ops": [op.to_redacted_dict() for op in reg_plan.ops],
                },
                "preview": preview_dict,
            }
            if as_json:
                return True, _redact_text(json.dumps(result_payload, indent=2, sort_keys=True))
            lines = [
                f"Lua check OK: {script_src.name}",
                f"Scenes ({len(reg_plan.scenes)}): "
                + (", ".join(s.name for s in reg_plan.scenes) or "none"),
                (
                    f"Hooks ({len(reg_plan.hooks)}) · Keybinds ({len(reg_plan.keybinds)}) · "
                    f"Registration ops ({len(reg_plan.ops)})"
                ),
            ]
            if preview_dict is not None:
                lines.append(
                    f"Dry-run event '{event_type}': {len(preview_dict['ops'])} op(s) emitted"
                )
            return True, _redact_text("\n".join(lines))

        raise ValueError(f"Unknown /panels subcommand '{verb}'.\n{PANELS_USAGE}")
    except (SurfaceGraphError, SurfaceLuaError, PanelMuxError) as exc:
        raise ValueError(_redact_text(str(exc))) from exc


def settled_owned_job_sources(sources) -> frozenset[str]:
    """Sources of owned jobs (`jobs` plugin) that have settled: their transcript row is their record."""
    from .job_surface import project_job
    from .job_tray import TERMINAL

    settled = set()
    for source_id, source in sources.items():
        if source.pack.manifest.id != "jobs":
            continue
        row = project_job("jobs", source.fact, source.live)
        if row.identity and row.state in TERMINAL:
            settled.add(source_id)
    return frozenset(settled)
