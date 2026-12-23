"""List every file a recorded trial kept, so an import can account for each one."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

__all__ = [
    "PASS_PREFIX",
    "TRIAL_FILES_SCHEMA",
    "TrialFile",
    "TrialFiles",
    "TrialRefusal",
    "TrialRefusedError",
    "TrialSpan",
    "scan_trial",
]

TRIAL_FILES_SCHEMA = "econ-trace.trial-files/1"
PASS_PREFIX = "codex-pass-"
MAX_TRIAL_FILES = 20_000
MAX_TRIAL_FILE_BYTES = 256 * 1024 * 1024
MAX_TRIAL_DEPTH = 32


class TrialRefusal(StrEnum):
    NO_RECORDED_CALL = "no_recorded_call"
    RUNNER_LOG_NOT_SUPPORTED = "runner_log_not_supported"
    TOO_MANY_FILES = "trial_too_many_files"
    TOO_DEEP = "trial_too_deep"
    UNREADABLE_FOLDER = "trial_folder_unreadable"


class TrialRefusedError(ValueError):
    def __init__(self, code: TrialRefusal, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class SkippedFile(StrEnum):
    LINK = "a link"
    NOT_REGULAR = "not a regular file"
    TOO_LARGE = "over the size limit"


@dataclass(frozen=True, slots=True)
class TrialFile:
    path: Path
    name: str

    @property
    def is_draft(self) -> bool:
        """A draft or final text that a later run can inherit by digest."""
        folder, _, leaf = self.name.rpartition("/")
        if folder != "agent":
            return False
        return leaf == "research.md" or leaf.startswith(("draft-", "checkpoint-"))


@dataclass(frozen=True, slots=True)
class TrialFiles:
    files: tuple[TrialFile, ...]
    skipped: tuple[tuple[str, SkippedFile], ...]

    @property
    def drafts(self) -> tuple[TrialFile, ...]:
        """Drafts in file order, with the final text last."""
        drafts = [item for item in self.files if item.is_draft]
        return tuple(sorted(drafts, key=lambda item: item.name == "agent/research.md"))


def _folder_failed(error: OSError) -> None:
    raise TrialRefusedError(TrialRefusal.UNREADABLE_FOLDER, type(error).__name__) from error


def scan_trial(root: Path) -> TrialFiles:
    """Walk the trial without following links. A file left out is named with the reason."""
    files: list[TrialFile] = []
    skipped: list[tuple[str, SkippedFile]] = []
    for folder, folders, names in os.walk(root, onerror=_folder_failed, followlinks=False):
        base = Path(folder)
        if len(base.relative_to(root).parts) > MAX_TRIAL_DEPTH:
            raise TrialRefusedError(TrialRefusal.TOO_DEEP, f"over {MAX_TRIAL_DEPTH} folders deep")
        folders.sort()
        links = [name for name in folders if (base / name).is_symlink()]
        for name in sorted([*names, *links]):
            path = base / name
            label = path.relative_to(root).as_posix()
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                skipped.append((label, SkippedFile.LINK))
            elif not stat.S_ISREG(info.st_mode):
                skipped.append((label, SkippedFile.NOT_REGULAR))
            elif info.st_size > MAX_TRIAL_FILE_BYTES:
                skipped.append((label, SkippedFile.TOO_LARGE))
            else:
                files.append(TrialFile(path, label))
            if len(files) + len(skipped) > MAX_TRIAL_FILES:
                raise TrialRefusedError(TrialRefusal.TOO_MANY_FILES, f"over {MAX_TRIAL_FILES}")
    return TrialFiles(tuple(files), tuple(skipped))


@dataclass(frozen=True, slots=True)
class TrialSpan:
    """The solver's own start and end, from Harbor's ``result.json``."""

    started_at: str
    ended_at: str

    @classmethod
    def from_result(cls, result: object) -> TrialSpan | None:
        span = result.get("agent_execution") if isinstance(result, Mapping) else None
        if not isinstance(span, Mapping):
            return None
        started, ended = span.get("started_at"), span.get("finished_at")
        if type(started) is not str or type(ended) is not str:
            return None
        try:
            datetime.fromisoformat(started), datetime.fromisoformat(ended)
        except ValueError:
            return None
        return cls(started, ended)

    @property
    def wall_seconds(self) -> float:
        span = datetime.fromisoformat(self.ended_at) - datetime.fromisoformat(self.started_at)
        return span.total_seconds()
