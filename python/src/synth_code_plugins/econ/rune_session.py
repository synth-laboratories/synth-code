"""Synth Code storage and request validation for the ported Rune tutor."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import dataclass
from fcntl import LOCK_EX, flock
from pathlib import Path
from uuid import uuid4

from . import rune_coach, rune_engine
from .backend.synth_econ_project import ID, EconError, digest, encode, private_write

__all__ = ["Lesson", "Session", "lessons"]

_LIMIT = 2 * 1024 * 1024
_MAX_TURNS = 100
_MAX_INPUT = 4000
_ASSETS = Path(__file__).with_name("rune_assets")


@dataclass(frozen=True, slots=True)
class Lesson:
    id: str
    title: str
    date: str
    question: str
    source: str
    solution: str
    reference: str


def lessons() -> dict[str, Lesson]:
    rows = json.loads((_ASSETS / "puzzles.json").read_bytes())
    catalog = {row["id"]: Lesson(**row) for row in rows}
    if len(catalog) != len(rows):
        raise EconError("Duplicate Rune lesson ID")
    return catalog


class Session:
    def __init__(self, root: Path, lesson: Lesson, participant: str):
        if not ID.fullmatch(participant):
            raise EconError("Invalid tutor participant")
        self.lesson = lesson
        self.root = root / lesson.id / participant
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / "current.json"
        self.lock = self.root / ".lock"
        self.basis = digest(
            encode([lesson.id, lesson.question, lesson.reference, lesson.source])
        )

    def fresh(self):
        return {
            "schema": "synth.rune.lesson.v1",
            "key": self.lesson.id,
            "basis": self.basis,
            "session": uuid4().hex,
            "version": "initial",
            "messages": [],
            "revisions": [],
            "mastery": "study",
            "pending": None,
        }

    def read(self):
        if not self.path.exists():
            return self.fresh()
        if self.path.is_symlink() or self.path.stat().st_size > _LIMIT:
            raise EconError("Rune session must be a bounded local file")
        state = json.loads(self.path.read_bytes())
        if state["schema"] != "synth.rune.lesson.v1" or state["basis"] != self.basis:
            raise EconError("Rune session belongs to another lesson revision")
        return state

    def _save(self, previous, state):
        with self.lock.open("ab") as lock:
            flock(lock, LOCK_EX)
            if self.read()["version"] != previous:
                raise EconError("Rune session changed. Reload before writing.")
            state["version"] = uuid4().hex
            data = encode(state)
            if len(data) > _LIMIT:
                raise EconError("Rune session exceeds 2 MiB")
            folder = self.root / state["session"]
            folder.mkdir(mode=0o700, exist_ok=True)
            private_write(folder / (state["version"] + ".json"), data)
            private_write(self.path, data)
        return state

    def document(self, state, version=None):
        original = self.lesson.question
        revised = state["revisions"]
        if version is None:
            version = len(revised)
        if version < 0 or version > len(revised):
            raise EconError("Unknown Rune draft version")
        for item in revised[:version]:
            if original.count(item["before"]) != 1:
                raise EconError("Rune draft history does not apply cleanly")
            original = original.replace(item["before"], item["after"], 1)
            if digest(original.encode()) != item["id"]:
                raise EconError("Rune draft digest mismatch")
        return original

    @staticmethod
    def propose_revision(document, edit):
        keys = ("before", "after", "description")
        if not isinstance(edit, dict) or any(
            not isinstance(edit.get(k), str) or not edit[k].strip() for k in keys
        ):
            raise EconError("Rune requires one exact text replacement")
        before, after, description = (edit[k] for k in keys)
        if before == after or len(after) > _MAX_INPUT or document.count(before) != 1:
            raise EconError("Rune replacement is unchanged, too large, or ambiguous")
        revised = document.replace(before, after, 1)
        if len(revised) > 24000:
            raise EconError("Rune draft exceeds the text limit")
        return {
            "id": digest(revised.encode()),
            "page": 1,
            "pages": 1,
            "description": description[:500],
            "before": before,
            "after": after,
        }

    def start_over(self, expected):
        return self._save(expected, self.fresh())

    def return_to_paper(self, expected):
        state = self.read()
        if state["version"] != expected or not state["pending"]:
            raise EconError("No current recall exercise")
        state["pending"] = None
        return self._save(expected, state)

    def turn(self, expected, action, text="", flag=None, *, ask=None):
        previous = self.read()
        if previous["version"] != expected:
            raise EconError("Rune session changed. Reload before writing.")
        if len(previous["messages"]) >= _MAX_TURNS:
            raise EconError("Rune session has 100 turns. Start a new session.")
        if type(text) is not str or len(text) > _MAX_INPUT:
            raise EconError("Rune answer exceeds 4,000 characters")
        text = text.strip()
        state = deepcopy(previous)
        pending = state["pending"]
        mode = action
        if action == "Opening":
            if state["messages"]:
                raise EconError("This walkthrough is already open")
            mode = "Discuss"
        elif action == "Answer":
            if not pending or not text:
                raise EconError("No active Rune exercise")
            mode = "Recall" if pending == "Counterfactual" else "Discuss"
        elif action == "Command":
            if pending:
                raise EconError("Complete or leave the current exercise")
            if text not in ("Test me", "Teach-back", "Counterfactual", "show progress"):
                raise EconError("Unknown Rune tutor command")
            if (
                text == "Counterfactual"
                and rune_engine.phase(state) == "mastered"
                and ask is not None
            ):
                state["mastery"] = "counterfactual"
            if (
                text == "Counterfactual"
                and rune_engine.phase(state) != "counterfactual"
            ):
                raise EconError("A sound, complete teach-back is required")
        elif action in ("Discuss", "Revise", "Feedback"):
            if pending or not text or (action == "Feedback") != (flag is not None):
                raise EconError("Invalid Rune discussion, revision, or feedback")
        else:
            raise EconError("Unknown Rune tutor action")
        if ask is None:

            def ask(payload):
                return rune_coach.ask(payload, self.root, puzzle=True)

        rune_engine.exchange(
            state,
            text,
            1,
            flag,
            mode,
            document=self.document(state),
            references={
                "Puzzle statement": self.lesson.source,
                "Published solution": self.lesson.solution,
                "Puzzle mathematics": self.lesson.reference,
            },
            ask=ask,
            revise=self.propose_revision,
        )
        if action == "Command" and text != "show progress":
            state["pending"] = text
        if action == "Answer":
            state["pending"] = None
        if len(state["revisions"]) != len(previous["revisions"]):
            state["mastery"] = "study"
            state["skill_start"] = len(state["messages"])
        return self._save(expected, state)
