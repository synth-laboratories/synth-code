"""The packages that the person approved (SUB-1534). Each yes is for one digest: another file, byte, task or lab has none.

The list lies in Synth Code's own folder, where no confined program writes, and is read again for each question. A list
that cannot be read approves nothing. It keeps the task, names and hashes, no content of a file.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .lab_package import Package, PackageCode, PackageRefused
from .lab_package_check import still_open
from .off_limits import own_folders
from .owner_file import exclusive
from .owner_file import replace as replace_file
from .plain_file import canonical, decode, read

__all__ = ("LIST", "approve", "approved", "holds", "remove", "require")

LIST: Final = "lab-packages.json"
_SCHEMA: Final = "synth-lab-packages/v1"
_FIELDS: Final = frozenset({"digest", "package", "since"})


def _place() -> Path:
    return own_folders(Path.home(), os.environ)[-1]


def _refuse(cause: str) -> PackageRefused:
    return PackageRefused(PackageCode.LIST, "package_approvals", cause)


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        rows = document["packages"]
        if document["schema"] != _SCHEMA or set(document) != {"schema", "packages"} or any(
                set(row) != _FIELDS or not isinstance(row["since"], str) or row["digest"] != _digest(row["package"]) for row in rows):
            raise ValueError("fields")
        for row in rows:
            Package.of_wire(row["package"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise _refuse(f"The list of approved packages cannot be read, so none is approved · {path}") from error
    return rows


def _digest(wire: object) -> str:
    return hashlib.sha256(canonical(wire)).hexdigest()


def _change(change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> None:
    folder = _place()
    try:
        with exclusive(folder, LIST):
            path = folder / LIST
            before = read(path)
            replace_file(path, before, canonical({"schema": _SCHEMA, "packages": change(_rows(path))}))
    except OSError as error:
        raise _refuse(f"The list of approved packages cannot be written · {folder / LIST}") from error


def approve(package: Package) -> None:
    """Keep the person's yes to exactly PACKAGE, after they saw its card. Raises PackageRefused."""
    row = {"digest": package.digest, "package": package.wire(), "since": datetime.now(UTC).isoformat(timespec="seconds")}
    _change(lambda rows: [kept for kept in rows if kept["digest"] != package.digest] + [row])


def approved(project: Path) -> dict[str, Package]:
    """The packages of PROJECT that have a yes, by the digest of it. Raises PackageRefused."""
    real = str(project.resolve())
    return {row["digest"]: Package.of_wire(row["package"]) for row in _rows(_place() / LIST) if row["package"]["project"] == real}


def holds(package: Package) -> bool:
    """Whether the person said yes to exactly PACKAGE. Raises PackageRefused."""
    return package.digest in approved(package.project)


def require(project: Path, digest: str) -> Package:
    """The package that the person allowed under DIGEST, if its companies and their ratings are still those of the card and
    no later rule closes it. Raises PackageRefused."""
    package = approved(project).get(digest)
    if package is None:
        raise PackageRefused(PackageCode.NEEDS_PERSON, "package_approval", "You did not allow this package, or you took it back")
    if package.digest != digest:
        raise PackageRefused(PackageCode.CHANGED, "package_approval", "The companies behind this model changed since. Look at it again")
    still_open(package)
    return package


def remove(project: Path, code: str) -> int:
    """Take back each yes of PROJECT whose digest starts with CODE; how many there were. Raises PackageRefused."""
    gone = {digest for digest in approved(project) if digest.startswith(code)}
    _change(lambda rows: [row for row in rows if row["digest"] not in gone])
    return len(gone)
