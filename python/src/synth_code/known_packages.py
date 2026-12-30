"""Which exact packages the person already let into a project, so that only a new one is asked about (SUB-1545).

The list lies in Synth Code's own folder, which no confined program opens. The project's own files do not count as a yes:
an agent can write them. When the list cannot be read, every package is new.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from hashlib import sha256
from pathlib import Path
from typing import Final

from .off_limits import own_folders
from .owner_file import exclusive, replace
from .package_names import Package
from .package_registry import Ecosystem
from .plain_file import canonical, decode, read

__all__ = ("KnownPackages",)

_SCHEMA: Final = "synth-known-packages/v1"


class KnownPackages:
    """The packages of the project in FOLDER."""

    def __init__(self, folder: Path, home: Path | None = None, environ: Mapping[str, str] | None = None) -> None:
        self._own = own_folders(home or Path.home(), os.environ if environ is None else environ)[-1] / "packages"
        self._project = str(folder.resolve())
        self._name = f"{sha256(self._project.encode()).hexdigest()[:32]}.json"

    def _rows(self, raw: bytes | None) -> set[tuple[str, str, str]]:
        if raw is None:
            return set()
        document = decode(raw)
        if document["schema"] != _SCHEMA or document["project"] != self._project:
            raise ValueError("fields")
        return {(str(ecosystem), str(name), str(version)) for ecosystem, name, version in document["packages"]}

    def of(self, ecosystem: Ecosystem) -> frozenset[Package]:
        try:
            rows = self._rows(read(self._own / self._name))
        except (OSError, ValueError, KeyError, TypeError):
            return frozenset()
        return frozenset(Package(name, version or None) for kind, name, version in rows if kind == ecosystem)

    def add(self, ecosystem: Ecosystem, packages: Iterable[Package]) -> None:
        """The person let PACKAGES in. Raises OSError or ValueError."""
        with exclusive(self._own, self._name):
            before = read(self._own / self._name)
            rows = self._rows(before) | {(str(ecosystem), package.name, package.version or "") for package in packages}
            replace(self._own / self._name, before, canonical(
                {"schema": _SCHEMA, "project": self._project, "packages": sorted(map(list, rows))}))
