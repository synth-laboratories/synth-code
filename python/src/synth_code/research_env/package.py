"""One research environment in one file: a workflow, its recorded trials and its notes, each named by digest.

The lock also holds the result of replaying the recorded trials, so a copy is the same
environment only when it gives the same result again.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from importlib import metadata
from pathlib import Path

from synth_code.research_runs.definition import Workflow, decode_workflow
from synth_code.research_runs.errors import ResearchCode, ResearchRefused, Stage
from synth_code.research_runs.fields import DIGEST, Fields, digest, load_json
from synth_code.research_runs.journal import MemoryJournal
from synth_code.research_runs.runner import ResearchRun
from synth_code.research_runs.trials import RecordedTrials

from .scrub import ScrubError, verify_export_clean

__all__ = (
    "LOCK", "MAX_PACKAGE_BYTES", "Compute", "Environment", "Requirement", "check_requirements", "environment_from_files",
    "locked_environment", "pack_folder", "read_package", "replay_digest", "write_package",
)

SCHEMA = "synth.research-environment.v1"
LOCK_SCHEMA = "synth.research-environment-lock.v1"
MANIFEST, LOCK = "environment.toml", "environment.lock"
MAX_PACKAGE_BYTES = 8 * 1024 * 1024
_MAX_FILES, _MAX_FILE_BYTES = 32, 1024 * 1024
_PATH = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}(?:\.[a-z0-9]{1,8})?")
_VERSION = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class Compute(StrEnum):
    """What the environment may ask for. Recorded trials need nothing."""

    NONE = "none"
    ON_REQUEST = "on request"


@dataclass(frozen=True, slots=True)
class Requirement:
    name: str
    version: str


@dataclass(frozen=True, slots=True)
class Environment:
    name: str
    version: str
    title: str
    compute: Compute
    requires: tuple[Requirement, ...]
    workflow: Workflow
    files: Mapping[str, bytes]
    result: str

    @property
    def digest(self) -> str:
        return digest({"files": _digests(self.files), "result": self.result})

    @property
    def trials(self) -> RecordedTrials:
        return _trials(self.workflow, self.files)

    @property
    def lock(self) -> bytes:
        body = {"schema": LOCK_SCHEMA, "files": _digests(self.files), "result": self.result, "digest": self.digest}
        return json.dumps(body, indent=1, sort_keys=True).encode() + b"\n"

    def asks(self) -> tuple[str, ...]:
        """What the person who opens it is asked to allow. No answer travels with the file."""
        compute = () if self.compute is Compute.NONE else (
            f"Run trials on request, up to ${self.workflow.limits.spend_microusd / 1_000_000:.2f}",)
        return ("Read its own files", *compute, "No network")


def _refuse(code: ResearchCode, detail: str, stage: Stage = Stage.OPEN) -> ResearchRefused:
    return ResearchRefused(code, stage, detail)


def _digests(files: Mapping[str, bytes]) -> dict[str, str]:
    return {name: sha256(raw).hexdigest() for name, raw in sorted(files.items())}


def _trials(workflow: Workflow, files: Mapping[str, bytes]) -> RecordedTrials:
    if workflow.dataset is None or workflow.dataset_sha256 is None or workflow.dataset not in files:
        raise _refuse(ResearchCode.ENVIRONMENT_MISSING, "the environment has no recorded trials")
    return RecordedTrials(files[workflow.dataset], workflow.dataset_sha256, workflow.cohort)


def replay_digest(workflow: Workflow, trials: RecordedTrials) -> str:
    """Replay the recorded trials and name the result: the comparison, every score and the decision."""
    run = ResearchRun(MemoryJournal("replay", "replay", lambda _seq: "2000-01-01T00:00:00Z"))
    run.open(workflow, trials)
    state = run.advance(trials)
    decision = state.decision_of(state.decide_step)
    scores = [found.wire() for step in workflow.steps if step.metric is not None
              and (found := state.score_of(step)) is not None]
    return digest({"cohort": workflow.cohort.digest, "scores": scores,
                   "decision": None if decision is None else decision.wire()})


def _requirement(raw: object, where: str) -> Requirement:
    fields = Fields(raw, where)
    found = Requirement(fields.match("name", _PACKAGE, "a package name"),
                        fields.match("version", _VERSION, "an exact version"))
    fields.done()
    return found


def _file_name(raw: object, where: str) -> str:
    return Fields({"path": raw}, where).match("path", _PATH, "a plain file name")


def _manifest(raw: bytes) -> tuple[Fields, tuple[str, ...]]:
    import tomllib

    try:
        table = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as error:
        raise _refuse(ResearchCode.NOT_TOML, f"{MANIFEST}: {error}", Stage.DECODE) from error
    fields = Fields(table, "environment")
    if fields.value("schema") != SCHEMA:
        raise _refuse(ResearchCode.VERSION_UNKNOWN, f"environment.schema is not {SCHEMA}", Stage.DECODE)
    names = fields.rows("files", _file_name, low=1, high=_MAX_FILES - 1)
    if len(set(names)) != len(names) or {MANIFEST, LOCK} & set(names):
        raise _refuse(ResearchCode.NAME_REPEATED, "a file of the environment is named twice", Stage.DECODE)
    return fields, names


def environment_from_files(files: Mapping[str, bytes], *, expected_result: str | None) -> Environment:
    """Check a whole environment. With `expected_result` it must also give that result again."""
    if MANIFEST not in files:
        raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"there is no {MANIFEST}")
    fields, names = _manifest(files[MANIFEST])
    if missing := ({MANIFEST, *names} ^ set(files)):
        raise _refuse(ResearchCode.ENVIRONMENT_CHANGED, f"{min(missing)} is not in both the folder and {MANIFEST}")
    name, version = fields.name("name"), fields.match("version", _VERSION, "a version like 1.0.0")
    title, compute = fields.text("title", most=80), fields.choice("compute", Compute)
    requires = fields.rows("requires", _requirement, low=0, high=32)
    path = fields.match("workflow", _PATH, "a plain file name")
    fields.done()
    if path not in files:
        raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"there is no {path}")
    workflow = decode_workflow(files[path])
    result = replay_digest(workflow, _trials(workflow, files))
    if expected_result is not None and result != expected_result:
        raise _refuse(ResearchCode.ENVIRONMENT_IDENTITY, "the recorded trials do not give the recorded result again")
    return Environment(name, version, title, compute, requires, workflow, dict(files), result)


def check_requirements(found: Environment) -> None:
    for item in found.requires:
        try:
            installed = metadata.version(item.name)
        except metadata.PackageNotFoundError as error:
            raise _refuse(ResearchCode.DEPENDENCY_MISSING, f"{item.name} {item.version} is not installed") from error
        if installed != item.version:
            raise _refuse(ResearchCode.DEPENDENCY_VERSION,
                          f"{item.name} {item.version} is needed and {installed} is installed")


def pack_folder(folder: Path) -> Environment:
    """Read exactly the files the manifest names. Everything else in the folder stays where it is."""
    def read(name: str) -> bytes:
        path = folder / name
        if not path.exists(follow_symlinks=False):
            raise _refuse(ResearchCode.FILE_UNREADABLE, f"{folder.name or folder} has no {name}", Stage.PACK)
        if path.is_symlink() or not path.is_file():
            raise _refuse(ResearchCode.ENVIRONMENT_PATH, f"{name} is not a plain file", Stage.PACK)
        with path.open("rb") as stream:
            raw = stream.read(_MAX_FILE_BYTES + 1)
        if len(raw) > _MAX_FILE_BYTES:
            raise _refuse(ResearchCode.FILE_TOO_LARGE, f"{name} is over {_MAX_FILE_BYTES} bytes", Stage.PACK)
        return raw

    manifest = read(MANIFEST)
    files = {MANIFEST: manifest, **{name: read(name) for name in _manifest(manifest)[1]}}
    try:
        verify_export_clean(files)
    except ScrubError as leak:
        found = leak.findings[0]
        raise _refuse(ResearchCode.ENVIRONMENT_LEAK, f"{found.location} holds private data ({found.rule_id})",
                      Stage.PACK) from leak
    return environment_from_files(files, expected_result=None)


def write_package(found: Environment) -> bytes:
    """The same environment is always the same bytes."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for name, raw in sorted({**found.files, LOCK: found.lock}.items()):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o600 << 16
            archive.writestr(entry, raw)
    return out.getvalue()


