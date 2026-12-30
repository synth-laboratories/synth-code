"""What Advisor's closed runtime gets on Linux: the project, its own state and no network (SUB-314).

Bubblewrap starts from an empty disk, so what is not named here does not exist inside. The one way
out is a socket in the state, where the parent's gate answers. Bubblewrap closes places and not
names: a credential file or a socket that appears in the project after the start is visible inside.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Final

from . import advisor_relay, bubblewrap, private_notes
from .credential_files import process_homes
from .credential_links import walk
from .limits import LIMITS
from .off_limits import OffLimits

_SYSTEM: Final = tuple(map(Path, ("/usr", "/bin", "/lib", "/lib64")))
# Authorities for TLS, where each distribution keeps them, and the clock's zone.
_SETTINGS: Final = ("/etc/ssl", "/etc/pki/tls", "/etc/pki/ca-trust", "/etc/ca-certificates", "/etc/localtime")
_CLOSED: Final = "/dev/null"


def _show(path: Path) -> list[str]:
    return ["--ro-bind", str(path), str(path)]


def links(path: Path) -> dict[Path, str]:
    """Every link that opening PATH follows, and where each one leads."""
    found: dict[Path, str] = {}
    place, ahead = Path("/"), list(path.absolute().parts[1:])
    while ahead:
        name = ahead.pop(0)
        if name == "..":
            place = place.parent
        elif (step := place / name).is_symlink():
            found[step] = target = str(step.readlink())
            place = Path("/") if target.startswith("/") else place
            ahead = [part for part in Path(target).parts if part != "/"] + ahead
        else:
            place = step
    return found


def _programs(folders: Iterable[Path], names: Iterable[Path]) -> Iterator[str]:
    """The real FOLDERS, and the links on the way to NAMES: an installed Python is often reached by several."""
    shown = [path for path in _SYSTEM if path.exists()]
    for folder in (path.resolve(strict=True) for path in folders):
        if not any(folder.is_relative_to(path) for path in shown):
            shown.append(folder)
            yield from _show(folder)
    ways = {link: target for name in names if name.exists() for link, target in links(name).items()}
    for link, target in ways.items():
        if not any(link.is_relative_to(path) for path in shown):
            yield from ("--symlink", target, str(link))


def _project(workspace: Path) -> list[str]:
    """The project read-only, without its credentials and without anything a program of the host answers at.

    Raises CredentialScanLimit when it has too many entries to check or too many to close.
    """
    off_limits = OffLimits.here(workspace)
    closed = bubblewrap.hidden(Path.home(), workspace, process_homes()).only(there := off_limits.leaves())
    folders = [path for path in closed.directories if path.is_relative_to(workspace) or workspace.is_relative_to(path)]
    # A socket or a pipe answers in a read-only folder too.
    answering = [Path(entry.path) for entry in walk(workspace)
                 if not (entry.is_symlink() or entry.is_dir(follow_symlinks=False) or entry.is_file(follow_symlinks=False))]
    files = [path for path in dict.fromkeys((*closed.files, *answering)) if path.is_relative_to(workspace) and there(path)]
    if len(folders) + len(files) + len(closed.stores) > LIMITS.command_credential_hidden_max:
        raise bubblewrap.CredentialScanLimit
    argv = [*_show(workspace), *off_limits.bubblewrap_masks(within=workspace)]
    argv.extend(part for path in folders for part in ("--tmpfs", str(path)))
    argv.extend(part for path in closed.restored if path.is_relative_to(workspace) for part in _show(path))
    argv.extend(part for path in files for part in ("--ro-bind", _CLOSED, str(path)))
    argv.extend(private_notes.bubblewrap_masks(closed.stores))
    return argv


def command(bwrap: Path, state: Path, workspace: Path, programs: Sequence[Path], gate: Path, port: int, *,
            named: Path) -> tuple[str, ...]:
    """The argv in front of the runtime's. GATE is the parent's socket in STATE, PORT the one it gets inside.

    STATE and WORKSPACE are real paths. NAMED is the name of STATE that the runtime is started with.

    ``--die-with-parent`` ends everything inside with the thread that starts it. It also ends the relay when
    the runtime is over, because Bubblewrap's first process waits for both. Raises bubblewrap.SandboxRefused
    and CredentialScanLimit.
    """
    argv = [bubblewrap.require(bwrap), "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    argv.extend(part for path in _SYSTEM if path.exists() for part in _show(path))
    argv.extend(part for path in _SETTINGS for part in ("--ro-bind-try", path, path))
    argv.extend(_programs(programs, (*programs, Path(sys.executable), named)))
    argv.extend(_project(workspace))
    argv.extend(("--bind", str(state), str(state), "--chdir", str(workspace), "--"))
    return (*argv, sys.executable, "-I", "-B", str(Path(advisor_relay.__file__).resolve()), str(gate), str(port))
