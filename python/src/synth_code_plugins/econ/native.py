"""Owner-side input for the registered, sandbox-rendered Econ Glyph panel."""

from __future__ import annotations

import curses
import json
import sys
import time
from dataclasses import dataclass

from synth_code.cells import cell_width
from synth_code.plugin_host import SurfaceHost
from synth_code.terminal_layout import palette
from synth_code.view import (
    InputDecoder,
    InputEventKind,
    TerminalInput,
    composer_view,
    decode_batch,
    fit_cells,
    run_curses,
)
from synth_code.views import line_spans

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.public_adapter import load_public, owner
from synth_code_plugins._sdk.push import publish

from .backend.synth_econ_project import ID, EconError, digest, encode, private_write
from .backend.synth_econ_witness import QueueWitness
from .figures import EXAMPLES, SCHEMA, calculate, projection
from .projection import snapshot
from .workspace import PROBLEMS, Desk, clean

VIEWS = ("econ-arrivals", "econ-research", "econ-proof-review", "econ-learn-publish")


@dataclass
class Controls:
    finishes: tuple[float, ...]
    routes: list[dict]
    index: int
    clock: float
    zoom: bool = True
    playing: bool = False
    tab: int = 0
    figure: dict | None = None
    example: int = 0
    position: int = 0
    selected: int = 0

    def spec(self):
        if self.example:
            kind = list(EXAMPLES)[self.example - 1]
            return {"schema": SCHEMA, "kind": kind, **EXAMPLES[kind]}
        return self.figure

    @property
    def start(self):
        end = max(self.finishes)
        return (
            max(0, end - max(2 * (end - min(self.finishes)), end * 0.003))
            if self.zoom
            else 0
        )

    def move(self, key):
        if key in ("\t", 9):
            self.tab = (self.tab + 1) % len(VIEWS)
            self.playing = False
            return
        if key == "g" and not self.tab:
            self.playing = False
            self.example = (self.example + 1) % (len(EXAMPLES) + 1)
            self.position = 0
            return
        if self.spec():
            model = calculate(self.spec(), self.position)
            count = model["figure"]["count"]
            if key in (curses.KEY_LEFT, curses.KEY_UP, "j", "h"):
                self.position = (self.position - 1) % count
            elif key in (curses.KEY_RIGHT, curses.KEY_DOWN, "k", "l"):
                self.position = (self.position + 1) % count
            elif key in ("0", curses.KEY_HOME):
                self.position = 0
            elif key == curses.KEY_END:
                self.position = count - 1
            return
        if not self.routes:
            return
        end = max(self.finishes)
        if key in (curses.KEY_UP, "k", curses.KEY_DOWN, "j"):
            self.index = (
                self.index + (1 if key in (curses.KEY_DOWN, "j") else -1)
            ) % len(self.routes)
        elif key == " ":
            self.playing = not self.playing
            if self.playing and self.clock >= end:
                self.clock = self.start
        elif key == "z":
            self.zoom = not self.zoom
            if self.clock < self.start:
                self.clock = min(self.finishes)
        else:
            self.playing = False
            if key in ("1", "2", "3", "4") and int(key) <= len(self.finishes):
                self.clock = self.finishes[int(key) - 1]
            elif key in ("0", curses.KEY_HOME):
                self.zoom = False
                self.clock = 0
            elif key == curses.KEY_END:
                self.clock = end
            elif key in ("h", "l", curses.KEY_LEFT, curses.KEY_RIGHT):
                sign = 1 if key in ("l", curses.KEY_RIGHT) else -1
                self.clock = min(
                    end, max(self.start, self.clock + sign * (end - self.start) / 100)
                )

    def advance(self):
        end = max(self.finishes)
        self.clock = min(end, self.clock + (end - self.start) / 32)
        self.playing = self.clock < end

    def payload(self, project, revision):
        data = snapshot(project, index=self.index, time=self.clock, revision=revision)
        if self.spec():
            data.pop("cursor", None)
            data.update(
                projection(
                    self.spec(),
                    self.position,
                    example=bool(self.example),
                    selected=self.selected,
                )
            )
            return data
        if self.routes:
            data["cursor"]["focus"] = {
                "index": self.index,
                "routes": self.routes,
                "playing": self.playing,
                "zoom": self.zoom,
            }
        return data


