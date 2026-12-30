"""The install on a command card: what `package_install` found out, as the person reads it and as the launcher runs it (SUB-1545)."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

from .known_packages import KnownPackages
from .limits import LIMITS
from .package_install import Ask, InstallPlace, Seen, environment, require_same_files
from .package_names import InstallRefused, Manager, Package

__all__ = ("InstallCard", "InstallCardInvalid")

_DAY: Final = 86_400
_FIELDS: Final = frozenset({"manager", "place", "asks", "packages", "total", "files"})
# A bind mount needs its file. An empty lock file of each tool, which the tool then fills.
_EMPTY: Final = MappingProxyType({"package-lock.json": '{"lockfileVersion": 3, "packages": {}}\n', "uv.lock": 'version = 1\nrequires-python = ">=3.8"\n',
                                  "package.json": "{}\n"})


class InstallCardInvalid(ValueError):
    """The install of a card has another form, so the card is shown as it is and does not start."""


def _age(when: datetime, now: datetime) -> str:
    days = int((now - when).total_seconds() // _DAY)
    if days < 1:
        return "today"
    if days < 60:
        return f"{days} day{'s' if days > 1 else ''} old"
    return f"{days // 365} year{'s' if days >= 730 else ''} old" if days >= 365 else f"{days // 30} months old"


def _when(text: object) -> datetime | None:
    if text is None:
        return None
    moment = datetime.fromisoformat(str(text))
    if moment.tzinfo is None:
        raise ValueError("zone")
    return moment


@dataclass(frozen=True, slots=True)
class InstallCard:
    manager: Manager
    asks: tuple[Ask, ...]
    new: tuple[Seen, ...]
    total: int
    files: Mapping[str, str | None]

    @classmethod
    def of(cls, raw: object) -> InstallCard:
        """Raises InstallCardInvalid."""
        try:
            if set(raw) != _FIELDS:
                raise ValueError("fields")
            InstallPlace(raw["place"])
            new = tuple(Seen(Package(str(row["name"]), row["version"]), _when(row["created"]), _when(row["published"]), row["older"], row["cause"])
                        for row in raw["packages"])
            files = {str(name): digest for name, digest in raw["files"].items()}
            if type(raw["total"]) is not int:
                raise ValueError("total")
            return cls(Manager(raw["manager"]), tuple(map(Ask, raw["asks"])), new, raw["total"], MappingProxyType(files))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise InstallCardInvalid(str(error)) from error

    def words(self, now: datetime | None = None) -> list[str]:
        """What the person decides about: first why only they can, then each package that is new here."""
        now = now or datetime.now(UTC)
        title = self.manager.ecosystem.title
        young = [seen for seen in self.new if seen.published and (now - seen.published).total_seconds() < LIMITS.install_wait_seconds]
        rows = [f"Installs {self.total} package{'s' if self.total != 1 else ''} from {title} · {len(self.new)} new in this project"]
        if Ask.TOO_NEW in self.asks:
            rows.append(f"Wait: {len(young) or 'some'} came out less than {LIMITS.install_wait_seconds // _DAY} days ago. Attacks are mostly found in the first days")
        if Ask.NOT_CHECKED in self.asks:
            rows.append("Not checked: the registry did not answer for some")
        if Ask.SCRIPTS in self.asks:
            rows.append("Runs the packages' own install scripts")
        if Ask.OLD_PIP in self.asks:
            rows.append("This pip is older than 26, so packages that these need can be younger than the waiting time")
        # The youngest first: they are what there is to decide about.
        order = sorted(self.new, key=lambda seen: (seen.cause is None, -(seen.published or seen.created or now).timestamp()))
        rows += [self._row(seen, now) for seen in order]
        return rows

    @staticmethod
    def _row(seen: Seen, now: datetime) -> str:
        name = seen.package.name if seen.package.version is None else f"{seen.package.name} {seen.package.version}"
        if seen.cause:
            return f"  {name} · not checked: {seen.cause}"
        parts = [name, *([f"package {_age(seen.created, now)}"] if seen.created else []),
                 *([f"this version {_age(seen.published, now)}"] if seen.published else ["the tool picks the version"]),
                 *([f"older one: {seen.older}"] if seen.older else [])]
        return "  " + " · ".join(parts)

    def prepare(self, workspace: Path, cwd: str, tmp: Path, *, person: bool) -> dict[str, str]:
        """The variables of the install, when it may start now. Raises InstallRefused."""
        if self.asks and not person:
            raise InstallRefused("install_person_required", "Only the person can say yes to this install, on its own card")
        require_same_files(workspace, cwd, self.manager, self.files)
        if sys.platform == "linux":
            for place in (workspace / name for name, digest in self.files.items() if digest is None):
                if place.name in _EMPTY and self._changes_files():
                    with place.open("x", encoding="utf-8") as made:
                        made.write(_EMPTY[place.name])
        return environment(tmp)

    def _changes_files(self) -> bool:
        """An install from the lock file has one; only an install by name adds to it."""
        return any(digest is None for digest in self.files.values()) and self.manager is not Manager.PIP

    def let_in(self, project: Path, home: Path | None = None) -> None:
        """The install started with a yes, so these are known from now on."""
        KnownPackages(project, home).add(self.manager.ecosystem, [seen.package for seen in self.new])
