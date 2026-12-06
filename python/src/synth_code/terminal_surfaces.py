"""Bounded push-to-curses coordination for mounted and inline plugin views."""

from __future__ import annotations

import curses
import sys
import time
from collections.abc import Callable
from concurrent.futures import Future
from enum import Enum
from pathlib import Path

from . import ui_trace
from .approvals import ApprovalQueue, ApprovalsUnavailable
from .edition import Edition, side_agents_available
from .file_edit_facts import is_file_edit
from .job_surface import JOB_PACKS, project_job
from .job_tray import JobRow
from .live_job_updates import LiveJobUpdates
from .live_turns import submit, wake_after
from .plugin_host import SurfaceHost
from .rex_protocol import ProgramStatus
from .rex_tool_selection import RexToolSelection
from .rex_view import float_tool, job_action
from .terminal_agent_ui import AgentUi
from .terminal_notices import DesktopNotices
from .tool_follow import ToolAction, ToolFollow, ToolRecords
from .views import Extent, Slot, ViewFrame
from .views.tiling import WIDE_COLUMNS

_LAYOUT_EVENTS = {
    "approval.requested",
    "approval.resolved",
    "approval.closed",
    "effect.proposed",
    "effect.approved",
    "effect.denied",
    "effect.refused",
    "effect.settled",
    "turn.finished",
}
_SOURCE_REQUESTS_MAX = 4


def _approval_event(kind: str) -> bool:
    """Every effect lifecycle step re-syncs the card queue, not just proposals and decisions.

    A sync that lands between `approve` and `execute` still sees the effect pending (phase
    `approved`); only a later lifecycle event (dispatching/succeeded/settled/...) or the turn's
    end can retract that card, so those must re-sync too.
    """
    return kind.startswith(("effect.", "approval.")) or kind == "turn.finished"


def _fetch_approvals(client) -> ApprovalQueue:
    queue = ApprovalQueue()
    queue.sync(client)
    return queue


class TerminalExit(Enum):
    RELOAD = "reload"


