"""The sites that a command with the network setting `listed` may reach (SUB-1525).

Actor: a command, by the proxy (`egress_proxy`). Operation: open a connection. Resource: a host and a port.
Authority: the person. A site is an exact name, or `*.name` for every name below it, and a port. The list starts
from `schema/egress_sites.json`. A site that the person adds counts for that project only; one that the person
takes off counts for the project, the folders in it and those around it. A list that cannot be read opens nothing.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Final

from .off_limits import folded, own_folders
from .plain_file import canonical, decode, read

__all__ = ("DEFAULTS", "HTTPS", "LIST", "Site", "SiteInvalid", "Sites", "SitesUnreadable", "host_name", "keep", "list_folders", "sites_of")

LIST: Final = "egress-sites.json"
HTTPS: Final = 443
_SCHEMA: Final = "synth-egress-sites/v1"
_DEFAULTS_SCHEMA: Final = "synth.egress-sites.v1"
_FIELDS: Final = frozenset({"project", "site", "open", "since"})
_LABEL: Final = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_HOST_MAX: Final = 253  # RFC 1035
_ANY: Final = "*."


class SiteInvalid(ValueError):
    """The text names no site."""


class SitesUnreadable(ValueError):
    """The person's list says nothing, so no site is open."""


def host_name(text: str) -> str | None:
    """TEXT as a full host name in lower case without its final dot, or None. An IP address is no name."""
    name = text.lower().removesuffix(".")
    labels = name.split(".")
    if len(name) > _HOST_MAX or len(labels) < 2 or labels[-1].isdigit() or not all(map(_LABEL.fullmatch, labels)):
        return None
    return name


@dataclass(frozen=True, slots=True, order=True)
class Site:
    host: str
    port: int = HTTPS
    below: bool = False  # Every name below HOST, and not HOST itself.

    @classmethod
    def parse(cls, text: str) -> Site:
        """`example.com`, `example.com:8443` or `*.example.com`. Raises SiteInvalid."""
        name, colon, port = text.strip().partition(":")
        host = host_name(name.removeprefix(_ANY))
        if host is None:
            raise SiteInvalid(f"Not a site · {text.strip()} · write a name like example.com or *.example.com")
        if colon and not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
            raise SiteInvalid(f"Not a port · {text.strip()}")
        return cls(host, int(port) if colon else HTTPS, name.startswith(_ANY))

    def __str__(self) -> str:
        return f"{_ANY if self.below else ''}{self.host}{'' if self.port == HTTPS else f':{self.port}'}"

    def holds(self, host: str, port: int) -> bool:
        return port == self.port and (host.endswith(f".{self.host}") if self.below else host == self.host)

    def covers(self, other: Site) -> bool:
        """Whether every place that OTHER holds is held by this one."""
        return self == other or (self.below and self.holds(other.host, other.port)) or (
            self.below and other.below and (self.host, self.port) == (other.host, other.port))


@dataclass(frozen=True, slots=True)
class Sites:
    """The sites that are open, without those that the person closed."""

    open: frozenset[Site]
    closed: frozenset[Site] = frozenset()

    def allows(self, host: str, port: int) -> bool:
        return (any(site.holds(host, port) for site in self.open)
                and not any(site.holds(host, port) for site in self.closed))

    @property
    def listed(self) -> tuple[Site, ...]:
        return tuple(sorted(site for site in self.open if not any(shut.covers(site) for shut in self.closed)))


def _defaults() -> frozenset[Site]:
    document = json.loads(files("synth_code").joinpath("schema/egress_sites.json").read_text("utf-8"))
    if document["schema"] != _DEFAULTS_SCHEMA:
        raise ValueError(f"egress_sites_schema: {document['schema']}")
    return frozenset(Site.parse(raw["site"]) for raw in document["sites"])


DEFAULTS: Final = _defaults()


@dataclass(frozen=True, slots=True)
class _Row:
    project: Path
    site: Site
    open: bool
    since: str

    def raw(self) -> dict[str, object]:
        return {"project": str(self.project), "site": str(self.site), "open": self.open, "since": self.since}


def _rows(path: Path) -> list[_Row]:
    try:
        raw = read(path)
        if raw is None:
            return []
        document = decode(raw)
        if document["schema"] != _SCHEMA or set(document) != {"schema", "sites"} or not isinstance(document["sites"], list):
            raise ValueError("fields")
        rows = []
        for row in document["sites"]:
            if set(row) != _FIELDS or type(row["open"]) is not bool or not isinstance(row["since"], str):
                raise ValueError("row")
            rows.append(_Row(Path(row["project"]), Site.parse(row["site"]), row["open"], row["since"]))
    except NotADirectoryError:
        return []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SitesUnreadable(f"The list of sites cannot be read, so commands reach none · {path}") from error
    return rows


def list_folders(home: Path | None = None, environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    """Where the person's decisions are kept. The last one is written."""
    return tuple(own_folders(home or Path.home(), os.environ if environ is None else environ))


def _related(one: Path, other: Path) -> bool:
    return one.is_relative_to(other) or other.is_relative_to(one)


def sites_of(project: Path, folders: Iterable[Path] | None = None) -> Sites:
    """What a command in PROJECT may reach now, by the lists in FOLDERS. Raises SitesUnreadable."""
    here = Path(folded(project.resolve()))
    rows = [(row, Path(folded(row.project))) for folder in (list_folders() if folders is None else folders) for row in _rows(folder / LIST)]
    opened = {row.site for row, there in rows if row.open and there == here}
    closed = {row.site for row, there in rows if not row.open and _related(here, there)}
    return Sites(DEFAULTS | opened, frozenset(closed))


def keep(project: Path, site: Site, *, opened: bool, folders: Sequence[Path] | None = None) -> None:
    """The person's own decision about SITE in PROJECT, in place of an earlier one."""
    from .owner_file import exclusive
    from .owner_file import replace as replace_file

    real = project.resolve()
    new = _Row(real, site, opened, datetime.now(UTC).isoformat(timespec="seconds"))
    folders = list_folders() if folders is None else folders
    # The place that counts first, so that no moment is without the decision.
    for folder in reversed(folders):
        with exclusive(folder, LIST):
            path = folder / LIST
            before = read(path)
            if before is None and folder != folders[-1]:
                continue
            kept: Iterable[_Row] = [row for row in _rows(path) if (folded(row.project), row.site) != (folded(real), site)]
            rows = [*kept, *((new,) if folder == folders[-1] else ())]
            replace_file(path, before, canonical({"schema": _SCHEMA, "sites": [row.raw() for row in rows]}))
