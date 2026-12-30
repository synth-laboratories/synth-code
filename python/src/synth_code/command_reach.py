"""What a command may read when it is kept in the project: in a turn that a Manager message started (owner, 2026-12-24),
and always when the person put everything outside the project off limits (`project_rules`, SUB-1533).

It reads the project, its own temporary folder, the system and installed tools: not the parent
folder, another project or anything else in home. Credential files stay closed, as for any command.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = ("ENVIRONMENT", "NOTE", "OWNER_NOTE", "LinuxReach", "linked_prefixes", "linux_reach", "mac_closed", "mac_opened", "mac_rules", "noted", "tool_directories")

# Home stays closed, and git stops when it may not read its global settings: they can hold tokens.
ENVIRONMENT: Final = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_COUNT": "1",
                      "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": "/dev/null"}
NOTE: Final = ("Note: a Manager message started this turn, so this command can read only the project, "
               "its temporary folder and installed tools.")
OWNER_NOTE: Final = ("Note: everything outside this project is off limits, so this command can read only the project, "
                     "its temporary folder and installed tools.")
# Where people's toolchains live in home. Their credential files stay closed by the usual rules.
_HOME_TOOLS: Final = (".elan", ".rustup", ".cargo/bin", ".pyenv", ".local/bin", ".local/lib",
                      ".local/share/uv/python", ".local/share/mise/installs", ".asdf/installs", "miniconda3",
                      "miniforge3", "anaconda3", ".nvm/versions", ".volta", ".bun/bin", ".deno/bin", ".opam",
                      ".ghcup", ".julia", "Library/Python", "Library/texlive",
                      # Cargo stops without its settings, and builds from the packages it has downloaded.
                      ".cargo/config.toml", ".cargo/config", ".cargo/registry")
_MAC_SYSTEM: Final = ("/System", "/usr", "/bin", "/sbin", "/Library", "/Applications", "/opt",
                      "/private/etc", "/private/var/db", "/private/var/select", "/dev")
# Data that lives among the system's folders: the user's disk under its other name, and package databases.
_MAC_CLOSED: Final = ("/System/Volumes/Data", "/opt/homebrew/var", "/usr/local/var")
_LINUX_SYSTEM: Final = frozenset(("usr", "bin", "sbin", "lib", "lib32", "lib64", "libx32", "etc", "opt",
                                  "nix", "dev", "proc", "sys"))
# Already replaced with empty tmpfs by ``bubblewrap._disk()``, which then re-binds approved
# targets (such as ``/run/systemd/resolve/stub-resolv.conf`` when network=True).
_LINUX_DISK_PRIVATE: Final = frozenset(("run", "tmp"))
# Installed data outside the system's folders: LaTeX's formats and font maps.
_LINUX_DATA: Final = (Path("/var/lib/texmf"),)


# Seatbelt asks a rule on the exact operation before one on ``file-read*``, so an allow names them all.
_READ: Final = "file-read* file-read-data file-read-xattr"
_ALLOW: Final = f"allow {_READ}"


def tool_directories(home: Path) -> tuple[Path, ...]:
    """The tool folders and settings in HOME, and this Synth Code's own interpreter and package.

    Never a folder that holds HOME: that would open all of it.
    """
    places = (*(home / name for name in _HOME_TOOLS), Path(sys.prefix), Path(sys.base_prefix),
              Path(__file__).parent)
    real = (place.resolve() for place in places if place.exists())
    return tuple(dict.fromkeys(place for place in real if not home.is_relative_to(place)))


def noted(program: list[str], note: str) -> list[str]:
    """PROGRAM, saying first on standard error why other files are closed to it."""
    return ["/bin/sh", "-c", 'printf "%s\\n" "$0" >&2; exec "$@"', note, *program]


def mac_rules(workspace: Path, home: Path, outputs: Path | None, params: dict[str, Path], shown: Sequence[Path] = ()) -> str:
    """Seatbelt rules to put before the credential rules, which still close what they name.

    Size and dates stay visible, so paths resolve; contents and folder listings do not.
    SHOWN are more places to open.
    """
    opened = (workspace, *tool_directories(home), *((outputs,) if outputs is not None else ()), *shown)
    params.update({f"r{i}": path for i, path in enumerate(opened)})
    return ('(deny file-read-data file-read-xattr (subpath "/"))\n'
            f'({_ALLOW} (literal "/") '
            + " ".join(f'(subpath "{place}")' for place in _MAC_SYSTEM) + ")\n"
            "(deny file-read-data file-read-xattr "
            + " ".join(f'(subpath "{place}")' for place in _MAC_CLOSED) + ")\n"
            f"({_ALLOW} "
            + " ".join(f'(subpath (param "r{i}"))' for i in range(len(opened))) + ")\n")


def mac_closed(rules: str) -> str:
    """RULES that close folders, on the operations that :func:`mac_rules` opens: these come first otherwise."""
    return rules.replace("(deny file-read*", f"(deny {_READ}")


def mac_opened(rules: str) -> str:
    """RULES that open a folder in one that :func:`mac_closed` closed."""
    return rules.replace("(allow file-read*", f"({_ALLOW}")


def linked_prefixes(python: Path) -> list[Path]:
    """Names of the base Python that must also resolve inside Bubblewrap."""
    # A copied interpreter has no symlink chain, but its pyvenv.cfg can still
    # name an alias of the base directory (e.g. uv's minor-version link).
    base = Path(sys.base_prefix)
    prefixes = [base] if base != base.resolve() else []
    hop = python.absolute()
    for _ in range(8):
        if not hop.is_symlink():
            break
        hop = (hop.parent / os.readlink(hop)).absolute()
        prefix = hop.parent.parent
        if prefix != prefix.resolve() and prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes


@dataclass(frozen=True, slots=True)
class LinuxReach:
    """The folders that a command finds empty, and the ones in them that it sees again."""

    emptied: tuple[Path, ...]
    opened: tuple[Path, ...]

    def mounts(self) -> list[str]:
        """Bubblewrap arguments to put after the view of the whole disk and before everything it closes."""
        # Recreate a hidden uv version link only to an already admitted prefix.
        # A second bind would give the interpreter a route around file masks.
        links = []
        for alias in linked_prefixes(Path(sys.executable)):
            target = alias.resolve()
            if target in self.opened and not self.leaves(alias):
                links.extend(("--symlink", str(target), str(alias)))
        return [*(part for place in self.emptied for part in ("--tmpfs", str(place))),
                *(part for place in self.opened for part in ("--ro-bind", str(place), str(place))), *links]

    def leaves(self, path: Path) -> bool:
        """Whether PATH, or something in it, is still there. Closing another would only tell its name."""
        return (not any(path.is_relative_to(place) for place in self.emptied)
                or any(path.is_relative_to(place) or place.is_relative_to(path) for place in self.opened))


def linux_reach(workspace: Path, home: Path, *, root: Path = Path("/"), shown: Sequence[Path] = ()) -> LinuxReach:
    """Every folder of the root that is not the system's is empty but for the project, the tools and SHOWN."""
    skip = _LINUX_SYSTEM | _LINUX_DISK_PRIVATE
    emptied = sorted(place for place in root.iterdir()
                     if place.name not in skip and place.is_dir() and not place.is_symlink())
    data = (place for place in _LINUX_DATA if place.is_dir())
    return LinuxReach(tuple(emptied), (workspace, *tool_directories(home), *data, *shown))
