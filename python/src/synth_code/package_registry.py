"""What a package registry says about one package: whether it exists, how old it is, and when each version came out (SUB-1545).

Two registries, PyPI and npm. The answer is what the registry says: it shows that a name is new or unknown, and not that a
package is good. An answer that did not come, is too large or makes no sense is :class:`Unknown`, never "all right".
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from urllib.parse import quote

from .egress_address import open_public
from .egress_proxy import Dial
from .egress_refusal import EgressRefused
from .limits import LIMITS

__all__ = ("Answer", "Ecosystem", "Found", "Missing", "NotAsked", "Registry", "Unknown", "stable_key")

_STABLE: Final = re.compile(r"\d+(?:\.\d+)*")


class Ecosystem(StrEnum):
    PYPI = "pypi"
    NPM = "npm"

    @property
    def host(self) -> str:
        return {Ecosystem.PYPI: "pypi.org", Ecosystem.NPM: "registry.npmjs.org"}[self]

    @property
    def sites(self) -> tuple[str, ...]:
        """Every host that an install needs, and no other."""
        return (self.host, "files.pythonhosted.org") if self is Ecosystem.PYPI else (self.host,)

    @property
    def index(self) -> str:
        return "https://pypi.org/simple" if self is Ecosystem.PYPI else "https://registry.npmjs.org/"

    @property
    def title(self) -> str:
        return "PyPI" if self is Ecosystem.PYPI else "npm"


@dataclass(frozen=True, slots=True)
class Found:
    """VERSIONS has the time of each version that can still be installed."""

    versions: Mapping[str, datetime]

    @property
    def created(self) -> datetime:
        return min(self.versions.values())


@dataclass(frozen=True, slots=True)
class Missing:
    """The registry has no such package, or no version of it is left."""


@dataclass(frozen=True, slots=True)
class Unknown:
    cause: str


Answer = Found | Missing | Unknown


def stable_key(version: str) -> tuple[int, ...] | None:
    """How VERSION orders among finished releases; None for a trial release."""
    return tuple(map(int, version.split("."))) if _STABLE.fullmatch(version) else None


def _time(text: object) -> datetime:
    moment = datetime.fromisoformat(str(text))
    if moment.tzinfo is None:
        raise ValueError("a time without a zone")
    return moment


def _pypi(document: Mapping[str, object]) -> dict[str, datetime]:
    versions = {}
    for version, files in document["releases"].items():
        times = [_time(file["upload_time_iso_8601"]) for file in files if not file.get("yanked")]
        if times:
            # A file can be added to an old version later, so the newest one counts.
            versions[version] = max(times)
    return versions


def _npm(document: Mapping[str, object]) -> dict[str, datetime]:
    times = document["time"]
    return {version: _time(times[version]) for version in document.get("versions", {})}


_READ: Final = MappingProxyType({Ecosystem.PYPI: _pypi, Ecosystem.NPM: _npm})


def _connect(dial: Dial) -> Callable[[str], http.client.HTTPConnection]:
    def connect(host: str) -> http.client.HTTPConnection:
        connection = http.client.HTTPSConnection(host, timeout=LIMITS.install_registry_seconds)
        near = dial(host, 443)
        near.settimeout(LIMITS.install_registry_seconds)
        connection.sock = ssl.create_default_context().wrap_socket(near, server_hostname=host)
        return connection
    return connect


class Registry:
    """Asks one question for each name. CONNECT opens the way to a host; only a test gives another one."""

    def __init__(self, connect: Callable[[str], http.client.HTTPConnection] | None = None) -> None:
        self._connect = connect or _connect(open_public)

    def ask(self, ecosystem: Ecosystem, name: str) -> Answer:
        path = f"/pypi/{quote(name, safe='')}/json" if ecosystem is Ecosystem.PYPI else f"/{quote(name, safe='@')}"
        try:
            connection = self._connect(ecosystem.host)
            try:
                connection.request("GET", path, headers={"Accept": "application/json", "User-Agent": "synth-code"})
                response = connection.getresponse()
                if response.status == 404:
                    return Missing()
                if response.status != 200:
                    return Unknown(f"{ecosystem.host} answered {response.status}")
                body = response.read(LIMITS.install_registry_bytes_max + 1)
            finally:
                connection.close()
            if len(body) > LIMITS.install_registry_bytes_max:
                return Unknown(f"the answer of {ecosystem.host} is too large")
            versions = _READ[ecosystem](json.loads(body))
        except (EgressRefused, OSError, http.client.HTTPException) as error:
            return Unknown(f"{ecosystem.host} cannot be reached ({type(error).__name__})")
        except (ValueError, KeyError, TypeError, AttributeError):
            return Unknown(f"the answer of {ecosystem.host} makes no sense")
        return Found(MappingProxyType(versions)) if versions else Missing()


class NotAsked(Registry):
    """For a project whose rule lets nothing out before the person's yes: also a package's name stays here."""

    def ask(self, ecosystem: Ecosystem, name: str) -> Answer:
        return Unknown("this project asks you before anything goes out")
