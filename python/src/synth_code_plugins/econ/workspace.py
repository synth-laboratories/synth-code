"""Owner-only research desk. No document, draft or conversation enters the source feed."""

from __future__ import annotations

import curses
import json
import subprocess
import tempfile
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from synth_code.view import apply_composer_edit, composer_line_move

from . import collaborator, tutor
from .backend import synth_econ_archive as archive
from .backend.synth_econ_backend import PUBLIC_EXAMPLES
from .backend.synth_econ_project import (
    AUDITS,
    ID,
    EconError,
    Project,
    Role,
    digest,
    encode,
)
from .backend.synth_econ_replay import IsolatedReplayRunner
from .backend.synth_econ_trace_recorder import RunIdentity, RunRecorder
from .journal_trace import trace_folder
from .replay_checker import replay_checker

DOCUMENTS = (
    (),
    ("source", "novelty", "argument", "figure", "witness"),
    ("model", "target", "solution", "compiler", "environment", "source", "argument"),
    ("explanation", "manuscript", "attribution", "submission", "novelty"),
)
GATES = tuple(AUDITS)
ENTER = ("\r", 13, curses.KEY_ENTER)
PROBLEMS = (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError)


def clean(value):
    return "".join(c if c.isprintable() or c == "\n" else " " for c in str(value))


def intake(path, author, question):
    """Start a project whose source is its question. PATH appears complete or not at all."""
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".econ-start-") as staging:
        staged = Project.create(Path(staging) / "project", path.name, question, author)
        staged.put_bytes("source", question.encode(), author, expected=0)
        staged.root.rename(path)
    return Project(path)


def participants(actor, agent, grader):
    """Refuse a reader ID or a pair of programs that a desk cannot tell apart."""
    if not ID.fullmatch(actor):
        raise EconError("Invalid participant ID")
    if agent and grader and agent.samefile(grader):
        raise EconError("Grader and mentor need different executables")
    if actor in {tutor.GUIDE, "local-mentor", "local-grader", "local-researcher"}:
        raise EconError("Reserved participant ID")