def _archive_files(raw: bytes) -> dict[str, bytes]:
    if len(raw) > MAX_PACKAGE_BYTES:
        raise _refuse(ResearchCode.FILE_TOO_LARGE, f"the environment is over {MAX_PACKAGE_BYTES} bytes", Stage.DECODE)
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_FILES:
                raise _refuse(ResearchCode.LIMIT_EXCEEDED, f"the environment has over {_MAX_FILES} files", Stage.DECODE)
            for entry in entries:
                if _PATH.fullmatch(entry.filename) is None or entry.external_attr >> 16 & 0o170000 not in (0, 0o100000):
                    raise _refuse(ResearchCode.ENVIRONMENT_PATH, "an entry is not a plain file name", Stage.DECODE)
                if entry.filename in files:
                    raise _refuse(ResearchCode.NAME_REPEATED, f"{entry.filename} appears twice", Stage.DECODE)
                with archive.open(entry) as stream:
                    body = stream.read(_MAX_FILE_BYTES + 1)
                if len(body) > _MAX_FILE_BYTES:
                    raise _refuse(ResearchCode.FILE_TOO_LARGE, f"{entry.filename} is over {_MAX_FILE_BYTES} bytes",
                                  Stage.DECODE)
                files[entry.filename] = body
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as error:
        raise _refuse(ResearchCode.FILE_UNREADABLE, f"this is not an environment file: {error}", Stage.DECODE) from error
    return files


def locked_environment(files: Mapping[str, bytes]) -> Environment:
    """Check every byte against the lock before any of it is used."""
    held = dict(files)
    if LOCK not in held:
        raise _refuse(ResearchCode.ENVIRONMENT_MISSING, f"there is no {LOCK}")
    lock = Fields(load_json(held.pop(LOCK), LOCK), "lock")
    if lock.value("schema") != LOCK_SCHEMA:
        raise _refuse(ResearchCode.VERSION_UNKNOWN, f"lock.schema is not {LOCK_SCHEMA}", Stage.DECODE)
    stated, result, whole = lock.value("files"), lock.digest("result"), lock.digest("digest")
    lock.done()
    actual = _digests(held)
    if not isinstance(stated, dict) or any(type(item) is not str or DIGEST.fullmatch(item) is None
                                           for item in stated.values()):
        raise _refuse(ResearchCode.FIELD_INVALID, "lock.files is not a table of digests", Stage.DECODE)
    if changed := sorted(name for name in stated.keys() | actual.keys() if stated.get(name) != actual.get(name)):
        raise _refuse(ResearchCode.ENVIRONMENT_CHANGED, f"{changed[0]} is not the file that was locked")
    if whole != digest({"files": actual, "result": result}):
        raise _refuse(ResearchCode.ENVIRONMENT_CHANGED, "the lock does not match its own digest")
    return environment_from_files(held, expected_result=result)


def read_package(raw: bytes) -> Environment:
    return locked_environment(_archive_files(raw))
