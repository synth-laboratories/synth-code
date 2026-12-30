"""What each company got of a project: one line for each model, with how often and under which rule (SUB-1522).

`provider.adapter` writes it before a request leaves, so a request that then fails is in it too. A request whose line
cannot be written is not sent. It holds no text, only names, counts and times. It starts with the version that brought
it: what was sent before is not in it. A swarm sends its own requests, so it has one line for each start. A package for a
lab has its own line, with the name and the hash of each file that its companies got (SUB-1534).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .off_limits import own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read
from .project_rules import Label

__all__ = ("Everywhere", "PackageSent", "Sent", "SentLogUnusable", "everywhere", "note_removed", "record", "rule_out", "secrets_out", "sent")

_FOLDER: Final = "sent"
_SCHEMA: Final = "synth-sent/v1"
_KEY: Final = ("kind", "provider", "model", "label", "companies")
_FIELDS: Final = frozenset({*_KEY, "count", "first", "last"})
_REMOVED: Final = "removed"  # a row has it from the first secret on
_PACKAGE: Final = "package"  # a row for a package has its digest and files
_RULE: Final = "rule"  # which rule, preset or approval allowed the request


class SentLogUnusable(ValueError):
    """The record cannot be read or written."""


@dataclass(frozen=True, slots=True)
class PackageSent:
    """The files that the lab of one package got: name there, SHA-256 and bytes."""

    digest: str
    files: tuple[tuple[str, str, int], ...]

    @classmethod
    def of(cls, wire: Mapping[str, object]) -> PackageSent:
        if set(wire) != {"digest", "files"} or not isinstance(wire["digest"], str) or not isinstance(wire["files"], list) or not all(
                [type(part) for part in file] == [str, str, int] for file in wire["files"]):
            raise ValueError("package")
        return cls(wire["digest"], tuple((path, sha256, size) for path, sha256, size in wire["files"]))


@dataclass(frozen=True, slots=True)
class Sent:
    kind: str  # "request" or "swarm"
    provider: str
    model: str
    label: str
    companies: tuple[str, ...]
    count: int
    first: str
    last: str
    removed: int = 0  # the most secrets that were taken out of one request
    package: PackageSent | None = None  # the text is of this package alone
    rule: str | None = None  # which rule, preset or approval allowed the request

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> Sent:
        package = row.get(_PACKAGE)
        rule = row.get(_RULE)
        if rule is not None and (not isinstance(rule, str) or not rule.strip()):
            raise ValueError("rule")
        return cls(**{
            **row,
            "companies": tuple(row["companies"]),
            _PACKAGE: None if package is None else PackageSent.of(package),
            _RULE: rule,
        })


def _place(project: Path, home: Path | None, environ: Mapping[str, str] | None) -> tuple[Path, str]:
    folder = own_folders(home or Path.home(), os.environ if environ is None else environ)[-1] / _FOLDER
    return folder, hashlib.sha256(os.fsencode(project.resolve())).hexdigest()[:32] + ".json"


def _rows(raw: bytes | None, path: Path) -> list[dict]:
    if raw is None:
        return []
    try:
        document = decode(raw)
        rows = document["sent"]
        if document["schema"] != _SCHEMA or any(
                set(row) - {_REMOVED, _PACKAGE, _RULE} != _FIELDS
                or type(row["count"]) is not int
                or type(row.get(_REMOVED, 0)) is not int
                or (_RULE in row and (not isinstance(row[_RULE], str) or not row[_RULE].strip()))
                for row in rows):
            raise ValueError("fields")
        for row in rows:
            Sent.of(row)
    except (ValueError, KeyError, TypeError) as error:
        raise SentLogUnusable(f"The record of what was sent cannot be read · {path}") from error
    return rows


@contextmanager
def _writing(project: Path, home: Path | None, environ: Mapping[str, str] | None) -> Iterator[list[dict]]:
    """The rows of PROJECT, written back as the caller leaves them. Raises SentLogUnusable."""
    folder, name = _place(project, home, environ)
    try:
        with exclusive(folder, name):
            before = read(folder / name)
            rows = _rows(before, folder / name)
            yield rows
            replace_file(folder / name, before, canonical({"schema": _SCHEMA, "project": str(project.resolve()), "sent": rows}))
    except SentLogUnusable:
        raise
    except (OSError, ValueError) as error:
        raise SentLogUnusable(f"The record of what was sent cannot be written, so nothing was sent · {folder / name}") from error


def record(project: Path, kind: str, provider: str, model: str, label: Label, companies: tuple[str, ...],
           home: Path | None = None, environ: Mapping[str, str] | None = None, *,
           package: PackageSent | None = None, rule: str | None = None) -> None:
    """Note one request that is about to leave, with the text of PROJECT or of PACKAGE alone. Raises SentLogUnusable."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    new: dict[str, Any] = {
        "kind": kind, "provider": provider, "model": model, "label": label.name.lower(), "companies": list(companies),
        "count": 1, "first": now, "last": now,
    }
    if package is not None:
        new[_PACKAGE] = {"digest": package.digest, "files": [list(file) for file in package.files]}
    if rule is not None:
        if not isinstance(rule, str):
            raise ValueError("rule")
        cleaned = " ".join(rule.split())
        if cleaned:
            new[_RULE] = cleaned
    with _writing(project, home, environ) as rows:
        same = next(
            (row for row in rows
             if all(row[key] == new[key] for key in _KEY)
             and row.get(_PACKAGE) == new.get(_PACKAGE)
             and row.get(_RULE) == new.get(_RULE)),
            None,
        )
        if same is None:
            rows.append(new)
        else:
            same.update(count=same["count"] + 1, last=now)


