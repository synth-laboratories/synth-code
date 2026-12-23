"""Private, revision-bound Synth Econ projects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from fcntl import LOCK_EX, flock
from pathlib import Path

__all__ = [
    "RETIRED_VERIFIERS",
    "STAGES",
    "EconError",
    "Project",
    "Role",
    "digest",
    "encode",
    "private_write",
]

SCHEMA = "synth.econ.project.v1"
MAX_ARTIFACT = 16 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)
SHA = re.compile(r"[a-f0-9]{64}", re.ASCII)
# Compared proof text without running Lean. Its receipts establish nothing.
RETIRED_VERIFIERS = frozenset({"sandboxed-comparator"})
STAGES = ("Setting", "Problem description", "Cruxes", "Solution sketch", "Solution details")

# File roles are independent of filenames supplied by the operator.
ARTIFACTS = frozenset(
    {
        "figure",
        "source",
        "novelty",
        "argument",
        "model",
        "target",
        "compiler",
        "environment",
        "solution",
        "explanation",
        "manuscript",
        "witness",
        "attribution",
        "submission",
    }
)
AUDITS = {
    "statement": (("source", "argument", "model", "target"), ()),
    "compile": (("solution", "compiler"), ()),
    "replay": (("model", "target", "solution", "environment"), ("statement",)),
    "economic": (("source", "argument", "model", "target", "witness"), ("statement",)),
    "mathematical": (("argument", "model", "target", "solution"), ("replay",)),
    "didactic": (("explanation", "manuscript", "witness", "figure"), ("economic", "mathematical")),
    "publication": (
        ("attribution", "novelty", "source"),
        ("economic", "mathematical", "didactic"),
    ),
}
LESSON_ROLES = (
    "figure",
    "source",
    "argument",
    "model",
    "target",
    "solution",
    "explanation",
    "manuscript",
    "witness",
)


class EconError(ValueError):
    """A project input or evidence precondition failed."""


class Role(StrEnum):
    HUMAN = "human"
    AGENT = "agent"
    EXECUTOR = "executor"


def encode(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def private_write(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        name = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            name.replace(path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            name.unlink(missing_ok=True)


def _identity(value: str, label: str) -> None:
    if not isinstance(value, str) or ID.fullmatch(value) is None:
        raise EconError(f"Invalid {label}: use 1–64 letters, digits, underscores or hyphens")


def _text(value: str, label: str, maximum: int = 12000) -> None:
    if type(value) is not str or not value.strip() or len(value) > maximum:
        raise EconError(f"{label} must contain 1–{maximum} characters")


def _bounded_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise EconError(f"Expected a regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_ARTIFACT + 1)
    if not 0 < len(data) <= MAX_ARTIFACT:
        raise EconError("Artifact is empty or exceeds 16 MiB")
    return data


class Project:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.statefile = self.root / "project.json"
        self.blobs = self.root / "blobs"

    @classmethod
    def create(
        cls,
        root: Path,
        key: str,
        question: str,
        author: str,
        *,
        origin: Mapping[str, str] | None = None,
    ) -> Project:
        """``origin`` names the public package an investigation started from."""
        _identity(key, "project ID")
        _identity(author, "author ID")
        _text(question, "Question", 512)
        project = cls(root)
        try:
            project.root.mkdir(mode=0o700)
        except FileExistsError as error:
            raise EconError(f"{project.root} is there already. Name a new folder") from error
        except FileNotFoundError as error:
            raise EconError(f"The folder {project.root.parent} is missing. Create it first") from error
        project.blobs.mkdir(mode=0o700)
        private_write(
            project.statefile,
            encode(
                {
                    "schema": SCHEMA,
                    "id": key,
                    "question": question,
                    "author": author,
                    "revision": 0,
                    "artifacts": {},
                    "revisions": [],
                    "receipts": [],
                    "checkpoints": [],
                    "objections": [],
                    "lessons": [],
                    "timed_credit": None,
                    **({"origin": dict(origin)} if origin is not None else {}),
                }
            ),
        )
        return project

    def read(self) -> dict:
        if not self.statefile.exists():
            raise EconError(f"No Econ project in {self.root}. Start one with synth-econ bring")
        state = json.loads(_bounded_file(self.statefile))
        if state.get("schema") != SCHEMA:
            raise EconError("Unsupported private project schema")
        return state

    @contextmanager
    def edit(self, expected: int | None = None):
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            flock(lock, LOCK_EX)
            state = self.read()
            if expected is not None and state["revision"] != expected:
                raise EconError(f"The project changed: it is at revision {state['revision']}, not {expected}. Read it again: synth-econ resume")
            yield state
            state["revision"] += 1
            updated = encode(state)
            if len(updated) > MAX_ARTIFACT:
                raise EconError("Project history exceeds 16 MiB")
            private_write(self.statefile, updated)

    def content(self, sha: str) -> bytes:
        if not SHA.fullmatch(sha):
            raise EconError("Invalid artifact digest")
        data = _bounded_file(self.blobs / sha)
        if digest(data) != sha:
            raise EconError(f"Artifact digest mismatch: {sha}")
        return data

    def put(self, role: str, path: Path, actor: str, *, expected: int | None = None) -> str:
        return self.put_bytes(role, _bounded_file(path), actor, expected=expected)

    def put_bytes(self, role: str, data: bytes, actor: str, *, expected: int | None = None) -> str:
        if role not in ARTIFACTS or not 0 < len(data) <= MAX_ARTIFACT:
            raise EconError("Unknown artifact role or invalid size")
        _identity(actor, "contributor ID")
        if role == "figure":
            from ..figures import calculate

            calculate(json.loads(data))
        if role == "witness":
            from .synth_econ_witness import QueueWitness

            QueueWitness.parse(json.loads(data))
        sha = digest(data)
        with self.edit(expected) as state:
            blob = self.blobs / sha
            if not blob.exists():
                private_write(blob, data)
            if self.content(sha) != data:
                raise EconError("Existing blob differs from proposed content")
            if state["artifacts"].get(role, {}).get("sha256") != sha:
                item = {"sha256": sha, "actor": actor, "at": now(), "revision": state["revision"]}
                state["artifacts"][role] = item
                state["revisions"].append({"role": role, **item})
        return sha

    def checkpoint(self, verdict: str, note: str, actor: str, *, expected: int) -> None:
        _identity(actor, "contributor ID")
        _text(note, "Checkpoint")
        if verdict not in {"open", "partial", "proof", "disproof", "failed"}:
            raise EconError("Unknown research verdict")
        with self.edit(expected) as state:
            state["checkpoints"].append(
                {
                    "verdict": verdict,
                    "note": note,
                    "actor": actor,
                    "at": now(),
                    "inputs": self._files(state, ("source", "novelty", "argument")),
                }
            )

    @staticmethod
    def _files(state: dict, roles: tuple[str, ...]) -> dict:
        return {
            key: state["artifacts"][key]["sha256"] for key in roles if key in state["artifacts"]
        }

    @staticmethod
    def _revisions(state: dict, roles: tuple[str, ...]) -> dict:
        return {
            key: state["artifacts"][key]["revision"] for key in roles if key in state["artifacts"]
        }

    @classmethod
    def _basis(cls, state: dict, gate: str, *, isolated=False) -> dict:
        roles, gates = AUDITS[gate]
        if gate == "compile" and isolated:
            roles = ("model", "environment", "solution")
        return {
            "files": cls._files(state, roles),
            "revisions": cls._revisions(state, roles),
            "reviews": {
                key: digest(encode(item)) if (item := cls.current(state, key)) else None
                for key in gates
            },
        }

    @classmethod
    def current(cls, state: dict, gate: str) -> dict | None:
        if gate == "publication" and any("resolution" not in item for item in state["objections"]):
            return None
        latest = next((item for item in reversed(state["receipts"]) if item["gate"] == gate), None)
        if latest is not None and latest["actor"] in RETIRED_VERIFIERS:
            return None
        if latest is None or latest["basis"] != cls._basis(
            state, gate, isolated=latest.get("isolated", False)
        ):
            return None
        if any(value is None for value in latest["basis"]["reviews"].values()):
            return None
        if latest["verdict"] == "accepted" and any(
            cls.current(state, key)["verdict"] != "accepted" for key in AUDITS[gate][1]
        ):
            return None
        return latest

    def review(
        self,
        gate: str,
        verdict: str,
        actor: str,
        role: Role,
        note: str,
        *,
        expected: int,
        evidence: bytes | None = None,
        release_digest: str | None = None,
        isolated: bool = False,
    ) -> None:
        if gate not in AUDITS or verdict not in {"accepted", "rejected"}:
            raise EconError("Unknown review or disposition")
        _identity(actor, "reviewer ID")
        _text(note, "Review")
        if gate in {"compile", "replay"} and (role != Role.EXECUTOR or evidence is None):
            raise EconError("Machine checks require an executor and verifier evidence")
        if gate == "publication" and (
            role != Role.HUMAN or release_digest is None or not SHA.fullmatch(release_digest)
        ):
            raise EconError("Publication requires a human and the exact release manifest digest")
        with self.edit(expected) as state:
            basis = self._basis(state, gate, isolated=isolated)
            if gate not in {"compile", "replay", "publication"}:
                contributors = {state["author"]} | {
                    item["actor"]
                    for item in state["revisions"]
                    if item["sha256"] in basis["files"].values()
                }
                if role == Role.EXECUTOR or actor in contributors:
                    raise EconError("Review requires an independent reader")
            roles, gates = AUDITS[gate]
            required = set(roles) - {"witness", "figure"}
            if isolated and gate == "compile":
                required = {"solution", "model", "environment"}
            if not required <= basis["files"].keys() or not all(
                (result := self.current(state, key)) and result["verdict"] == "accepted"
                for key in gates
            ):
                raise EconError(f"Missing files or accepted prerequisites for {gate}")
            if gate in {"economic", "mathematical"}:
                other = "mathematical" if gate == "economic" else "economic"
                if (prior := self.current(state, other)) and actor == prior["actor"]:
                    raise EconError("Economic and mathematical audits require distinct reviewers")
            attachments = None
            if evidence is not None:
                if not 0 < len(evidence) <= MAX_ARTIFACT:
                    raise EconError("Review evidence is empty or exceeds 16 MiB")
                attachments = digest(evidence)
                private_write(self.blobs / attachments, evidence)
            state["receipts"].append(
                {
                    "schema": "synth.econ.review.v1",
                    "gate": gate,
                    "verdict": verdict,
                    "actor": actor,
                    "role": role,
                    "note": note,
                    "basis": basis,
                    "evidence": attachments,
                    "release_digest": release_digest,
                    **({"isolated": True} if isolated else {}),
                    "at": now(),
                    "revision": state["revision"],
                }
            )

    def objection(self, actor: str, finding: str, affected: str, *, expected: int) -> None:
        _identity(actor, "reader ID")
        _text(finding, "Objection")
        with self.edit(expected) as state:
            if affected not in state["artifacts"]:
                raise EconError("Objection needs an existing artifact")
            state["objections"].append(
                {
                    "id": len(state["objections"]) + 1,
                    "actor": actor,
                    "finding": finding,
                    "affected": affected,
                    "sha256": state["artifacts"][affected]["sha256"],
                    "at": now(),
                }
            )

    def resolve_objection(self, number: int, actor: str, reason: str, *, expected: int) -> None:
        _identity(actor, "reader ID")
        _text(reason, "Resolution")
        with self.edit(expected) as state:
            item = next((entry for entry in state["objections"] if entry["id"] == number), None)
            if item is None or "resolution" in item or item["actor"] != actor:
                raise EconError("Only the original reader may close an open objection")
            current = state["artifacts"][item["affected"]]["sha256"]
            if current == item["sha256"]:
                raise EconError("Review the revised artifact before closing the objection")
            item["resolution"] = {"sha256": current, "reason": reason, "at": now()}

    def lesson(self, reader: str, *, expected: int, independent: bool = False) -> str:
        from uuid import uuid4

        _identity(reader, "reader ID")
        with self.edit(expected) as state:
            basis = self._files(state, LESSON_ROLES)
            if not {"manuscript", "explanation"} <= basis.keys():
                raise EconError("A lesson needs a manuscript and one-page explanation")
            lesson = uuid4().hex
            state["lessons"].append(
                {
                    "id": lesson,
                    "reader": reader,
                    "independent": independent,
                    "basis": basis,
                    "revisions": self._revisions(state, LESSON_ROLES),
                    "phase": "discussion",
                    "turns": [],
                    "confirmed": False,
                }
            )
        return lesson

    def lesson_turn(
        self, lesson_id: str, actor: str, action: str, body: str, *, expected: int
    ) -> None:
        _identity(actor, "participant ID")
        _text(body, "Lesson entry")
        with self.edit(expected) as state:
            lesson = next((item for item in state["lessons"] if item["id"] == lesson_id), None)
            if (
                lesson is None
                or lesson["basis"] != self._files(state, LESSON_ROLES)
                or lesson.get("revisions") != self._revisions(state, LESSON_ROLES)
            ):
                raise EconError("Lesson is missing or based on an earlier draft")
            is_reader = lesson["reader"] == actor
            phase = lesson["phase"]
            if lesson.get("independent"):
                teachers = {
                    turn["actor"]
                    for turn in lesson["turns"]
                    if turn["action"].startswith("stage-")
                    or turn["action"] in {"discuss", "challenge"}
                }
                graders = {
                    turn["actor"]
                    for turn in lesson["turns"]
                    if turn["action"] in {"pass", "reject"}
                }
                if action in {"pass", "reject"} and actor in teachers | {
                    state["author"],
                    lesson["reader"],
                }:
                    raise EconError("Grader must be independent of learner, author and guide")
                if action not in {"pass", "reject"} and actor in graders:
                    raise EconError("A grader cannot coach this lesson")
            if action == "challenge" and any(
                turn["action"] == "challenge" and turn["body"].strip() == body.strip()
                for turn in lesson["turns"]
            ):
                raise EconError("Set a fresh counterfactual for this attempt")
            lesson["phase"] = _lesson_transition(phase, action, is_reader, lesson["turns"])
            if action == "confirm":
                lesson["confirmed"] = True
            lesson["turns"].append({"actor": actor, "action": action, "body": body, "at": now()})

    def import_timed_credit(self, path: Path, actor: str, *, expected: int) -> None:
        _identity(actor, "benchmark operator ID")
        data = _bounded_file(path)
        receipt = json.loads(data)
        if (
            type(receipt) is not dict
            or receipt.keys()
            != {
                "schema",
                "project",
                "cohort",
                "attempt",
                "verdict",
                "submission_sha256",
                "grading_sha256",
            }
            or receipt["schema"] != "synth.econ.timed-credit.v1"
            or receipt["verdict"] not in {"pass", "fail", "timeout"}
            or not all(
                type(receipt[key]) is str and SHA.fullmatch(receipt[key])
                for key in ("submission_sha256", "grading_sha256")
            )
        ):
            raise EconError("Invalid timed benchmark receipt")
        _identity(receipt["cohort"], "cohort ID")
        _identity(receipt["attempt"], "attempt ID")
        with self.edit(expected) as state:
            if receipt["project"] != state["id"]:
                raise EconError("Benchmark receipt belongs to a different project")
            sha = digest(data)
            previous = state["timed_credit"]
            if previous is not None and previous["sha256"] != sha:
                raise EconError("Timed credit is immutable for this research project")
            if previous is None:
                private_write(self.blobs / sha, data)
                state["timed_credit"] = {
                    "sha256": sha,
                    "actor": actor,
                    "receipt": receipt,
                    "at": now(),
                }

    def status(self, state: dict | None = None) -> dict:
        if state is None:
            state = self.read()
        checks = {}
        for name in AUDITS:
            result = self.current(state, name)
            if result:
                checks[name] = result["verdict"]
            else:
                checks[name] = (
                    "stale"
                    if any(item["gate"] == name for item in state["receipts"])
                    else "pending"
                )
        candidates = [
            item
            for item in state["lessons"]
            if item["basis"] == self._files(state, LESSON_ROLES)
            and item.get("revisions") == self._revisions(state, LESSON_ROLES)
        ]
        return {
            "schema": "synth.econ.status.v1",
            "project": state["id"],
            "revision": state["revision"],
            "research": state["checkpoints"][-1]["verdict"] if state["checkpoints"] else "open",
            "checks": checks,
            "understanding": "confirmed"
            if any(x["confirmed"] for x in candidates)
            else "in progress"
            if candidates
            else "pending",
            "objections": sum("resolution" not in entry for entry in state["objections"]),
            "timed_credit": state["timed_credit"]["receipt"]["verdict"]
            if state["timed_credit"]
            else "unrecorded",
            "visibility": "private",
        }


def _lesson_transition(phase: str, action: str, reader: bool, turns: list) -> str:
    if action == "return" and reader:
        if phase in {"teach-back answer", "teach-back grading"}:
            return "discussion"
        if phase in {"counterfactual answer", "counterfactual grading"}:
            return "counterfactual required"
    if phase == "discussion" and action.startswith("stage-") and not reader:
        expected = sum(turn["action"].startswith("stage-") for turn in turns)
        if expected < len(STAGES) and action == f"stage-{expected + 1}":
            return phase
    if phase == "discussion" and action == "discuss":
        return phase
    if (
        phase == "discussion"
        and action == "recall"
        and reader
        and any(turn["action"] == "stage-5" for turn in turns)
    ):
        return "teach-back answer"
    if phase == "teach-back answer" and action == "teach-back" and reader:
        return "teach-back grading"
    if phase in {"teach-back grading", "counterfactual grading"} and not reader:
        if action == "pass":
            return "counterfactual required" if phase == "teach-back grading" else "confirmation"
        if action == "reject":
            return "discussion" if phase == "teach-back grading" else "counterfactual required"
    if phase == "counterfactual required" and action == "challenge" and not reader:
        return "counterfactual answer"
    if phase == "counterfactual answer" and action == "answer" and reader:
        return "counterfactual grading"
    if phase == "confirmation" and action == "confirm" and reader:
        return "confirmed"
    raise EconError(f"Action {action!r} is unavailable in {phase}")