def controls(project):
    state = project.read()
    if "figure" in state["artifacts"]:
        spec = json.loads(project.content(state["artifacts"]["figure"]["sha256"]))
        calculate(spec)
        return Controls((), [], 0, 0, figure=spec), state["revision"]
    if "witness" not in state["artifacts"]:
        return Controls((), [], 0, 0, tab=1), state["revision"]
    witness = QueueWitness.parse(
        json.loads(project.content(state["artifacts"]["witness"]["sha256"]))
    )
    routes = [
        {"id": edge.key, "tail": edge.tail, "head": edge.head} for edge in witness.edges
    ]
    index = next(i for i, e in enumerate(witness.edges) if e.head == witness.sink)
    finishes = tuple(float(case.completion) for case in witness.cases)
    return Controls(
        finishes, routes, index, min(finishes), min(finishes) < max(finishes)
    ), state["revision"]


def layout(height, width, control, desk):
    if control.tab == 4:
        if desk.rune.blind or not desk.rune.session:
            return 0, 0, 2, 2
        split = width // 2 if width >= 74 and (control.spec() or control.routes) else 0
        return max(0, split - 3), max(3, height // 2 - 1), split + 2, 2
    if not control.tab:
        return width - 4, height - 4, 0, 0
    if desk.blind or not (control.routes or control.spec()):
        return 0, 0, 2, 2
    if width >= 88:
        split = max(43, min(width - 39, int(width * 0.59)))
        if width >= 106:
            split = max(71, split)
        return split - 3, height - 5, split + 2, 2
    rows = max(3, min(9, height // 3))
    return width - 4, rows, 2, rows + 3


def paint(screen, styles, lines, control, desk, geometry):
    height, width = screen.getmaxyx()
    screen.erase()
    if height < 8 or width < 24:
        screen.refresh()
        return

    def put(y, x, text, style):
        value = fit_cells(clean(text).replace("\n", " "), max(0, width - x - 1))
        if value and y < height:
            screen.addstr(y, x, value, styles.get(style, 0))
        return x + cell_width(value)

    tab = control.tab
    x = put(
        0, 2, "Synth Code   /   Synth Econ      " if width >= 88 else "Econ  ", "brand"
    )
    for i, title in enumerate(
        ("Glyph", "Research", "Proof & Review", "Learn & Publish", "Rune")
    ):
        x = put(0, x, " " + title + " ", "selection" if i == tab else "muted")
    _, rows, left, top = geometry
    for row, line in enumerate(lines[: max(0, rows)], 2):
        x = 2
        for span in line_spans(line):
            x = put(row, x, span.text, span.style.value)
    if tab and tab != 4:
        if left > 2:
            for y in range(2, height - 3):
                put(y, left - 2, "│", "muted")
        for i, line in enumerate(desk.rows(tab, width - left - 2, height - top - 3)):
            style = (
                "brand"
                if not i
                else "user"
                if line.startswith(("›", "↵", "["))
                else "detail"
            )
            put(top + i, left, line, style)
    keys = (
        "←→ Step   G Example   "
        if control.spec()
        else "↑↓ Edge   ←→ Clock   Space Play   Z Zoom   1/2 Finish   G Example   "
    )
    if tab == 4:
        keys = desk.rune.paint(put, height, width, geometry, control)
    elif tab:
        keys = "←→ Glyph   [ ] File   V View   E Write   I Import   PgUp/Dn   "
        if not desk.blind:
            put(
                height - 3,
                2,
                "A Collaborate   O Object   X Resolve   U Changes"
                + ("   F Pi figure" if tab == 1 else ""),
                "muted",
            )
    if tab != 4:
        keys += "W Rune   "
    if desk.blind:
        keys = "↵ Answer   B Return   "
    if desk.page:
        keys = "PgUp/Dn Scroll   ↵ Back   "
    if desk.proposal:
        keys = "PgUp/Dn Scroll   Y Apply   N Discard   "
    if desk.job:
        put(height - 2, 2, " · ".join(part for part in ("● Running", desk.job[0]) if part), "brand")
    elif desk.message:
        put(height - 2, 2, desk.message, "user")
    if desk.prompt:
        editor = composer_view(
            clean(desk.buffer), desk.caret, width - 5, min(7, height // 3)
        )
        y = height - len(editor.lines) - 1
        for row in range(y, height):
            screen.move(row, 0)
            screen.clrtoeol()
        put(
            y,
            2,
            (desk.message or desk.prompt)
            + "   ·   ↵ Save   Ctrl-J Newline   Esc Cancel",
            "brand",
        )
        for i, line in enumerate(editor.lines):
            put(y + 1 + i, 2, line, "user")
        screen.move(y + 1 + editor.cursor[0], min(width - 2, 2 + editor.cursor[1]))
        curses.curs_set(1)
    else:
        curses.curs_set(0)
        put(
            height - 1,
            2,
            keys
            + (
                "Q Close"
                if desk.blind or (tab == 4 and desk.rune.blind)
                else "Tab View   Q Close"
            ),
            "muted",
        )
    screen.refresh()


def restore(path, control, desk):
    if path.is_file() and not path.is_symlink() and path.stat().st_size < 1024:
        try:
            data = json.loads(path.read_bytes())
            if data["tab"] in range(5):
                control.tab = int(data["tab"])
            if (
                control.routes
                and data["witness"] == desk.state["artifacts"]["witness"]["sha256"]
            ):
                control.index = int(data["index"]) % len(control.routes)
                control.zoom = bool(data["zoom"])
                control.clock = max(
                    control.start, min(float(data["clock"]), max(control.finishes))
                )
            control.position = int(data["position"]) % 145
            if getattr(desk, "rune", None) and desk.rune.session:
                desk.rune.section = int(data.get("section", 0)) % len(desk.rune.parts)
                control.selected = int(data.get("selected", 0)) % 4
            from .workspace import DOCUMENTS, GATES

            desk.gate = int(data["gate"]) % len(GATES)
            desk.positions = [
                int(data["files"][i]) % max(1, len(doc))
                for i, doc in enumerate(DOCUMENTS)
            ]
        except (IndexError, *PROBLEMS):
            pass
    if desk.blind:
        control.tab = 3
    elif getattr(desk, "rune", None) and desk.rune.blind:
        control.tab = 4


def _loop(screen, client, source, host, project, control, revision, desk, prefs):
    styles = palette()
    curses.curs_set(0)
    inp = TerminalInput(sys.stdin.fileno())
    decoder = InputDecoder()
    pending = False
    host.snapshot(client.send("source.snapshot", source=source.identity))
    last = None
    next_check = time.monotonic() + 1
    try:
        while True:
            now = time.monotonic()
            try:
                if desk.poll():
                    pending = True
            except (RuntimeError, *PROBLEMS) as err:
                desk.message = str(err)
            if now >= next_check or desk.rev != revision:
                if project.read()["revision"] != revision:
                    desk.refresh()
                    prior = desk.rune.session
                    desk.rune.refresh()
                    if prior is not desk.rune.session:
                        control.selected = 0
                    fresh, revision = controls(project)
                    if (
                        control.routes != fresh.routes
                        or control.finishes != fresh.finishes
                        or control.figure != fresh.figure
                    ):
                        fresh.tab = control.tab
                        control = fresh
                    if desk.blind:
                        control.tab = 3
                        control.playing = False
                    pending = True
                next_check = now + 1
            if pending:
                try:
                    data = control.payload(project, revision)
                except EconError:
                    if project.read()["revision"] != revision:
                        next_check = 0
                        continue
                    raise
                source.update(data)
                host.snapshot(client.send("source.snapshot", source=source.identity))
                pending = False
            size = inp.window_size()
            if size and size != screen.getmaxyx():
                curses.resize_term(*size)
                screen.clearok(True)
                last = None
            h, w = screen.getmaxyx()
            geometry = layout(h, w, control, desk)
            cols, rows, _, _ = geometry
            slot = (
                host.single_slot(VIEWS[0], source.identity, cols, rows, full_rows=rows)
                if cols > 0 and rows > 0
                else None
            )
            lines = slot.lines if slot else ()
            loading = bool(lines and lines[0].text == "Loading")
            signature = (
                lines,
                h,
                w,
                control.tab,
                desk.rev,
                desk.prompt,
                desk.buffer,
                desk.caret,
                desk.message,
                desk.page,
                desk.scroll,
                desk.gate,
                tuple(desk.positions),
                bool(desk.job),
                desk.rune.state.get("version"),
                desk.rune.history,
                desk.rune.chat_scroll,
                desk.rune.paper_scroll,
                desk.rune.section,
                desk.rune.lean,
                control.position,
                control.selected,
            )
            if signature != last and (not loading or last is None or desk.blind):
                paint(screen, styles, lines, control, desk, geometry)
                last = signature
            delay = decoder.timeout_ms(time.monotonic())
            inp.poll(min(delay or 200, 35 if loading else 140))
            events = (
                decode_batch(inp, decoder, time.monotonic)
                if inp.buf
                else [(decoder.on_timeout(time.monotonic()), 0)]
            )
            for kind, key in events:
                if kind in {
                    InputEventKind.INTERRUPT,
                    InputEventKind.EOF,
                    InputEventKind.DETACH,
                }:
                    return
                if kind == InputEventKind.ESC:
                    desk.reset()
                    desk.proposal = None
                if desk.prompt and (
                    kind == InputEventKind.PASTE_TEXT or kind == InputEventKind.EDIT
                ):
                    desk.input("\n" if key == "newline" else key)
                if kind != InputEventKind.KEY:
                    continue
                if not desk.prompt and key in ("q", "Q"):
                    return
                try:
                    if not desk.prompt and isinstance(key, str):
                        key = key.lower()
                    if control.tab == 4:
                        before = (
                            control.position,
                            control.selected,
                            control.index,
                            control.clock,
                            control.tab,
                        )
                        desk.rune.key(key, control)
                        pending = pending or before != (
                            control.position,
                            control.selected,
                            control.index,
                            control.clock,
                            control.tab,
                        )
                    elif (
                        key == "w"
                        or (
                            control.tab == 3
                            and key in ("\r", 13, curses.KEY_ENTER)
                            and desk.rune.session
                            and not (
                                desk.lesson or desk.agent or desk.grader or desk.page
                            )
                        )
                    ) and not (desk.prompt or desk.blind or desk.proposal or desk.job):
                        desk.reset()
                        desk.rune.refresh()
                        control.tab = 4
                        control.example = 0
                        control.playing = False
                        pending = True
                    elif not desk.key(key, control.tab):
                        if key in ("\t", 9):
                            desk.reset()
                        control.move(key)
                        pending = True
                except (RuntimeError, *PROBLEMS) as err:
                    desk.message = str(err)
                    next_check = 0
            if not pending and control.playing and not loading:
                control.advance()
                pending = True
    finally:
        inp.close()
        desk.pool.shutdown(wait=True)
        private_write(
            prefs,
            encode(
                {
                    "tab": control.tab,
                    "section": desk.rune.section,
                    "selected": control.selected,
                    "index": control.index,
                    "clock": control.clock,
                    "zoom": control.zoom,
                    "position": control.position,
                    "files": desk.positions,
                    "gate": desk.gate,
                    "witness": desk.state["artifacts"].get("witness", {}).get("sha256"),
                }
            ),
        )


def interactive(
    client,
    workspace,
    identity,
    project,
    mounted,
    *,
    actor="reader",
    agent=None,
    grader=None,
):
    token = owner.set((client, workspace))
    try:
        pack = load_public("econ")
        if not pack:
            raise EconError("The enabled Econ environment is unavailable")
        host = SurfaceHost([pack], run=client.run)
        control, revision = controls(project)

        if not ID.fullmatch(actor):
            raise EconError("Invalid participant ID")
        prefs = client.state / (
            "econ-" + digest(encode([str(project.root), actor])) + ".json"
        )
        desk = Desk(project, actor, agent, grader)
        from .research_rune import Companion

        desk.rune = Companion(desk)
        restore(prefs, control, desk)

        def drive(source, _endpoint):
            source.health(Health.CONNECTED)
            source.update(control.payload(project, revision))
            try:
                with mounted(client, identity, None):
                    host.set_layout(client.send("ui_manage", action="observe", args={}))
                    run_curses(
                        _loop,
                        client,
                        source,
                        host,
                        project,
                        control,
                        revision,
                        desk,
                        prefs,
                        state_dir=client.state,
                    )
            finally:
                source.health(Health.STALE)

        publish(
            client,
            pack,
            identity,
            None,
            drive,
            require_enabled=pack.responsive.authorize,
        )
    finally:
        owner.reset(token)
