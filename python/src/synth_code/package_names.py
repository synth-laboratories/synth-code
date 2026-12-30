"""Which packages an install brings in, by the words of the agent and by the project's own files (SUB-1545).

Only exact names of a registry pass. An address, a git repository, a folder or another registry is refused: nothing
here could say what it is.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Final

from .package_registry import Ecosystem
from .plain_file import read

__all__ = ("InstallRefused", "Manager", "Package", "ProjectFiles", "named", "project_files")

_FILE_BYTES_MAX: Final = 64 << 20
_PYPI: Final = re.compile(r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?P<extras>\[[A-Za-z0-9._, -]+\])?(?:==(?P<version>[A-Za-z0-9.!+_-]+))?")
_NPM: Final = re.compile(r"(?P<name>(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*)(?:@(?P<version>[0-9][A-Za-z0-9.+-]*))?")
_REQUIREMENT_NAME: Final = re.compile(r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*(?P<rest>.*)", re.DOTALL)
_NPM_KINDS: Final = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
_NPM_RANGE: Final = re.compile(r"[\w\s.*^~<>=|+-]*")


class InstallRefused(ValueError):
    """This install does not go on. CODE is for the runtime, the text for the agent and the person."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


class Manager(StrEnum):
    PIP = "pip"
    UV = "uv"
    NPM = "npm"

    @property
    def ecosystem(self) -> Ecosystem:
        return Ecosystem.NPM if self is Manager.NPM else Ecosystem.PYPI


@dataclass(frozen=True, slots=True, order=True)
class Package:
    name: str
    version: str | None = None
    extras: str = ""

    def spec(self, ecosystem: Ecosystem) -> str:
        if ecosystem is Ecosystem.NPM:
            return f"{self.name}@{self.version}"
        return f"{self.name}{self.extras}=={self.version}"


def _pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def named(ecosystem: Ecosystem, text: str) -> Package:
    """The package that TEXT names. Raises InstallRefused."""
    found = (_NPM if ecosystem is Ecosystem.NPM else _PYPI).fullmatch(text)
    if found is None:
        form = "name or name@1.2.3" if ecosystem is Ecosystem.NPM else "name or name==1.2.3"
        raise InstallRefused("install_name_invalid", f"Write each package as {form}, from {ecosystem.title} only. Not {text[:100]}")
    if ecosystem is Ecosystem.NPM:
        return Package(found["name"], found["version"])
    return Package(_pypi_name(found["name"]), found["version"], (found["extras"] or "").replace(" ", ""))


@dataclass(frozen=True, slots=True)
class ProjectFiles:
    """What the project's files bring in: LOCKED with exact versions, and WANTED by a file but in no lock yet. DIGESTS
    are the files as they were read, None for one that is not there; a changed one ends the install."""

    locked: frozenset[Package]
    wanted: frozenset[Package]
    digests: Mapping[str, str | None]

    def version(self, name: str) -> str | None:
        """The version of NAME in the lock file, when it is only one."""
        versions = {package.version for package in self.locked if package.name == name}
        return versions.pop() if len(versions) == 1 else None


def _foreign(file: str, name: object) -> InstallRefused:
    return InstallRefused("install_source_unknown", f"{file} takes {str(name)[:100]} from another place than the registry, so nothing can be checked")


def _package_lock(document: Mapping[str, object]) -> Iterator[Package]:
    if "packages" not in document:
        raise ValueError("an old form without packages")
    for place, entry in document["packages"].items():
        if "node_modules/" not in place or entry.get("link"):
            continue  # The project itself and its own workspaces.
        name = entry.get("name") or place.rpartition("node_modules/")[2]
        if not str(entry.get("resolved", Ecosystem.NPM.index)).startswith(Ecosystem.NPM.index):
            raise _foreign("package-lock.json", name)
        yield Package(name, entry["version"])


def _package_json(document: Mapping[str, object]) -> Iterator[Package]:
    for kind in _NPM_KINDS:
        for name, wanted in document.get(kind, {}).items():
            if _NPM.fullmatch(name) is None or not _NPM_RANGE.fullmatch(wanted):
                raise _foreign("package.json", name)
            yield Package(name)


def _uv_lock(document: Mapping[str, object]) -> Iterator[Package]:
    for entry in document.get("package", []):
        source = entry["source"]
        if source.keys() & {"virtual", "editable", "directory"}:
            continue  # The project itself and its own parts.
        if source.get("registry") != Ecosystem.PYPI.index:
            raise _foreign("uv.lock", entry["name"])
        yield Package(_pypi_name(entry["name"]), entry["version"])


def _pyproject(document: Mapping[str, object]) -> Iterator[Package]:
    project, uv = document.get("project", {}), document.get("tool", {}).get("uv", {})
    groups = [project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
              *document.get("dependency-groups", {}).values(), uv.get("dev-dependencies", [])]
    own = {_pypi_name(name) for name, source in uv.get("sources", {}).items() if isinstance(source, dict) and source.keys() & {"workspace", "path"}}
    for wanted in (item for group in groups for item in group if isinstance(item, str)):
        found = _REQUIREMENT_NAME.fullmatch(wanted)
        if found is None or found["rest"].startswith("@"):
            raise _foreign("pyproject.toml", wanted)
        if (name := _pypi_name(found[1])) not in own:
            yield Package(name)


def _requirements(text: str) -> Iterator[Package]:
    """Only exact versions: `name==1.2.3`, with or without hashes and a marker."""
    for line in text.replace("\\\n", " ").splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).split(";")[0]
        wanted = re.sub(r"\s--hash=\S+", "", line).strip()
        if not wanted:
            continue
        found = _PYPI.fullmatch(wanted)
        if found is None or found["version"] is None:
            raise InstallRefused("install_not_exact", f"requirements.txt must name exact versions, as name==1.2.3. Not {wanted[:100]}")
        yield Package(_pypi_name(found["name"]), found["version"])


# For each manager: its lock file, and the file where a person or an agent writes what is wanted.
_FILES: Final = MappingProxyType({
    Manager.NPM: ("package-lock.json", "package.json"), Manager.UV: ("uv.lock", "pyproject.toml"), Manager.PIP: ("requirements.txt", None)})


def project_files(folder: Path, manager: Manager) -> ProjectFiles:
    """What MANAGER would bring in for the project in FOLDER. Raises InstallRefused."""
    lock_name, wanted_name = _FILES[manager]
    raw: dict[str, bytes | None] = {}
    for name in filter(None, (lock_name, wanted_name)):
        try:
            raw[name] = read(folder / name, _FILE_BYTES_MAX)
        except (OSError, ValueError) as error:
            raise InstallRefused("install_file_unreadable", f"{name} cannot be read") from error
    lock, wanted = raw[lock_name], raw.get(wanted_name) if wanted_name else None
    try:
        match manager:
            case Manager.NPM:
                locked = () if lock is None else _package_lock(json.loads(lock))
                asked = () if wanted is None else _package_json(json.loads(wanted))
            case Manager.UV:
                locked = () if lock is None else _uv_lock(tomllib.loads(lock.decode()))
                asked = () if wanted is None else _pyproject(tomllib.loads(wanted.decode()))
            case Manager.PIP:
                locked, asked = () if lock is None else _requirements(lock.decode()), ()
        exact = frozenset(locked)
        names = {package.name for package in exact}
        return ProjectFiles(exact, frozenset(package for package in asked if package.name not in names),
                            {name: None if value is None else sha256(value).hexdigest() for name, value in raw.items()})
    except InstallRefused:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise InstallRefused("install_file_unreadable", f"{' or '.join(raw)} makes no sense") from error
