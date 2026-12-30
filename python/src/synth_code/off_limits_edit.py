"""The person's own changes to the list of off-limits folders: `/off-limits`, `synth-code off-limits` and the app."""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, TextIO

from .companion.storage import canonical, exclusive, read
from .companion.storage import replace as replace_file
from .off_limits import LIST, SCHEMA, OffLimits, entries, folded, own_folders

__all__ = ("OffLimitsRefused", "add", "command", "listing", "remove", "run_cli", "validate_add_target")

_YES: Final = "yes"
_SYSTEM: Final = ("/System", "/Library", "/Applications", "/usr", "/bin", "/sbin", "/dev", "/etc", "/private/etc", "/proc",
                  "/opt/homebrew", "/lib", "/lib64", "/nix")


class OffLimitsRefused(ValueError):
    """The person's list does not change this way."""


def _keep(folders: Mapping[str, str], path: Path, before: bytes | None) -> None:
    replace_file(path, before, canonical(
        {"schema": SCHEMA, "folders": [{"path": name, "since": since} for name, since in folders.items()]}))


def validate_add_target(named: str, home: Path, environ: Mapping[str, str]) -> Path:
    """Validate and resolve NAMED for closing without modifying the list. Raises OffLimitsRefused."""
    path = Path(named).expanduser()
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise OffLimitsRefused(f"Folder not found · {named}") from error
    own = own_folders(home, environ)
    if not real.is_dir():
        raise OffLimitsRefused(f"Not a folder · {named}")
    if home.resolve().is_relative_to(real):
        raise OffLimitsRefused("This holds your whole home folder")
    if any(real.is_relative_to(place) or Path(place).is_relative_to(real) for place in _SYSTEM):
        raise OffLimitsRefused("A folder of the system. Commands need it to run")
    if any(real.is_relative_to(place.resolve()) for place in own):
        raise OffLimitsRefused("Synth Code keeps its own files there. No command opens it already")
    return real


def add(named: str, home: Path, environ: Mapping[str, str]) -> Path:
    """Close the folder NAMED from now on; returns its real path. Raises OffLimitsRefused."""
    real = validate_add_target(named, home, environ)
    if OffLimits.of_person(home, environ, None).holding(real) is not None:
        return real
    folder = own_folders(home, environ)[-1]
    with exclusive(folder, LIST):
        before = read(folder / LIST)
        _keep({**entries(folder / LIST), str(real): datetime.now(UTC).isoformat(timespec="seconds")}, folder / LIST, before)
    return real


def remove(named: str, home: Path, environ: Mapping[str, str]) -> Path:
    """Open the folder NAMED to agents again; returns its path on the list. Raises OffLimitsRefused."""
    listed = OffLimits.of_person(home, environ, None)
    wanted = folded(Path(named).expanduser().resolve())
    found = next((folder for folder in listed.folders if folded(folder) == wanted or str(folder) == named), None)
    if found is None:
        around = listed.holding(Path(named).expanduser())
        raise OffLimitsRefused(f"Not on the list · {named}" if around is None else f"It is closed by the folder around it · {around}")
    for folder in own_folders(home, environ):
        if str(found) in entries(folder / LIST):
            with exclusive(folder, LIST):
                before = read(folder / LIST)
                _keep({name: since for name, since in entries(folder / LIST).items() if name != str(found)}, folder / LIST, before)
    return found


def listing(home: Path, environ: Mapping[str, str]) -> str:
    folders = OffLimits.of_person(home, environ, None).folders
    if not folders:
        return "No folder is off limits"
    return "\n".join(("Off limits to every agent", *(f"  {folder}" for folder in folders)))


def _closed_words(real: Path, project: Path | None) -> str:
    words = f"Off limits to every agent · {real}\nCommands that already run keep what they opened"
    if project is not None and project.resolve().is_relative_to(real):
        words += "\nThis project is in it, so agents here can no longer read the project"
    return words


def command(rest: str, project: Path, *, home: Path | None = None, environ: Mapping[str, str] | None = None) -> str:
    """``/off-limits``, ``/off-limits add PATH`` and ``/off-limits remove PATH``, typed by the person."""
    home, environ = home or Path.home(), os.environ if environ is None else environ
    verb, _, path = rest.strip().partition(" ")
    path = path.strip().strip("'\"")
    if verb == "add" and path:
        return _closed_words(add(str(project / Path(path).expanduser()), home, environ), project)
    if verb == "remove" and path:
        return f"Agents can read it again · {remove(str(project / Path(path).expanduser()), home, environ)}"
    if verb:
        raise ValueError("Usage: /off-limits [add PATH|remove PATH]")
    return listing(home, environ)


def run_cli(action: str | None, path: str | None, answers: TextIO, shown: TextIO) -> None:
    """Show or change the list. Only a person at a terminal takes a folder off it."""
    home, environ = Path.home(), os.environ
    if action == "add" and path is not None:
        shown.write(f"{_closed_words(add(path, home, environ), None)}\n")
        return
    if action == "remove" and path is not None:
        if not (answers.isatty() and shown.isatty()):
            raise OffLimitsRefused("Take a folder off the list in a terminal")
        shown.write(f"Agents will be able to read and search {path} again.\nType {_YES} to open it: ")
        shown.flush()
        if answers.readline().strip().lower() != _YES:
            shown.write("Not changed\n")
            return
        shown.write(f"Agents can read it again · {remove(path, home, environ)}\n")
        return
    shown.write(f"{listing(home, environ)}\n")
