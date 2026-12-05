"""Bounded push-to-curses coordination for mounted and inline plugin views."""

from __future__ import annotations

import curses
from collections.abc import Callable
from concurrent.futures import Future
from enum import Enum

from .approvals import ApprovalQueue, ApprovalsUnavailable
from .edition import Edition, side_agents_available
from .file_edit_facts import is_file_edit
from .live_turns import submit, wake_after
from .plugin_host import SurfaceHost
from .views import Extent, Slot, ViewFrame
from .views.tiling import WIDE_COLUMNS

_LAYOUT_EVENTS = {
    "approval.requested",
    "approval.resolved",
    "approval.closed",
    "effect.proposed",
    "effect.approved",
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
        self.host = (
            SurfaceHost(run=getattr(client, "run", None)) if host is None else host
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
        kind = frame["type"]
        if kind in {"resyncing", "refused", "disconnected"}:
            self.host.disconnected()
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
            else:
                self.host.live(body)

    @property
    def approval_pending(self) -> bool:
        """A card is queued, or the daemon focused an approval surface."""
        return bool(self.approvals.cards) or self.host.approval_pending

    def approval_key(self, key: str) -> str | None:
        """Route a/d/v to the focused card; None when no card or not a card key."""
        if not self.approvals.cards:
            return None
        before = len(self.approvals.cards)
        message = self.approvals.handle_key(self.client, key)
        if len(self.approvals.cards) != before:
            self._approvals_decided += 1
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
                    self.approvals = queue
        if self._approvals_dirty and self._approvals_sync is None:
            self._approvals_dirty = False
            self._approvals_sync_decided = self._approvals_decided
            self._approvals_sync = wake_after(
                submit(_fetch_approvals, self.client), self.wake
            )

    def update(self) -> None:
        self._update_approvals()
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
        return any(
            mount.slot
            in (Slot.RIGHT_TOP, Slot.RIGHT_BOTTOM, Slot.REX_RIGHT, Slot.REX_BELOW)
            for mount in self.host.layout.mounts
        )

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

    def select_group(self, key: int | str, visible: dict[str, int]) -> bool:
        if self.host.approval_pending or not visible:
            self.group_focus = None
            return False
        ordered = sorted(visible, key=visible.__getitem__)
        selected = self.group_focus in visible
        if key == 7:
            self.group_focus = None if selected else ordered[0]
            return True
        if not selected:
            return False
        if key in (curses.KEY_DOWN, curses.KEY_UP):
            step = 1 if key == curses.KEY_DOWN else -1
            self.group_focus = ordered[
                (ordered.index(self.group_focus) + step) % len(ordered)
            ]
            return True
        if key in (10, 13):
            group = next(
                (
                    group
                    for group in self.host.activity_groups
                    if group["group_id"] == self.group_focus
                ),
                None,
            )
            if group is not None:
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

    def command(self, text: str) -> None:
        words = text.split()
        if not words or words == ["observe"]:
            self.change("observe")
        elif words == ["undo"]:
            self.change("undo")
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
