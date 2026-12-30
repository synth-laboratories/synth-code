"""How an agent installs packages: Synth Code asks the registry first, writes the command itself and says what only the
person may decide (SUB-1545).

Actor: an agent. Operation: an install with pip, uv or npm. Resource: a project's packages. Authority: the person, for a
name or a version that is new in this project, a version younger than the waiting period, an install script, and a package
that could not be checked. No standing approval and no session mode answers these.

The runtime (``src/package_install.rs``) runs this as a process of its own before there is a card. The answer is either a
refusal or the fields of a command card. `command_launch` runs that card in the sandbox, with a way to the registry alone.

What this cannot say: that a package is good. An old and well known one can be bad as well. The names of the packages that a
new package needs are chosen by the tool during the install: only their age is held back, and their scripts do not run.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Final

from .command_network import CommandNetwork, Reach, refusal
from .egress_sites import HTTPS, Sites, SitesUnreadable, sites_of
from .known_packages import KnownPackages
from .limits import LIMITS
from .package_names import InstallRefused, Manager, Package, named, project_files
from .package_registry import Answer, Ecosystem, Found, Missing, NotAsked, Registry, Unknown, stable_key
from .project_rules import RulesUnreadable, rules_of

__all__ = ("Ask", "Checked", "InstallPlace", "Seen", "check", "environment", "main", "require_same_files")

WAIT: Final = timedelta(seconds=LIMITS.install_wait_seconds)
_VENV: Final = ".venv"
_PIP_HOLDS_BACK: Final = (26, 0)  # the first pip with `--uploaded-prior-to`


class Ask(StrEnum):
    """Why only the person can say yes."""

    NEW = "new"
    TOO_NEW = "too_new"
    NOT_CHECKED = "not_checked"
    SCRIPTS = "scripts"
    OLD_PIP = "old_pip"  # it cannot hold back young packages that the named one needs


class InstallPlace(StrEnum):
    """Where the install runs. A box (SUB-1536) becomes the second one; `_program` and `_writes` decide by it."""

    COMMAND_SANDBOX = "command_sandbox"


def _moment(when: datetime | None) -> str | None:
    return None if when is None else when.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class Seen:
    """One package that is new in the project, and what the registry says. Its version is None when a file of the project
    gives only a range, so that the tool chooses it. CREATED is None when that is not known."""

    package: Package
    created: datetime | None = None
    published: datetime | None = None
    older: str | None = None  # the newest version that is old enough, for one that is too new
    cause: str | None = None  # why it could not be checked

    def wire(self) -> dict[str, str | None]:
        return {"name": self.package.name, "version": self.package.version, "created": _moment(self.created),
                "published": _moment(self.published), "older": self.older, "cause": self.cause}


@dataclass(frozen=True, slots=True)
class Checked:
    """An install that may go on a card."""

    argv: tuple[str, ...]
    writes: tuple[str, ...]
    manager: Manager
    place: InstallPlace
    asks: tuple[Ask, ...]
    new: tuple[Seen, ...]
    total: int
    files: Mapping[str, str | None]

    def wire(self) -> dict[str, object]:
        return {"argv": list(self.argv), "writes": list(self.writes), "install": {
            "manager": str(self.manager), "place": str(self.place), "asks": [str(ask) for ask in self.asks],
            "packages": [seen.wire() for seen in self.new], "total": self.total, "files": dict(self.files)}}


def _newest(found: Found, before: datetime) -> str | None:
    """The newest finished version of FOUND that came out before BEFORE."""
    old = [version for version, when in found.versions.items() if when <= before and stable_key(version) is not None]
    return max(old, key=stable_key, default=None)


def _missing(ecosystem: Ecosystem, name: str) -> InstallRefused:
    return InstallRefused("install_package_missing", (
        f"{ecosystem.title} has no package {name}. Nothing was installed. The name may be made up or mistyped. "
        "Do not try similar names: look the right one up in the documentation of what you need"))


def _seen(ecosystem: Ecosystem, package: Package, answer: Answer, now: datetime, *, chosen_later: bool) -> Seen:
    match answer:
        case Missing():
            raise _missing(ecosystem, package.name)
        case Unknown(cause):
            if package.version is None and not chosen_later:
                raise InstallRefused("install_not_checked", f"{package.name} has no version and {cause}. Try again later, or name an exact version")
            return Seen(package, cause=cause)
        case Found() as found if chosen_later:
            return Seen(package, found.created)
        case Found() as found:
            older = _newest(found, now - WAIT)
            version = package.version or older or _newest(found, now)
            if version is None or version not in found.versions:
                last = f" The newest one that is old enough is {older}." if older else ""
                raise InstallRefused("install_version_missing", (
                    f"{ecosystem.title} has no {'finished ' if version is None else ''}version {version or ''} of {package.name}.".replace("  ", " ") + last))
            published = found.versions[version]
            exact = Package(package.name, version, package.extras)
            return Seen(exact, found.created, published, older if published > now - WAIT else None)
    raise AssertionError(answer)


def _program(manager: Manager, packages: Sequence[Package], cutoff: datetime, *, scripts: bool, old_pip: bool) -> tuple[str, ...]:
    """The command itself. Without PACKAGES it installs what the lock file names, and changes no file of the project."""
    ecosystem = manager.ecosystem
    specs = [package.spec(ecosystem) for package in packages]
    before = cutoff.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    match manager:
        case Manager.NPM:
            safe = (f"--registry={ecosystem.index}", "--no-audit", "--no-fund", *(() if scripts else ("--ignore-scripts",)))
            return ("npm", "install", "--save-exact", f"--before={before}", *safe, "--", *specs) if specs else ("npm", "ci", *safe)
        case Manager.UV:
            safe = ("--no-config", "--no-python-downloads", "--no-install-project", f"--default-index={ecosystem.index}",
                    *(() if scripts else ("--no-build",)))
            return ("uv", "add", f"--exclude-newer={before}", *safe, "--", *specs) if specs else ("uv", "sync", "--frozen", *safe)
        case Manager.PIP:
            safe = (f"--index-url={ecosystem.index}", "--no-input", *(() if old_pip else (f"--uploaded-prior-to={before}",)),
                    *(() if scripts else ("--only-binary=:all:",)))
            return (f"{_VENV}/bin/python", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "install", *safe,
                    *(("--", *specs) if specs else ("-r", "requirements.txt")))
    raise AssertionError(manager)


def _old_pip(folder: Path) -> bool:
    """Whether the pip of the project is older than the option that holds young packages back. Its folder's name says so, and
    nothing of the project runs for the answer. A false name only makes the install fail."""
    found = [stable_key(path.name.removeprefix("pip-").removesuffix(".dist-info"))
             for path in (folder / _VENV).glob("lib/python*/site-packages/pip-*.dist-info")]
    return not all(version is not None and version >= _PIP_HOLDS_BACK for version in found) or not found


def _writes(manager: Manager, cwd: str, *, named_ones: bool) -> tuple[str, ...]:
    kept = {Manager.NPM: ("node_modules", *(("package.json", "package-lock.json") if named_ones else ())),
            Manager.UV: (_VENV, *(("pyproject.toml", "uv.lock") if named_ones else ())), Manager.PIP: (_VENV,)}[manager]
    return tuple(str(PurePosixPath(cwd) / name) for name in kept)


def environment(tmp: Path) -> dict[str, str]:
    """The person's and the project's own settings of these tools do not count, and what they keep goes to TMP."""
    return {"npm_config_userconfig": "/dev/null", "npm_config_globalconfig": str(tmp / "no-npmrc"), "npm_config_cache": str(tmp / "npm-cache"),
            "npm_config_update_notifier": "false", "UV_CACHE_DIR": str(tmp / "uv-cache"), "PIP_CONFIG_FILE": "/dev/null",
            "PIP_NO_CACHE_DIR": "1"}


def _require_sites(ecosystem: Ecosystem, sites: Sites) -> None:
    closed = next((site for site in ecosystem.sites if not sites.allows(site, HTTPS)), None)
    if closed is not None:
        raise InstallRefused("install_registry_closed", f"The person closed {closed} for this project, so nothing can be installed from {ecosystem.title}")


def check(workspace: Path, cwd: str, manager: Manager, packages: Sequence[str], *, scripts: bool, registry: Registry,
          known: KnownPackages, sites: Sites, now: datetime, place: InstallPlace = InstallPlace.COMMAND_SANDBOX) -> Checked:
    """What this install would bring in, asked of the registry. Raises InstallRefused."""
    ecosystem, folder = manager.ecosystem, workspace / cwd
    _require_sites(ecosystem, sites)
    # The names first: what is wrong in the project's files does not hide a wrong name from the agent that wrote it.
    asked = [named(ecosystem, text) for text in packages]
    files = project_files(folder, manager)
    if len({package.name for package in asked}) < len(asked):
        raise InstallRefused("install_name_twice", "Name each package once")
    if manager is Manager.PIP and not (folder / _VENV / "pyvenv.cfg").is_file():
        raise InstallRefused("install_venv_missing", f"pip installs into {_VENV} of the project only. Make it first: python3 -m venv {_VENV}")
    if not asked and not files.locked:
        raise InstallRefused("install_lock_missing", f"There is no {next(iter(files.digests))} with exact versions. Name the packages to install")
    if not asked and files.wanted:
        names = ", ".join(sorted(package.name for package in files.wanted)[:5])
        raise InstallRefused("install_lock_behind", f"{next(iter(files.digests))} does not name {names}. Install by name to add")
    asked = [package if package.version else Package(package.name, files.version(package.name), package.extras) for package in asked]
    # pip brings in what is named; npm and uv bring in the whole project with it.
    whole = not asked or manager is not Manager.PIP
    own = {package.name for package in asked}
    every = {*asked, *(package for package in (files.locked | files.wanted if whole else ()) if package.name not in own)}
    let_in = known.of(ecosystem)
    open_ones = sorted((package for package in every if package.name in own or Package(package.name, package.version) not in let_in),
                       key=lambda package: (package.name not in own, package.name, package.version or ""))
    if len(open_ones) > LIMITS.install_packages_checked_max:
        raise InstallRefused("install_too_many", (
            f"{len(open_ones)} packages are new here and at most {LIMITS.install_packages_checked_max} can be checked at once. The person can install them in a terminal"))
    with ThreadPoolExecutor(LIMITS.install_registry_connections) as pool:
        answers = dict(zip(names := sorted({package.name for package in open_ones}), pool.map(lambda name: registry.ask(ecosystem, name), names), strict=True))
    looked_up = tuple(_seen(ecosystem, package, answers[package.name], now, chosen_later=package in files.wanted and package.name not in own) for package in open_ones)
    # A name without a version can turn out to be one that the person let in before.
    new = tuple(seen for seen in looked_up if Package(seen.package.name, seen.package.version) not in let_in)
    exact = {seen.package.name: seen.package for seen in looked_up if seen.package.name in own}
    young = [seen for seen in looked_up if seen.published is not None and seen.published > now - WAIT]
    old_pip = manager is Manager.PIP and _old_pip(folder)
    asks = [*([Ask.NEW] if new else []), *([Ask.TOO_NEW] if set(young) & set(new) else []),
            *([Ask.NOT_CHECKED] if any(seen.cause for seen in new) else []), *([Ask.SCRIPTS] if scripts else []),
            *([Ask.OLD_PIP] if old_pip else [])]
    # A version that the person lets in early moves the limit for the packages it needs only as far as itself.
    cutoff = max([now - WAIT, *(seen.published + timedelta(seconds=1) for seen in young)])
    argv = _program(manager, [exact.get(package.name, package) for package in asked], cutoff, scripts=scripts, old_pip=old_pip)
    return Checked(argv, _writes(manager, cwd, named_ones=bool(asked)), manager, place, tuple(asks), new, len(every),
                   MappingProxyType({str(PurePosixPath(cwd) / name): digest for name, digest in files.digests.items()}))


def require_same_files(workspace: Path, cwd: str, manager: Manager, files: Mapping[str, str | None]) -> None:
    """The files that the card is about are still the ones that were checked. Raises InstallRefused."""
    now = {str(PurePosixPath(cwd) / name): digest for name, digest in project_files(workspace / cwd, manager).digests.items()}
    if now != dict(files):
        raise InstallRefused("install_files_changed", "The project's package files changed after the check. Ask for the install again")


def answer(request: Mapping[str, object], *, registry: Registry | None = None, known: KnownPackages | None = None,
           now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> dict[str, object]:
    """The reply to one request of the runtime."""
    workspace = Path(str(request["workspace"]))
    try:
        reach = rules_of(workspace).network.reach
        if reach is Reach.NONE:
            raise InstallRefused("install_network_closed", str(refusal(CommandNetwork.LISTED, reach, person=True)))
        if reach is Reach.ASK:
            registry = NotAsked()
        checked = check(workspace, str(request["cwd"]), Manager(request["manager"]), request["packages"], scripts=request["scripts"] is True,
                        registry=registry or Registry(), known=known or KnownPackages(workspace / str(request["cwd"])), sites=sites_of(workspace), now=now())
    except (SitesUnreadable, RulesUnreadable) as error:
        return {"result": "refused", "code": "install_registry_closed", "stage": "package_install", "cause": str(error)}
    except InstallRefused as refused:
        return {"result": "refused", "code": refused.code, "stage": "package_install", "cause": str(refused)}
    return {"result": "card", **checked.wire()}


def main() -> None:
    print(json.dumps(answer(json.load(sys.stdin))), flush=True)


if __name__ == "__main__":
    main()