class TerminalSurfaces:
    def __init__(
        self, client, wake: Callable[[], None], host: SurfaceHost | None = None
    ):
        self.client = client
        self.agent_ui = AgentUi()
        self._agent_write: Future | None = None
        self.host = (
            SurfaceHost(run=getattr(client, "run", None)) if host is None else host
        )
        self.program_status = ProgramStatus.connect(client)
        self.rex_tools = (
            RexToolSelection.connect(sys.stdout) if self.program_status is not None else None
        )
        self.wake = wake
        self._observe: Future | None = None
        self._write: Future | None = None
        self._sources: dict[str, tuple[int, Future]] = {}
        self._hydrated: set[str] = set()
        self._dirty = False
        self._online = False
        self._epoch = 0
        self._focus_generation = 0
        self._observe_focus_generation = 0
        self._write_focus_generation = 0
        self.frame: ViewFrame | None = None
        self.status = ""
        self.side_panel_requested = False
        self.group_focus: str | None = None
        self.tool_follow = ToolFollow()
        self._tool_records: ToolRecords | None = None
        self._tool_records_key = None
        self._float_tool: Future | None = None
        self._job_updates = LiveJobUpdates()
        self._desktop_notices = DesktopNotices(sys.stdout)
        self.approvals = ApprovalQueue()
        self._approvals_dirty = False
        self._approvals_sync: Future | None = None
        # Local decisions made; a sync launched before the latest one may predate it.
        self._approvals_decided = 0
        self._approvals_sync_decided = 0
        self.approvals_unavailable: ApprovalsUnavailable | None = None

    @property
    def edition(self) -> Edition:
        # Scripted test clients predate the edition capability and are full beta clients.
        return getattr(self.client, "edition", Edition.BETA)

    def _request(self, op: str, **fields) -> Future:
        return wake_after(submit(self.client.send, op, **fields), self.wake)

    def observe(self, frame) -> None:
        self.agent_ui.observe(frame)
        kind = frame["type"]
        if kind in {"resyncing", "refused", "disconnected"}:
            self.host.disconnected()
            self._job_updates.pending.clear()
            self._hydrated.clear()
            self._online = False
            self._epoch += 1
        elif kind == "history":
            metadata = frame.get("state") or frame["history"]
            if (view_state := metadata.get("view_state")) is not None:
                self.host.set_layout(view_state)
            self._approvals_dirty = True
            if frame["history"].get("approvals"):
                self.host.approval_pending = True
                self._focus_generation += 1
            self.host.seed_receipt_pins(metadata.get("tool_pins", ()))
            for source in metadata.get("sources", ()):
                self.host.registration(source)
        elif kind == "caught_up":
            self._dirty = self._online = True
        elif kind == "event":
            event = frame["event"]
            self._desktop_notices.observe(event, online=self._online)
            if _approval_event(event["kind"]):
                self._approvals_dirty = True
            if is_file_edit(event):
                return
            self.host.event(event)
            if (
                event["kind"] == "agent.panel_requested"
                and event["payload"]["panel"] == "side_agent"
                and self._online
                and side_agents_available(self.edition)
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
        return min((timeout for timeout in (updates, click) if timeout is not None), default=None)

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

    def approval_key(self, key: str, *, painted: tuple[str, str] | None, input_kind: str) -> str | None:
        """Apply a key only to the effect/digest that was actually painted."""
        card = self.approvals.focused
        if card is None or key not in ("a", "d", "v"):
            return None
        matched = painted == (card.effect, card.digest)
        if not matched or input_kind != "key":
            return None
        source = self._approval_state()
        before = len(self.approvals.cards)
        message = self.approvals.handle_key(self.client, key)
        if len(self.approvals.cards) != before:
            self._approvals_decided += 1
        action = "view" if key == "v" else "stale" if len(self.approvals.cards) == before else (
            "approve" if key == "a" else "deny"
        )
        ui_trace.emit("approval", action, source=source, target=self._approval_state(),
                      key=key, painted=matched, input_kind=input_kind)
        self._approvals_dirty = True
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
                if queue is not None and [c.digest for c in queue.cards] != [c.digest for c in self.approvals.cards]:
                    source = self._approval_state()
                    self.approvals = queue
                    ui_trace.emit("approval", "sync", source=source, target=self._approval_state())
        if self._approvals_dirty and self._approvals_sync is None:
            self._approvals_dirty = False
            self._approvals_sync_decided = self._approvals_decided
            self._approvals_sync = wake_after(
                submit(_fetch_approvals, self.client), self.wake
            )

    def update(self) -> None:
        for body in self._job_updates.drain(time.monotonic()):
            self.host.live(body)
        if self._float_tool is not None and self._float_tool.done():
            future, self._float_tool = self._float_tool, None
            try:
                future.result()
            except (OSError, ValueError, TimeoutError) as error:
                self.status = f"Float tool · {error}"
        self._update_approvals()
        if self._agent_write is not None and self._agent_write.done():
            request, self._agent_write = self._agent_write, None
            try:
                request.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.status = f"Agent UI · {error}"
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
            except (OSError, ValueError, KeyError, TypeError):
                if identity in self.host.sources:
                    self.host.sources[identity].reset_live()
                    self.host.generation += 1
            self._hydrated.add(identity)
        if not self._online:
            return
        needed = dict.fromkeys(mount.source_id for mount in self.host.layout.mounts)
        needed.update(dict.fromkeys(source for _, _, source, _ in self.host.pin_bindings()))
        needed.update(dict.fromkeys(self.agent_ui.source_ids()))
        needed.update(dict.fromkeys(
            name for name, source in self.host.sources.items() if source.pack.manifest.id == "jobs"
        ))
        if self.program_status is not None:
            needed.update(dict.fromkeys(
                name for name, source in self.host.sources.items() if source.pack.launch_receipts
            ))
            self.program_status.update(self.host.sources, self.approval_pending)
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
                self.status = f"Preview · {candidate['tiling']} · {len(candidate['mounts'])} mounts"
                return
            previous_pending = self.host.approval_pending
            self.host.set_layout(result)
            if focus_generation != self._focus_generation and previous_pending:
                self.host.approval_pending = True
            if report:
                self.status = f"Layout · {self.host.layout.tiling.value} · #{self.host.layout.revision}"
        except (OSError, ValueError, KeyError, TypeError) as error:
            if report:
                self.status = f"Layout · {error}"

    @property
    def side(self) -> bool:
        return self.agent_ui.wide or any(
            mount.slot
            in (Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM, Slot.REX_RIGHT, Slot.REX_BELOW)
            for mount in self.host.layout.mounts
        )

    def compose_frame(self, width, panes, view, *, legacy, protected, inspecting,
                      allow_agent, stop_pending, timeline, current_turn, live):
        """Compose terminal mounts and return the exact approval identities shown."""
        from .terminal_layout import approval_rows

        content_width = panes.core_width
        mounted_side, mounted_inline = self.compose(width, panes, view, legacy=legacy,
                                                    protected=protected)
        agent_room = min(12, max(0, view - 4))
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
                    rows = agent.panels_rows(self.host, panes.side_width, view - len(mounted_side))
                    agent_side = bool(rows)
                    mounted_side += rows
                rows = agent.inline(
                    self.host, timeline, content_width,
                    agent_room - len(mounted_inline), compact=not wide_agent,
                )
                agent_inline = bool(rows)
                mounted_inline += rows
        if current_turn and allow_agent and agent_prompt is None:
            items = self.agent_ui.checklist(current_turn)
            if items is None:
                items = live.active[current_turn].get("checklist", ())
            glyphs = {"pending": "◇", "active": "◆", "done": "✓", "failed": "✗"}
            room = min(12, max(0, view - 5 - len(mounted_inline)))
            if items and room:
                agent_inline = True
                mounted_inline = list(mounted_inline) + [("status", "Agent checklist")] + [
                    ("detail", f"{glyphs.get(item['state'], '?')} {item['text']}") for item in items[:room]
                ]
        card = self.approvals.focused
        shown_card = None
        if card is not None and not inspecting:
            agent_inline = False
            mounted_inline = approval_rows(
                self.approvals, content_width, view
            )
            if len(mounted_inline) >= 3 and mounted_inline[2][1].endswith(card.digest[:12]):
                shown_card = (card.effect, card.digest)
        ui_trace.emit("agent", "paint", protected=protected or self.approval_pending,
                      allow_agent=allow_agent, agent_rendered=agent_side or agent_inline)
        return mounted_side, mounted_inline, agent_prompt, shown_card

    def compose(
        self, width, panes, capacity, *, legacy: bool, protected: bool
    ) -> tuple[list, list]:
        regions = {}
        wide = width >= WIDE_COLUMNS and panes.side_start is not None and not legacy
        if wide:
            midpoint = (capacity + 1) // 2
            regions[Slot.RIGHT_TOP] = Extent(panes.side_width, midpoint)
            regions[Slot.RIGHT_BOTTOM] = Extent(panes.side_width, capacity - midpoint)
        compact_rows = min(3, capacity // 3)
        if compact_rows and not protected:
            regions[Slot.COMPOSER_TOP] = Extent(panes.core_width, compact_rows)
        if not self.host.layout.mounts:
            self.frame = None
            return [], []
        self.frame = self.host.render(width, regions)
        side, compact = [], []
        for slot in self.frame.slots:
            placement = slot.placement
            if placement.slot == Slot.COMPOSER_TOP:
                target, start = compact, placement.row
            elif placement.slot in {Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM}:
                target = side
                start = placement.row + (
                    midpoint if placement.slot == Slot.RIGHT_BOTTOM else 0
                )
            else:
                continue
            if len(target) < start + len(slot.lines):
                target.extend([("muted", "")] * (start + len(slot.lines) - len(target)))
            for index, line in enumerate(slot.lines, start):
                target[index] = (line.style.value, line.text)
        return side, compact

    def navigate(self, key: int | str) -> bool:
        if self.frame is None or self.host.approval_pending:
            return False
        focused = self.host.focus
        visible = {slot.mount: slot for slot in self.frame.slots}
        selectable = [
            mount_id
            for mount_id, mount in self.host.mount_ids.items()
            if mount in visible
            and visible[mount].selectable_keys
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
        slot = visible[self.host.mount_ids[focused]]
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
            if self.program_status is None:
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
        if key in (10, 13, 20):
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
            if not 5 <= len(words) <= 35 or len(words[3:]) != len(set(words[3:])):
                raise ValueError("An activity group requires 2–32 distinct tool IDs")
            self.change(
                "apply",
                changes=[
                    {
                        "change": "group_tools",
                        "group_id": words[1],
                        "turn": words[2],
                        "tool_ids": words[3:],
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
            raise ValueError(f"Unknown source {source}")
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
