"""Turn the Local Index on: find the project's result file, show it, then read only that file.

`side-angel index-preview` and `index-enable` run as printed, with nothing to fill in. The preview
looks for run ledgers and research logs in the project, checks that the index can read one, and
keeps what it showed. `index-enable` turns on exactly that, and refuses when the file changed.
"""
from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..labels import refusal_words
from . import catalog
from .storage import Closed, Local

__all__ = [
    "Found",
    "IndexSetupRefusal",
    "IndexSetupRefused",
    "enable",
    "enable_shown",
    "find",
    "only",
    "preview",
    "terminal",
]

SHOWN = "index-shown"  # The last preview, kept beside the grant in this project's private state.
LEDGER_SUFFIXES = (".sqlite", ".sqlite3", ".db")
LOG_NAME = "research_log.jsonl"
FOLDERS_DEEP = 3
ENTRIES_MAX = 4000
FILES_MAX = 20
CODE_CHARACTERS = 12


class IndexSetupRefusal(StrEnum):
    NO_RESULTS_FILE = "index_no_results_file"
    SEVERAL_RESULTS_FILES = "index_several_results_files"
    NOT_PREVIEWED = "index_not_previewed"
    PREVIEW_CHANGED = "index_preview_changed"


class IndexSetupRefused(ValueError):
    """The index stays as it was. PATHS are the files a person can choose from."""

    def __init__(self, code: IndexSetupRefusal, paths: tuple[str, ...] = ()) -> None:
        super().__init__(code.value)
        self.code = code.value
        self.paths = paths


class Choice(Closed):
    """One result file by name; its kind and producer are read from it."""

    path: str


@dataclass(frozen=True, slots=True)
class Found:
    """Result files the index can read, and those it cannot with the reason."""

    sources: tuple[catalog.IndexSource, ...]
    unreadable: tuple[tuple[str, str], ...]


def _files(root: Path) -> Iterator[str]:
    """Paths of possible result files, nearest folders first. Hidden folders and links are skipped."""
    folders, seen = [root], 0
    for _ in range(FOLDERS_DEEP):
        deeper: list[Path] = []
        for folder in folders:
            with os.scandir(folder) as entries:
                for entry in sorted(entries, key=lambda item: item.name):
                    seen += 1
                    if seen > ENTRIES_MAX:
                        return
                    if entry.name.startswith(".") or entry.is_symlink():
                        continue
                    if entry.is_dir():
                        deeper.append(Path(entry.path))
                    elif entry.name == LOG_NAME or entry.name.endswith(LEDGER_SUFFIXES):
                        yield str(Path(entry.path).relative_to(root))
        folders = deeper


def _source(root: Path, path: str) -> catalog.IndexSource:
    if Path(path).name != LOG_NAME:
        return catalog.IndexSource(kind="ledger", path=path, roles=["owner"])
    return catalog.IndexSource(kind="research_log", path=path, producer=_producer(root / path), roles=["owner"])


def _producer(log: Path) -> str:
    """The run a research log names, else the folder it lies in, as `synth-code` writes them."""
    try:
        with log.open("rb") as lines:
            first = json.loads(lines.readline(131072) or b"{}")
    except (OSError, ValueError):
        return log.parent.name  # The index reads the file next and refuses it by its own code.
    named = first.get("run_id") if isinstance(first, dict) else None
    return named if isinstance(named, str) else log.parent.name


def _refusal_code(error: ValueError) -> str:
    from synth_code_plugins.hillclimb.local_index import IndexRefused

    return error.code if isinstance(error, IndexRefused) else "source_invalid"


def find(workspace: Path) -> Found:
    """Every result file near the top of WORKSPACE. Reads only."""
    root = workspace.resolve(strict=True)
    sources: list[catalog.IndexSource] = []
    unreadable: list[tuple[str, str]] = []
    for count, path in enumerate(_files(root)):
        if count == FILES_MAX:
            break
        source = _source(root, path)
        try:
            catalog.readable(root, source)
        except ValueError as error:
            code = _refusal_code(error)
            if code != "ledger_invalid":  # Another program's database is no result file.
                unreadable.append((path, code))
        else:
            sources.append(source)
    return Found(tuple(sources), tuple(unreadable))


def only(workspace: Path) -> catalog.IndexSource:
    """The one result file of WORKSPACE, or the reason there is no single one."""
    found = find(workspace)
    if len(found.sources) > 1:
        raise IndexSetupRefused(
            IndexSetupRefusal.SEVERAL_RESULTS_FILES, tuple(source.path for source in found.sources)
        )
    if found.sources:
        return found.sources[0]
    if found.unreadable:
        from synth_code_plugins.hillclimb.local_index import IndexRefused

        raise IndexRefused(found.unreadable[0][1])
    raise IndexSetupRefused(IndexSetupRefusal.NO_RESULTS_FILE)


def _asked(local: Local, args: Mapping[str, object]) -> catalog.IndexSource:
    if not args:
        return only(local.workspace)
    if args.keys() == {"path"}:
        return _source(local.workspace, Choice.model_validate(args).path)
    return catalog.IndexSource.model_validate(args)


def preview(local: Local, args: Mapping[str, object]) -> dict:
    """Show what the index would read, and keep that for `index-enable`."""
    source = _asked(local, args)
    shown = catalog.preview_index(local, source)
    with local.edit(SHOWN) as state:
        state.update(source=source.model_dump(), confirmation=shown["confirmation"])
    return shown


def enable_shown(local: Local, code: str | None = None) -> dict:
    """Turn on what the last preview showed; CODE is the start of its confirmation."""
    shown = local.get(SHOWN)
    if not shown:
        raise IndexSetupRefused(IndexSetupRefusal.NOT_PREVIEWED)
    confirmation = shown["confirmation"]
    if code is not None and (len(code) < CODE_CHARACTERS or not confirmation.startswith(code)):
        raise IndexSetupRefused(IndexSetupRefusal.PREVIEW_CHANGED)
    return catalog.enable_index(local, catalog.IndexSource.model_validate(shown["source"]), confirmation)


class Enable(Closed):
    source: catalog.IndexSource
    confirmation: str


def enable(local: Local, args: Mapping[str, object]) -> dict:
    if not args:
        return enable_shown(local)
    asked = Enable.model_validate(args)
    return catalog.enable_index(local, asked.source, asked.confirmation)


def terminal(local: Local, operation: str, rest: str) -> str:
    """`/experimental enable|disable local-index [FILE | CODE]` as lines for the terminal."""
    command = "/experimental enable local-index"
    if operation == "disable":
        catalog.disable_index(local)
        return "Local Index · Off"
    if operation != "enable":
        raise ValueError("unsupported_catalog_operation")
    if len(rest) == CODE_CHARACTERS and set(rest) <= set("0123456789abcdef"):
        enable_shown(local, rest)
        return f"Local Index · On\n{local.get('index')['path']}\n  Search · /angel search"
    try:
        shown = preview(local, {"path": rest} if rest else {})
    except IndexSetupRefused as refused:
        if not refused.paths:
            raise
        choices = "\n".join(f"  {path} · {command} {path}" for path in refused.paths)
        return f"Local Index · {refusal_words(refused.code).capitalize()}\n{choices}"
    code = shown["confirmation"][:CODE_CHARACTERS]
    return f"Local Index · Off\n{shown['path']}\n  Reads this file only · No network · No writes\n  Turn on · {command} {code}"
