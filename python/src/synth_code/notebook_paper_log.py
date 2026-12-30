"""Read what a TeX run wrote: its transcript, and the source names in its SyncTeX map.

The transcript is untrusted output: a paper can print any text. A finding is kept only when
its file is one of the build's own inputs, and every message is cut to one bounded line.
"""

from __future__ import annotations

import gzip
import os
import posixpath
import re
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from .limits import LIMITS
from .notebook_limited import cut_lines, cut_text
from .notebook_paper import PaperError

__all__ = [
    "TRANSCRIPT_ENVIRONMENT",
    "Transcript",
    "TranscriptFinding",
    "missing_inputs",
    "read_transcript",
    "recorded_source",
    "source_names",
]

# TeX breaks transcript lines at 79 characters by default, inside words and file names.
TRANSCRIPT_ENVIRONMENT: Mapping[str, str] = {
    "max_print_line": "4096",
    "error_line": "254",
    "half_error_line": "238",
}

_MAX_DIAGNOSTICS = LIMITS.notebook_paper_log_max_diagnostics
_MAX_MESSAGE = LIMITS.notebook_paper_log_max_message
_MAX_MAP = LIMITS.notebook_paper_log_max_map
_MAX_MAP_LINE = LIMITS.notebook_paper_log_map_line_bytes_max
_MAP_INPUT = re.compile(rb"^Input:\d+:(.+)$")
_LOCATED = re.compile(r"^(?:\./)?([^\s:][^:]*\.(?:tex|sty|cls|bib)):(\d{1,8}):\s*(.*)")
_REPORTED = re.compile(r"\.(?:tex|sty|cls|bib):\d+:|^!|Warning:|Error")
_ABSENT = re.compile(r"^! LaTeX Error: File [`']([^'`]{1,240})' not found")
_LAST_COMMAND = re.compile(r"(\\(?:[A-Za-z@]+|[^A-Za-z\s]))\s*$")
_UNDEFINED = "Undefined control sequence."
# Lines TeX prints after the real error of a -halt-on-error run. They name no cause.
_CONSEQUENCES = ("Emergency stop.", "==> Fatal error occurred")


@dataclass(frozen=True, slots=True)
class TranscriptFinding:
    """One error at a line of a file the build was given."""

    path: str
    line: int
    message: str

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "line": self.line, "message": self.message}


@dataclass(frozen=True, slots=True)
class Transcript:
    diagnostics: tuple[str, ...]
    findings: tuple[TranscriptFinding, ...]


def source_names(inputs: Collection[str]) -> dict[str, str]:
    """Project paths by composed name. TeX and SyncTeX print the name they were asked for; the
    disk may hold the same name decomposed."""
    return {unicodedata.normalize("NFC", path): path for path in inputs}


def _undefined_command(lines: list[str], index: int) -> str:
    # TeX breaks its context display right after the token it could not expand.
    for context in lines[index + 1 : index + 3]:
        if command := _LAST_COMMAND.search(context):
            return f"Undefined command {command[1]}"
    return "Undefined command"


def read_transcript(text: str, inputs: Collection[str], root: str = "main.tex") -> Transcript:
    """Diagnostics as printed, and one finding for each real error of a project file. TeX names
    files from the folder of `root`, where it runs."""
    folder = posixpath.dirname(root)
    names = source_names(inputs)
    lines = text.splitlines()
    diagnostics: dict[str, None] = {}
    findings: list[TranscriptFinding] = []
    absent: str | None = None
    for index, line in enumerate(lines):
        if not _REPORTED.search(line):
            continue
        diagnostics.setdefault(cut_text(line, LIMITS.notebook_paper_diagnostic_chars))
        if missing := _ABSENT.match(line):
            absent = missing[1]
        located = _LOCATED.match(line)
        if located is None:
            continue
        path = names.get(unicodedata.normalize("NFC", posixpath.normpath(posixpath.join(folder, located[1]))))
        if path is None:
            continue
        message = located[3].strip()
        if message.startswith(_CONSEQUENCES):
            # LaTeX reports an absent package without a line; TeX then stops at the line after it.
            if absent is None:
                continue
            message, absent = f"File {absent} not found", None
        elif message == _UNDEFINED:
            message = _undefined_command(lines, index)
        finding = TranscriptFinding(path, int(located[2]), cut_text(message, _MAX_MESSAGE))
        if finding not in findings:
            findings.append(finding)
    return Transcript(tuple(cut_lines(list(diagnostics), _MAX_DIAGNOSTICS)), tuple(findings))


def missing_inputs(references: Collection[Mapping[str, object]]) -> tuple[TranscriptFinding, ...]:
    """Findings for literal dependencies that no project file satisfies."""
    return tuple(
        TranscriptFinding(
            str(reference["source"]),
            int(str(reference["line"])),
            cut_text(f"File {reference['target']} not found", _MAX_MESSAGE),
        )
        for reference in references
    )


def recorded_source(sync: Path, stage: Path, path: str) -> str | None:
    """The name SyncTeX recorded for a project file, or None when the paper never read it.

    SyncTeX compares names byte by byte, so a decomposed name on disk never matches the
    composed name in the source that included it.
    """
    wanted = unicodedata.normalize("NFC", path)
    read, folder = 0, sync.parent
    with gzip.open(sync, "rb") as stream:
        while True:
            raw = stream.readline(min(_MAX_MAP_LINE, _MAX_MAP - read) + 1)
            if not raw:
                break
            read += len(raw)
            if read > _MAX_MAP or len(raw) > _MAX_MAP_LINE:
                raise PaperError("SyncTeX map limit")
            if (entry := _MAP_INPUT.match(raw)) is None:
                continue
            name = entry[1].decode("utf-8", errors="replace")
            source = Path(os.path.normpath(folder / name))
            if not source.is_relative_to(stage):
                continue
            if unicodedata.normalize("NFC", str(source.relative_to(stage))) == wanted:
                return name
    return None