def note_removed(project: Path, provider: str, model: str, count: int, home: Path | None = None,
                 environ: Mapping[str, str] | None = None) -> None:
    """Note on the newest line of this model that COUNT secrets stayed out of a request. Raises SentLogUnusable."""
    with _writing(project, home, environ) as rows:
        ours = [row for row in rows if (row["kind"], row["provider"], row["model"]) == ("request", provider, model)]
        if ours:
            row = max(ours, key=lambda row: row["last"])
            row[_REMOVED] = max(count, row.get(_REMOVED, 0))


def sent(project: Path, home: Path | None = None, environ: Mapping[str, str] | None = None) -> tuple[Sent, ...]:
    """What left PROJECT, the newest first. Raises SentLogUnusable."""
    folder, name = _place(project, home, environ)
    if not (folder / name).exists():
        return ()
    try:
        with exclusive(folder, name):
            raw = read(folder / name)
    except (OSError, ValueError) as error:
        raise SentLogUnusable(f"The record of what was sent cannot be read · {folder / name}") from error
    found = (Sent.of(row) for row in _rows(raw, folder / name))
    return tuple(sorted(found, key=lambda row: row.last, reverse=True))


def rule_out(row: Sent) -> str:
    """Which rule, preset or approval allowed ROW, for display, or nothing."""
    return f" · rule {row.rule}" if row.rule else ""


def secrets_out(row: Sent) -> str:
    """What the person reads about the rule, the package and the secrets of ROW, or nothing."""
    rule = rule_out(row)
    files = 0 if row.package is None else len(row.package.files)
    package = f" · package {row.package.digest[:12]} alone, {files:,} {'file' if files == 1 else 'files'}" if row.package else ""
    removed = f" · took out up to {row.removed:,} {'secret' if row.removed == 1 else 'secrets'} in a request" if row.removed else ""
    return f"{rule}{package}{removed}"


@dataclass(frozen=True, slots=True)
class Everywhere:
    """What left every project: each project with its rows, and the files that say nothing."""

    projects: tuple[tuple[Path, tuple[Sent, ...]], ...]
    unreadable: tuple[Path, ...] = ()


def everywhere(home: Path | None = None, environ: Mapping[str, str] | None = None) -> Everywhere:
    """What left this person's projects. A damaged file hides no other one."""
    found: dict[Path, tuple[Sent, ...]] = {}
    damaged: list[Path] = []
    for own in own_folders(home or Path.home(), os.environ if environ is None else environ):
        for path in sorted((own / _FOLDER).glob("*.json")):
            try:
                raw = read(path)
                rows = tuple(Sent.of(row) for row in _rows(raw, path))
                project = Path(decode(raw or b"{}")["project"])
            except (OSError, ValueError, KeyError, TypeError):
                damaged.append(path)
                continue
            found[project] = tuple(sorted((*found.get(project, ()), *rows), key=lambda row: row.last, reverse=True))
    return Everywhere(tuple(sorted(found.items())), tuple(damaged))
