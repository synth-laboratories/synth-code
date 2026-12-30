"""Project agent presentation receipts without changing transcript rows."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import blake2s
from uuid import uuid4

from . import ui_trace
from .job_tray import JobRow
from .labels import code_words
from .limits import LIMITS
from .omission import fit_rows, fit_tail, more_marker
from .panel_pill import PillItem, PillOf, face_text
from .terminal_automations import AutomationsPane, render_automation_list
from .view import fit_cells, sanitize_text


class PanelCaption(str):
    """Carries the approved panel identity through terminal row composition."""

    def __new__(cls, text: str, panel_id: str):
        caption = super().__new__(cls, text)
        caption.panel_id = panel_id
        return caption


class AgentUi:
    def __init__(self) -> None:
        self.revision = 0
        self.presentation: dict = {}
        self.pending: dict | None = None
        self.panel_revisions: dict[str, int] = {}
        self.positioned = None
        self.can_undo = False
        # The panels that the person keeps as pills. The agent's own pills are in `presentation`.
        self.kept: tuple[PillItem, ...] = ()
        self._trace_scope: str | None = None

    def kept_ids(self, of: PillOf) -> frozenset[str]:
        """The things of one kind that a pill shows already."""
        return frozenset(pill.panel.removeprefix(f"{of.value}:") for pill in self.kept if pill.of is of and pill.panel)

    def observe(self, frame) -> None:
        if frame["type"] == "history":
            metadata = frame.get("state") or frame["history"]
            if state := metadata.get("agent_ui"):
                self._apply(state["revision"], state)
        elif frame["type"] == "event":
            event = frame["event"]
            if event["kind"] == "agent.ui.changed" and (state := event["payload"].get("state")):
                self._apply(event["seq"], state, event)

    def _apply(self, revision: int, state: dict, event: dict | None = None) -> None:
        if revision >= self.revision:
            previous, presentation, pending = self.revision, self.presentation, self.pending
            self.revision = revision
            self.presentation = state["presentation"]
            self.pending = state["pending"]
            self.panel_revisions = state.get("panel_revisions", {})
            self.can_undo = state.get("undo_from", 0) > 0
            if ui_trace.enabled():
                self._trace_apply(previous, presentation, pending, state, event)

    def _trace_apply(self, previous, presentation, pending, state, event):
        actor = (event.get("actor_ref") or {}).get("kind") if event is not None else None
        source = "pending" if pending else "ready" if previous else "unavailable"
        target = "pending" if self.pending else "ready"
        counts = {"panels": len(self.panels), "pills": len(self.presentation.get("pills", {}))}
        fields = dict(source=source, target=target, revision=self.revision,
                      previous_revision=previous, **counts)
        if actor not in ("agent", "owner"):
            ui_trace.emit("agent", "snapshot", **fields)
            return
        payload = event["payload"]
        kind = actor + "_commit"
        intent = self.pending["action"] if actor == "agent" and self.pending else payload
        turn = event.get("turn")
        if turn is not None:
            if self._trace_scope is None:
                # All attaches in a recorded session share its trace file.
                # Independent test cases use different files even if their fixture IDs match.
                sink = ui_trace.installed()
                self._trace_scope = str(sink.path) if sink is not None else uuid4().hex
            identity = f"{self._trace_scope}\x1f{event.get('run', '')}\x1f{turn}".encode()
            turn_key = blake2s(identity, digest_size=16).hexdigest()
        else:
            turn_key = None
        closed = state.get("closed", {})
        view = intent.get("view") if intent["action"] == "panel" else None
        reopened = view is not None and turn is not None and any(
            closed.get(key) == turn for key in (intent["id"], f"{view['source']}:{view['view']}")
        )
        accepted = actor == "owner" and pending is not None and (
            view is not None or intent["action"] == "swift_panel"
            or intent["action"] == "layout" and intent.get("tiling") is not None
        )
        ui_trace.emit(
            "agent", kind, **fields, intent=intent["action"], turn=turn_key,
            expected_revision=intent.get("expected_revision"), reopened_closed=reopened,
            presentation_changed=presentation != self.presentation,
            accepted=accepted,
            intent_matches_pending=accepted and all(
                payload.get(key) == value for key, value in pending["action"].items()
            ),
        )

    @property
    def panels(self) -> dict:
        return self.presentation.get("panels", {})

    @property
    def wide(self) -> bool:
        return bool(self.panels) and self.presentation["tiling"] == "balanced"

    def source_ids(self):
        for panel in self.panels.values():
            yield panel["source"]
        follow = self.presentation.get("follow")
        if follow and follow["kind"] == "job":
            yield follow["id"]

    def confirmation(self, width: int) -> str | None:
        if self.pending is None:
            return None
        action = self.pending["action"]
        if action["action"] == "swift_panel":
            verb = "Remove" if action["panel"] is None else "Set"
            suffix = f"? [y/n] #{self.revision}"
            label = f"{verb} panel {action['id']}"
            if width < len(verb) + len(suffix) + 8:
                return None
            return fit_cells(label, width - len(suffix)) + suffix
        detail = (
            f"mount {action['view']['view']}"
            if action["action"] == "panel"
            else f"layout {code_words(action['tiling'] or 'undo')}"
        )
        prompt = f"Agent {detail}? [y/n] #{self.revision}"
        return prompt if fit_cells(prompt, width) == prompt else None

    def checklist(self, turn):
        state = self.presentation.get("checklist")
        if state is not None and state[0] == turn:
            return state[1]
        return None

    def _tool_target(self, key):
        target = self.presentation.get(key)
        return (target["turn"], target["tool"]) if target else None

    def _follow_tool(self):
        follow = self.presentation.get("follow")
        if follow and follow["kind"] == "tool":
            target = follow["target"]
            return target["turn"], target["tool"]
        return None

    def position(self, viewport) -> int | None:
        """Apply the newest scroll intent once, after its row has been projected."""
        focus = self.presentation.get("focus")
        target = focus.get("sequence") if focus and "sequence" in focus else (
            self._tool_target("focus") or self._follow_tool()
        )
        if target is None:
            self.positioned = None
            return None
        intent = (target, self.presentation.get("focus"), self.presentation.get("follow"))
        if self.positioned == intent:
            return None
        row = (
            viewport.transcript.viewport_offset((target, 0)) if isinstance(target, int)
            else viewport.transcript.tool_rows.get(target)
        )
        if row is None:
            return None
        self.positioned = intent
        return viewport.visible_row(row)

    def inline(
        self, host, timeline, width: int, limit: int, *, compact: bool, panel_rows=None
    ) -> list:
        if limit <= 0:
            return []
        if prompt := self.confirmation(width):
            return [("status", prompt)]
        now = datetime.now(UTC)
        rows = [("status", "◇ " + (pill.text if pill.face is None else face_text(pill.face, now))) for pill in self.kept]
        rows += [
            ("status", f"◆ Agent · {text}")
            for text in self.presentation.get("pills", {}).values()
        ]
        if len(rows) >= limit:
            return _fit_agent_rows(rows, limit)
        target = self._tool_target("expand") or self._follow_tool()
        if target:
            preview = ()
            for event in reversed(timeline):
                if event["kind"] not in {"tool.started", "tool.finished"}:
                    continue
                payload = event["payload"]
                if (event.get("turn"), payload.get("tool_id")) != target:
                    continue
                block = (event.get("history_change") or {}).get("upsert") or {}
                if event["kind"] == "tool.finished":
                    preview = payload.get("preview", ())
                if label := block.get("target") or payload.get("target"):
                    rows.append(("status", f"Agent · {label}"))
                    rows.extend(("muted", sanitize_text(line)) for line in preview[:limit])
                    break
        follow = self.presentation.get("follow")
        if (
            follow
            and follow["kind"] == "job"
            and (source := host.sources.get(follow["id"]))
            and source.pack.manifest.id == "jobs"
        ):
            job = JobRow.project(source.fact, source.live)
            rows.append(("status", f"Agent · {job.summary}"))
            tail, earlier = fit_tail(job.tail.splitlines(), LIMITS.agent_job_tail_lines)
            if earlier:
                rows.append(("muted", more_marker(earlier, "earlier lines")))
            rows.extend(("muted", sanitize_text(line)) for line in tail)
        if compact:
            rows.extend(
                self.panels_rows(
                    host, width, limit - len(rows), compact=True, panel_rows=panel_rows
                )
            )
        return _fit_agent_rows(rows, limit)

    def panel_caption(self, panel_id: str) -> PanelCaption:
        panel = self.panels[panel_id]
        caption = f"Agent · {panel['view']} · {panel['source']}"
        if sum(other == panel for other in self.panels.values()) > 1:
            caption = f"{caption} · {panel_id}"
        return PanelCaption(caption, panel_id)

    def panels_rows(
        self, host, width: int, limit: int, *, compact: bool = False, panel_rows=None
    ) -> list:
        if limit <= 0 or not self.panels:
            return []
        mounted = {(mount.source_id, mount.view_id) for mount in host.layout.mounts}
        panels = [
            (panel_id, panel)
            for panel_id, panel in self.panels.items()
            if (panel["source"], panel["view"]) not in mounted
        ]
        if not panels:
            return []
        rows = []
        size = max(1, limit // len(panels))
        for panel_id, panel in panels:
            if len(rows) >= limit:
                break
            # The source names what the panel shows; a view id alone ("score") does not (live16-visfix).
            rows.append(("status", self.panel_caption(panel_id)))
            if size == 1:
                continue
            custom = (
                panel_rows(panel_id, width, size - 1, compact=compact)
                if panel_rows is not None
                else None
            )
            if custom is not None:
                rows.extend(custom[:size - 1])
                continue
            lines = host.single(panel["view"], panel["source"], width, size - 1, compact=compact)
            rows.extend((line.style.value, line.text) for line in lines[:size - 1])
        return rows[:limit]

    @staticmethod
    def automation_rows(automations: AutomationsPane, width: int, limit: int) -> list:
        """Project compact automation drawer rows bounded to `limit`."""
        if limit <= 0 or automations.view is None or not automations.view.rows:
            return []
        rows = render_automation_list(
            automations.view, width, selected_id=automations.selected_id, focused=False)
        return _fit_agent_rows(rows, limit)


def _fit_agent_rows(rows: list, limit: int) -> list:
    """Cap agent rows at ``limit``; the last row says how many were left out (agent_rows_max)."""
    shown, hidden = fit_rows(rows, limit)
    return shown + ([("muted", more_marker(hidden))] if hidden else [])