class Desk:
    def __init__(self, project, actor, agent=None, grader=None):
        self.project = project
        self.actor = actor
        self.agent = agent
        self.grader = grader
        participants(actor, agent, grader)
        self.positions = [0] * 4
        self.gate = 0
        self.scroll = 0
        self.page = ""
        self.message = ""
        self.prompt = ""
        self.caret = 0
        self.buffer = ""
        self.proposal = None
        self.job = None
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.session = f"desk-{uuid4().hex[:12]}"
        self.refresh()

    def refresh(self):
        self.state = self.project.read()
        self.status = self.project.status(self.state)
        self.rev = self.state["revision"]
        self.lesson = tutor.current(self.project, self.state, self.actor)
        self.roles = [r for r in archive.FILES if r in self.state["artifacts"]]

    @property
    def blind(self):
        return bool(self.lesson and self.lesson["phase"].endswith(" answer"))

    def reset(self):
        self.scroll = 0
        self.page = self.message = self.prompt = self.buffer = ""

    def show(self, text):
        self.reset()
        self.page = text

    def file(self, key):
        return self.project.content(self.state["artifacts"][key]["sha256"])

    def ask(self, title, callback):
        self.prompt = title
        self.callback = callback
        self.caret = 0
        self.buffer = ""
        self.message = ""
        self.expected = self.rev

    def input(self, key):
        if key in ENTER:
            if self.expected != self.rev:
                self.prompt = ""
                raise EconError("Draft changed during entry")
            if self.buffer.strip():
                callback, value = self.callback, self.buffer
                self.reset()
                callback(value)
                self.refresh()
        elif (
            isinstance(key, str)
            and len(key) == 1
            and (key.isprintable() or key == "\n")
        ):
            if len(self.buffer) >= 64000:
                self.message = "64,000 character limit"
                return
            self.buffer = self.buffer[: self.caret] + key + self.buffer[self.caret :]
            self.caret += 1
        elif key in (curses.KEY_UP, curses.KEY_DOWN):
            self.caret, _ = composer_line_move(
                self.buffer, self.caret, -1 if key == curses.KEY_UP else 1
            )
        else:
            action = ord(key) if isinstance(key, str) and len(key) == 1 else key
            self.buffer, self.caret, _ = apply_composer_edit(
                self.buffer, self.caret, action
            )

    def start(self, label, worker, done):
        if self.job:
            raise EconError("One operation already running")
        self.job = (label, self.rev, self.pool.submit(worker), done)

    def poll(self):
        if not self.job or not self.job[2].done():
            return False
        label, rev, future, done = self.job
        self.job = None
        result = future.result()
        self.refresh()
        if done:
            if self.rev != rev:
                raise EconError("Proposal superseded by a newer revision")
            done(result)
            self.refresh()
        else:
            self.message = f"{label} · {result}"
        return True

    def check_proof(self, revision: int, *, compile_only: bool) -> str:
        runner = IsolatedReplayRunner(replay_checker())
        receipt = runner.verify_project(self.project, expected=revision, compile_only=compile_only)
        return f"{receipt.verdict} · {receipt.finding.code}"

    def save(self, role, data, actor=None):
        self.project.put_bytes(role, data, actor or self.actor, expected=self.rev)
        self.message = f"Saved · {role}"

    def inspect(self, role):
        item = self.state["artifacts"].get(role)
        if not item:
            raise EconError(f"No {role} yet")
        body = self.file(role).decode("utf8", "replace")
        self.show(f"{role.title()} · {item['actor']}\n{item['sha256']}\n\n{body}")

    def review(self, gate, verdict, note):
        if gate == "publication" or gate == "replay":
            raise EconError("Dedicated verification required")
        if gate == "compile":
            raise EconError("Compilation needs a machine receipt")
        self.project.review(
            gate, verdict, self.actor, Role.HUMAN, note, expected=self.rev
        )
        self.message = f"{gate} · {verdict}"

    def turn(self, action, body, actor=None):
        self.project.lesson_turn(
            self.lesson["id"], actor or self.actor, action, body, expected=self.rev
        )
        self.refresh()

    def _recorder(self, task: str) -> RunRecorder:
        """One bundle for this desk session, with one run for each kind of task."""
        question = self.state["question"].encode()
        run = RunIdentity(self.state["id"], question, f"{self.session}-{task}", task, "synth-econ-desk")
        return RunRecorder(trace_folder(self.project, self.session), run)

    def consult(self, task, prompt="", action="discuss"):
        executable = self.grader if task == "grader" else self.agent
        if not executable:
            raise EconError("Local collaborator unavailable")
        data = collaborator.request(self.project, self.state, task, self.lesson, prompt)

        def done(result):
            if task == "grader":
                self.turn(result["verdict"], result["body"], "local-grader")
            elif task == "mentor":
                self.turn(action, result["body"], "local-mentor")
            else:
                if task == "figure":
                    from .curves import compile_curve

                    result["body"] = json.dumps(compile_curve(result["body"]), indent=2)
                self.proposal = (self.rev, task, result["body"])
                self.show(f"Proposed {task} · Y Apply   N Discard\n\n" + result["body"])

        recorder = self._recorder(task)
        self.start(
            task,
            lambda: collaborator.run_recorded(executable, data, self.project.root, recorder),
            done,
        )

    def discuss(self, query):
        self.turn("discuss", query)
        if self.agent:
            self.consult("mentor", query)
        else:
            self.turn(
                "discuss", tutor.discuss(self.project, self.state, query), tutor.GUIDE
            )

    def advance(self):
        _, action = tutor.next_move(self.lesson)
        if action == "new":
            self.project.lesson(self.actor, expected=self.rev, independent=True)
            self.refresh()
            action = "stage-1"
        if self.agent and (action.startswith("stage-") or action == "challenge"):
            prompt = (
                "Give a fresh changed-assumption problem without the answer."
                if action == "challenge"
                else f"Teach {tutor.STAGES[int(action[-1]) - 1]} using the current files. Ask one diagnostic question."
            )
            self.consult("mentor", prompt, action)
        elif action.startswith("stage-"):
            self.turn(
                action,
                tutor.stage(self.project, self.state, int(action[-1]) - 1),
                tutor.GUIDE,
            )
        elif action == "challenge":
            self.turn(action, tutor.challenge(self.project, self.state), tutor.GUIDE)
        elif action == "recall":
            self.turn(
                action,
                "Reconstruct the claim, assumptions, key step and limitation from memory.",
            )
        elif action == "grade":
            if self.grader:
                self.consult("grader")
            else:
                self.show(
                    "Independent review pending\n\n" + self.lesson["turns"][-1]["body"]
                )
        else:
            self.ask(action.title(), lambda text: self.turn(action, text))

    def attest(self, reader, verdict):
        lesson = tutor.current(self.project, self.state, reader)
        if not lesson or not lesson["phase"].endswith(" grading"):
            raise EconError("No pending answer")
        self.show("\n".join(t["body"] for t in lesson["turns"][-2:]))
        self.ask(
            f"{verdict.title()} · rationale",
            lambda note: self.project.lesson_turn(
                lesson["id"], self.actor, verdict, note, expected=self.rev
            ),
        )

    def preview(self):
        result, _ = archive.manifest(self.project, self.state, self.roles)
        sha = digest(encode(result))
        self.show(
            f"Local manifest · {sha}\n\n"
            + json.dumps(result, indent=2, ensure_ascii=False)
        )

    def approve(self, sha):
        self.ask(
            "Human approval · rationale",
            lambda note: archive.approve(
                self.project,
                self.roles,
                self.actor,
                note,
                expected=self.rev,
                sha=sha.strip(),
            ),
        )

    def receipt(self, gate):
        rows = [r for r in reversed(self.state["receipts"]) if r["gate"] == gate]
        detail = []
        for r in rows:
            detail.extend(
                (
                    f"{r['verdict']} · {r['actor']}",
                    r["note"],
                    json.dumps(r["basis"], indent=2),
                )
            )
            if r["evidence"]:
                detail.append(
                    self.project.content(r["evidence"]).decode("utf8", "replace")
                )
        self.show(
            f"{gate.title()} · {self.status['checks'][gate]}\n"
            + "\n".join(detail or ["No receipt"])
        )

    def key(self, key, tab):
        if self.prompt:
            self.input(key)
            return True
        if key in (curses.KEY_NPAGE, curses.KEY_PPAGE):
            self.scroll = max(0, self.scroll + (6 if key == curses.KEY_NPAGE else -6))
            return True
        if self.proposal:
            if key in ("y", "n"):
                rev, role, text = self.proposal
                self.proposal = None
                self.reset()
                if key == "y":
                    if self.rev != rev:
                        raise EconError("Proposal superseded")
                    self.save(role, text.encode(), "local-researcher")
            return True
        if self.blind and key not in (*ENTER, "b"):
            return True
        if self.job and key in (
            *ENTER,
            "a",
            "d",
            "c",
            "f",
            "y",
            "n",
            "e",
            "i",
            "o",
            "x",
            "h",
            "s",
            "t",
            "b",
        ):
            return True
        if self.page and key in (*ENTER, "b"):
            self.reset()
            return True
        if not tab:
            return False
        docs = DOCUMENTS[tab]
        role = docs[self.positions[tab]]
        gate = GATES[self.gate]
        p = self.project
        rev = self.rev
        self.message = ""
        if key in ("[", "]"):
            self.positions[tab] = (
                self.positions[tab] + (1 if key == "]" else -1)
            ) % len(docs)
            self.reset()
        elif key == "v":
            self.inspect(role)
        elif key == "e":
            self.ask(f"Edit {role} · replace", lambda s: self.save(role, s.encode()))
            if role in self.state["artifacts"]:
                body = self.file(role).decode()
                if len(body) > 64000:
                    self.reset()
                    raise EconError("Large document · import a revised file")
                self.buffer = body
                self.caret = len(body)
        elif key == "i":
            self.ask(f"{role} · local path", lambda s: self.save(role, _read(Path(s))))
        elif key == "a" and role in collaborator.INPUTS:
            self.ask(f"{role} · research brief", lambda s: self.consult(role, s))
        elif key == "o":
            self.ask(
                f"Objection · {role}",
                lambda s: p.objection(self.actor, s, role, expected=rev),
            )
        elif key == "x":
            self.show(
                "\n".join(
                    f"{o['id']} · {o['affected']} · {o['actor']}\n{o['finding']}"
                    for o in self.state["objections"]
                    if "resolution" not in o
                )
                or "No open objections"
            )
            self.ask(
                "Resolution · item number",
                lambda n: self.ask(
                    "Revised finding",
                    lambda s: p.resolve_objection(int(n), self.actor, s, expected=rev),
                ),
            )
        elif key == "u":
            self.show(
                "\n".join(
                    f"{r['role']} · r{r['revision']} · {r['actor']}\n{r['sha256']}"
                    for r in reversed(self.state["revisions"])
                )
                or "No changes"
            )
        elif tab == 1 and key == "f":
            from .curves import generate

            raw = {
                k: self.file(k).decode()
                for k in ("argument", "manuscript", "target")
                if k in self.state["artifacts"]
            }
            if "argument" not in raw:
                raise EconError("A research argument is required")

            def proposed(spec):
                body = json.dumps(spec, indent=2)
                self.proposal = (self.rev, "figure", body)
                self.show("Proposed figure · Y Apply   N Discard\n\n" + body)

            self.start("Pi · Glyph", lambda: generate(raw, self.project.root), proposed)
        elif tab == 1 and key == "c":
            self.ask(
                "open / partial / proof / disproof / failed",
                lambda v: self.ask(
                    "Checkpoint", lambda s: p.checkpoint(v, s, self.actor, expected=rev)
                ),
            )
        elif tab == 1 and key == "r":
            self.show(
                "\n\n".join(
                    f"{c['verdict']} · {c['actor']}\n{c['note']}"
                    for c in reversed(self.state["checkpoints"])
                )
                or "No checkpoints"
            )
        elif tab == 1 and key == "p":
            self.show(
                "\n\n".join(
                    f"{r['title']}\n{r['summary']}\n{r['url']}" for r in PUBLIC_EXAMPLES
                )
            )
        elif tab == 2 and key == "g":
            self.gate = (self.gate + 1) % len(GATES)
            self.reset()
        elif tab == 2 and key == "r":
            self.receipt(gate)
        elif tab == 2 and key in ("y", "n"):
            verdict = "accepted" if key == "y" else "rejected"
            if gate in {"compile", "replay", "publication"}:
                raise EconError(
                    "Dedicated verifier or human manifest approval required"
                )
            self.show(
                f"{gate.title()} · {verdict} · exact inputs\n"
                + json.dumps(p._basis(self.state, gate), indent=2)
            )
            self.ask(
                f"{gate} · {verdict} · rationale",
                lambda s: self.review(gate, verdict, s),
            )
        elif tab == 2 and key in ("f", "c"):
            self.start(
                "Compile" if key == "c" else "Replay",
                lambda: self.check_proof(rev, compile_only=key == "c"),
                None,
            )
        elif tab == 2 and key == "t":
            self.ask(
                "Timed receipt · path",
                lambda s: p.import_timed_credit(Path(s), self.actor, expected=rev),
            )
        elif tab == 3 and key in ENTER:
            self.reset()
            self.advance()
        elif (
            tab == 3
            and key == "d"
            and self.lesson
            and self.lesson["phase"] == "discussion"
        ):
            self.ask("Private question", self.discuss)
        elif tab == 3 and key == "b" and self.lesson:
            self.turn("return", "Revisit this step")
        elif tab == 3 and key == "r" and self.lesson:
            self.show(
                "\n\n".join(
                    f"{t['actor']} · {t['action']}\n{t['body']}"
                    for t in reversed(self.lesson["turns"])
                )
                or "New lesson"
            )
        elif tab == 3 and key in ("y", "n"):
            self.ask(
                "Independent grade · reader ID",
                lambda s: self.attest(s, "pass" if key == "y" else "reject"),
            )
        elif tab == 3 and key == "p":
            self.show(json.dumps(archive.release_readiness(p), indent=2))
        elif tab == 3 and key == "m":
            self.preview()
        elif tab == 3 and key == "h":
            self.preview()
            self.ask("Human approval · manifest SHA-256", self.approve)
        elif tab == 3 and key == "s":
            self.ask(
                "Local package · new directory",
                lambda s: self.show(
                    json.dumps(archive.build(p, self.roles, Path(s)), indent=2)
                ),
            )
        else:
            return False
        self.refresh()
        return True

    def body(self, tab):
        s = self.state
        if self.page and not self.blind:
            return self.page
        if self.blind:
            return (
                "Closed book · "
                + self.lesson["phase"]
                + "\n\n"
                + self.lesson["turns"][-1]["body"]
            )
        role = DOCUMENTS[tab][self.positions[tab]]
        files = s["artifacts"]
        # The store revision counts every project write, not manuscript edits (qfe55: "r1" at manuscript 0).
        title = f"{s['id']}   /   project r{self.rev}   /   Private · {self.actor}"
        doc = f"[ ]  {role.title()}   ·   " + (
            files[role]["sha256"][:10] if role in files else "missing"
        )
        if tab == 1:
            notes = s["checkpoints"]
            latest = notes[-1]["note"] if notes else "No checkpoint"
            return "\n".join(
                [
                    title,
                    "",
                    s["question"],
                    "",
                    doc,
                    "",
                    "Research · " + self.status["research"],
                    latest[:440],
                    "",
                    *[
                        f"{'✓' if k in files else '○'}  {k.title()}"
                        for k in DOCUMENTS[1]
                    ],
                    "",
                    "C Checkpoint   R History   P Public results",
                ]
            )
        if tab == 2:
            gate = GATES[self.gate]
            roles, gates = AUDITS[gate]
            if gate == "compile":
                roles = ("model", "environment", "solution")
            rows = [
                f"{'›' if k == gate else ' '} {k.title():<16} {v}"
                for k, v in self.status["checks"].items()
            ]
            return "\n".join(
                [
                    title,
                    "",
                    doc,
                    "",
                    *rows,
                    "",
                    "Inputs · " + ", ".join((*roles, *gates)),
                    f"Timed · {self.status['timed_credit']}",
                    "",
                    "G Gate    R Evidence    Y/N Review",
                    "C Compile   F Replay   T Timed receipt",
                ]
            )
        if (
            getattr(self, "rune", None)
            and self.rune.session
            and not (self.lesson or self.agent or self.grader)
        ):
            return "\n".join(
                [
                    title,
                    doc,
                    "",
                    f"Rune · {self.rune.state['mastery']} · private",
                    "↵ Open workspace",
                    "",
                    s["question"],
                    "",
                    f"Objections {self.status['objections']}   ·   {self.status['checks']['didactic']} didactic",
                    "P Readiness   M Manifest",
                    "H Human approval   S Local package",
                ]
            )
        label, _ = tutor.next_move(self.lesson)
        phase = self.lesson["phase"] if self.lesson else "ready"
        last = (
            self.lesson["turns"][-1] if self.lesson and self.lesson["turns"] else None
        )
        text = last["body"] if last else s["question"]
        if last and last["actor"] == tutor.GUIDE:
            text = (
                text.replace("$", "")
                .replace(r"\to ", " → ")
                .replace(r"\le ", " ≤ ")
                .replace(r"\ge ", " ≥ ")
            )
        return "\n".join(
            [
                title,
                doc,
                "",
                f"Tutor · {phase}",
                f"↵ {label}   D Discuss   R Transcript",
                "",
                text,
                "",
                f"Objections {self.status['objections']}   ·   {self.status['understanding']}",
                "Y/N Grade    B Return",
                "P Readiness   M Manifest",
                "H Human approval   S Local package",
            ]
        )

    def rows(self, tab, width, height):
        if height <= 0:
            return []
        lines = []
        for paragraph in clean(self.body(tab)).splitlines():
            lines.extend(
                textwrap.wrap(paragraph, width=max(1, width), replace_whitespace=False)
                or [""]
            )
        self.scroll = min(self.scroll, max(0, len(lines) - height))
        return lines[self.scroll : self.scroll + height]


def _read(path):
    from .backend.synth_econ_project import _bounded_file

    return _bounded_file(path)
