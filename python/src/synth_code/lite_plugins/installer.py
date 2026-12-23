"""Install and remove the Lite plugins from the copy inside this package.

Every file is checked against ``pins`` as it is read, and the checked bytes are the ones
written. A change builds a new folder beside the old one and swaps the two in one step, so a
stopped install leaves the old folder. Records live in each workspace and are never touched here.
The version that was replaced stays beside the new one. So does a folder that the owner changed,
or one from before the command was renamed, under a name the owner is told.
"""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import shlex
import shutil
import sys
import tempfile
from collections.abc import Iterator, Mapping
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath

from .access import Access, AccessUnreadable
from .discovery import COMMAND, COMMAND_BEFORE_RENAME, LITE_PLUGINS, default_prefix
from .earlier import CONTROLLER, EarlierInstall, NoReleaseHadThis, read_earlier
from .exchange import Exchange, NotInOneStep, exchange
from .package import BUNDLED, Package, folders, sha

__all__ = [
    "InstallCode", "LiteInstallRefused", "PluginState", "Receipt", "access_added", "changed_files", "declined_path",
    "install", "launcher_runs", "locked", "naming_write_failures", "previous_path", "read_folder", "refuse_other_files", "remove", "replace_folder",
    "states", "swap", "target_prefix",
]

RECEIPT = "receipt.json"
RECEIPT_SCHEMA = "synth.lite-install.v1"
RECEIPT_BYTES_MAX = 65_536
RENAMED = json.dumps({
    "error": "command_renamed",
    "next": f"Run {COMMAND}. The command `{COMMAND_BEFORE_RENAME}` belongs to the Synth platform.",
})


class InstallCode(StrEnum):
    PACKAGE_CHANGED = "lite_package_changed"
    INSTALL_CHANGED = "lite_install_changed"
    FOLDER_NOT_OURS = "lite_folder_not_ours"
    FOLDER_BEFORE_RENAME = "lite_folder_before_rename"
    RECEIPT_INVALID = "lite_receipt_invalid"
    IN_USE = "lite_install_in_use"
    NOT_INSTALLED = "not_installed"
    NEEDS_ACCESS = "lite_needs_access"
    NO_EARLIER_VERSION = "lite_no_earlier_version"
    NOT_WRITTEN = "lite_not_written"
    NO_HOME = "lite_home_missing"


class LiteInstallRefused(ValueError):
    """An install or removal that changed nothing."""

    def __init__(self, code: InstallCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code


class PluginState(StrEnum):
    INSTALLED = "installed"
    NOT_INSTALLED = "not_installed"
    CHANGED = "changed"
    OTHER_VERSION = "other_version"


@dataclass(frozen=True, slots=True)
class Receipt:
    plugins: Mapping[str, str]
    files: Mapping[str, str]

    def encode(self) -> bytes:
        body = {"schema": RECEIPT_SCHEMA, "plugins": dict(self.plugins), "files": dict(self.files)}
        return json.dumps(body, indent=2, sort_keys=True).encode() + b"\n"

    @classmethod
    def decode(cls, raw: bytes) -> Receipt:
        try:
            body = json.loads(raw)
        except ValueError as error:
            raise _bad_receipt("it is not JSON") from error
        if not isinstance(body, dict) or set(body) != {"schema", "plugins", "files"} or body["schema"] != RECEIPT_SCHEMA:
            raise _bad_receipt("it has another shape")
        plugins, files = body["plugins"], body["files"]
        for table in (plugins, files):
            if not isinstance(table, dict) or not all(isinstance(value, str) for value in table.values()):
                raise _bad_receipt("a digest is not text")
        if not set(plugins) <= set(LITE_PLUGINS):
            raise _bad_receipt("it names an unknown plugin")
        if any(PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts for name in files):
            raise _bad_receipt("a file is outside the folder")
        return cls(plugins, files)


def _bad_receipt(why: str) -> LiteInstallRefused:
    return LiteInstallRefused(InstallCode.RECEIPT_INVALID, f"The install receipt cannot be used: {why}")


def target_prefix(environ: Mapping[str, str]) -> Path:
    if named := environ.get("SYNTH_RESEARCH_HOME", "").strip():
        return Path(named)
    home = Path(environ.get("HOME", "").strip())
    if not home.is_absolute():
        raise LiteInstallRefused(InstallCode.NO_HOME, "HOME is not set, so there is no folder to install into")
    return default_prefix(home)


def interpreter() -> Path:
    """This Python, by the path that still works after Synth Code updates itself."""
    from ..installer import _root

    current, running = _root() / "current", Path(sys.executable)
    if current.is_symlink() and running.is_relative_to(release := current.resolve()):
        return current / running.relative_to(release)
    return running


def launcher_runs(prefix: Path) -> bool:
    """Whether the Python that the installed command starts is still there."""
    words = shlex.split((prefix / "bin" / COMMAND).read_text(encoding="utf-8").splitlines()[-1])
    return len(words) > 1 and os.access(words[1], os.X_OK)


def _launcher(prefix: Path) -> bytes:
    run = shlex.join([str(interpreter()), "-I", "-B", str(prefix / "cli" / COMMAND)])
    return (
        "#!/bin/sh\n"
        f'if [ "${{0##*/}}" != {COMMAND} ]; then printf "%s\\n" {shlex.quote(RENAMED)}; exit 2; fi\n'
        f'exec {run} "$@"\n'
    ).encode()


def read_folder(prefix: Path) -> Receipt | EarlierInstall | None:
    """What this folder holds, or None when nothing is there."""
    if prefix.is_symlink() or (prefix.exists() and not prefix.is_dir()):
        raise LiteInstallRefused(InstallCode.FOLDER_NOT_OURS, f"{prefix} is not a plain folder")
    if not prefix.exists() or not any(prefix.iterdir()):
        return None
    receipt = prefix / RECEIPT
    if receipt.is_symlink() or not receipt.is_file():
        try:
            earlier = read_earlier(prefix)
        except NoReleaseHadThis as error:
            raise LiteInstallRefused(
                InstallCode.FOLDER_NOT_OURS,
                f"{error.name} in {prefix} is not a file of any release. Move it away, then install again.",
            ) from error
        if earlier is not None:
            return earlier
        raise LiteInstallRefused(
            InstallCode.FOLDER_NOT_OURS,
            f"{prefix} was not made by this command. Move it away, then install again. Records in your workspaces stay.",
        )
    with receipt.open("rb") as stream:
        raw = stream.read(RECEIPT_BYTES_MAX + 1)
    if len(raw) > RECEIPT_BYTES_MAX:
        raise _bad_receipt("it is too large")
    return Receipt.decode(raw)


def _matches(prefix: Path, name: str, digest: str) -> bool:
    path = prefix / name
    return path.resolve() == path and path.is_file() and sha(path.read_bytes()) == digest


def changed_files(prefix: Path, receipt: Receipt) -> frozenset[str]:
    root = prefix.resolve()
    return frozenset(name for name, digest in receipt.files.items() if not _matches(root, name, digest))


def states(prefix: Path, package: Package = BUNDLED) -> dict[str, PluginState]:
    """What is installed, after reading every installed file again."""
    receipt = read_folder(prefix)
    if receipt is None:
        return dict.fromkeys(LITE_PLUGINS, PluginState.NOT_INSTALLED)
    if isinstance(receipt, EarlierInstall):
        return {name: PluginState.OTHER_VERSION if name in receipt.plugins else PluginState.NOT_INSTALLED for name in LITE_PLUGINS}
    changed = changed_files(prefix, receipt)

    def state(plugin: str) -> PluginState:
        if plugin not in receipt.plugins:
            return PluginState.NOT_INSTALLED
        if any(name.startswith((*folders(plugin), "bin/")) for name in changed):
            return PluginState.CHANGED
        same = receipt.plugins[plugin] == package.digest(plugin)
        return PluginState.INSTALLED if same else PluginState.OTHER_VERSION

    return {plugin: state(plugin) for plugin in LITE_PLUGINS}


def _pinned_bytes(package: Package, name: str) -> bytes:
    try:
        data = (package.source / name).read_bytes()
    except OSError as error:
        raise LiteInstallRefused(InstallCode.PACKAGE_CHANGED, f"This Synth Code has no readable {name}") from error
    if sha(data) != package.pins[name]:
        raise LiteInstallRefused(InstallCode.PACKAGE_CHANGED, f"{name} in this Synth Code is not the released file")
    return data


def _approved(prefix: Path, found: Receipt | EarlierInstall, manifest: str) -> Access:
    """The access a plugin had when its owner installed it."""
    if isinstance(found, Receipt) and not (manifest in found.files and _matches(prefix.resolve(), manifest, found.files[manifest])):
        raise AccessUnreadable("the installed manifest was changed")
    return Access.decode((prefix / manifest).read_bytes())


def access_added(prefix: Path, found: Receipt | EarlierInstall, plugins: AbstractSet[str], package: Package) -> dict[str, str]:
    """What this package's version of each plugin needs beyond the installed one. Nothing for a plugin that needs no more."""
    needs: dict[str, str] = {}
    for plugin in sorted(plugins):
        manifest = f"plugins/{plugin}-lite/plugin.json"
        try:
            added = Access.decode(_pinned_bytes(package, manifest)).beyond(_approved(prefix, found, manifest))
        except AccessUnreadable:
            added = ("an access check",)
        if added:
            needs[plugin] = ", ".join(added)
    return needs


def _write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


def _build(stage: Path, prefix: Path, plugins: frozenset[str], package: Package) -> None:
    contents = {name: _pinned_bytes(package, name) for plugin in sorted(plugins) for name in package.files(plugin)}
    launcher = f"bin/{COMMAND}"
    contents[launcher] = _launcher(prefix)
    for name, data in contents.items():
        _write(stage / name, data, 0o700 if name == launcher else 0o600)
    receipt = Receipt(
        {plugin: package.digest(plugin) for plugin in sorted(plugins)},
        {name: sha(data) for name, data in contents.items()},
    )
    _write(stage / RECEIPT, receipt.encode(), 0o600)


def _build_from_installed(stage: Path, prefix: Path, plugins: frozenset[str], found: Receipt) -> None:
    """The same folder with only these plugins. Their files, version and access stay as they are."""
    launcher = f"bin/{COMMAND}"
    wanted = (launcher, *(folder for plugin in sorted(plugins) for folder in folders(plugin)))
    files = {name: digest for name, digest in found.files.items() if name.startswith(wanted)}
    for name in files:
        if (prefix / name).is_file():
            _write(stage / name, (prefix / name).read_bytes(), 0o700 if name == launcher else 0o600)
    if _carries_controller(prefix):
        shutil.copy2(prefix / CONTROLLER, stage / CONTROLLER, follow_symlinks=False)
    _write(stage / RECEIPT, Receipt({plugin: found.plugins[plugin] for plugin in sorted(plugins)}, files).encode(), 0o600)


def _carries_controller(prefix: Path) -> bool:
    controller = prefix / CONTROLLER
    return controller.is_file() and not controller.is_symlink()


def refuse_other_files(prefix: Path, receipt: Receipt, carried: frozenset[str] = frozenset({CONTROLLER})) -> None:
    known = {*receipt.files, RECEIPT, *carried}
    for path in prefix.rglob("*"):
        inside = path.relative_to(prefix)
        if (path.is_symlink() or path.is_file()) and "__pycache__" not in inside.parts and inside.as_posix() not in known:
            raise LiteInstallRefused(InstallCode.FOLDER_NOT_OURS, f"{inside} was added to {prefix}. Move it away first.")


@contextmanager
def locked(prefix: Path) -> Iterator[None]:
    prefix.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (prefix.parent / f".{prefix.name}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise LiteInstallRefused(InstallCode.IN_USE, "Another command is changing the Lite plugins") from error
        yield


def previous_path(prefix: Path) -> Path:
    """Where the version before this one is."""
    return prefix.with_name(f".{prefix.name}-previous")


def declined_path(prefix: Path) -> Path:
    """The version of this package that the owner went back from."""
    return prefix.with_name(f".{prefix.name}-declined")


@contextmanager
def naming_write_failures(prefix: Path) -> Iterator[None]:
    """Say which file could not be written, and why, to the person who asked for the change."""
    try:
        yield
    except OSError as error:
        raise LiteInstallRefused(InstallCode.NOT_WRITTEN, f"{error.filename or prefix} cannot be written: {error.strerror}") from error


def _backup_path(prefix: Path) -> Path:
    names = (f"{prefix.name}-old" + (f"-{number}" if number > 1 else "") for number in itertools.count(1))
    return next(path for name in names if not os.path.lexists(path := prefix.with_name(name)))


def swap(new: Path, prefix: Path, spare: Path, *, by: Exchange = exchange, in_one_step: bool = False) -> Path:
    """Put NEW in the place of PREFIX and return where the old folder is now.

    Where the file system has no such step, two renames do it for a person who asked. Between
    them the folder is away, so a change nobody asked for does not take that way.
    """
    if by(new, prefix):
        return new
    if in_one_step:
        raise NotInOneStep
    prefix.rename(spare)
    try:
        new.rename(prefix)
    except OSError:
        spare.rename(prefix)
        raise
    return spare


def _keep_previous(old: Path, prefix: Path, aside: Path) -> None:
    previous = previous_path(prefix)
    if previous.exists():
        previous.rename(aside / "older")
    old.rename(previous)


def replace_folder(
    prefix: Path, plugins: frozenset[str], found: Receipt | EarlierInstall | None, package: Package, *, by: Exchange = exchange, in_one_step: bool = False,
) -> Path | None:
    """Swap the folder for one with these plugins, at least one; return where a folder that has files of its owner went."""
    assert plugins, "a folder without plugins is removed, not replaced"
    carried = _carries_controller(prefix)
    if isinstance(found, Receipt):
        refuse_other_files(prefix, found)
    aside = Path(tempfile.mkdtemp(prefix=f".{prefix.name}-", dir=prefix.parent))
    try:
        _build(aside / "new", prefix, plugins, package)
        if carried:
            shutil.copy2(prefix / CONTROLLER, aside / "new" / CONTROLLER, follow_symlinks=False)
        if found is None:
            (aside / "new").rename(prefix)
            return None
        owned = isinstance(found, EarlierInstall) or bool(changed_files(prefix, found))
        old = swap(aside / "new", prefix, aside / "old", by=by, in_one_step=in_one_step)
        if owned:
            kept = _backup_path(prefix)
            old.rename(kept)
            return kept
        if any(digest != package.digest(plugin) for plugin, digest in found.plugins.items()):
            _keep_previous(old, prefix, aside)
        return None
    finally:
        shutil.rmtree(aside)


def install(plugins: frozenset[str], prefix: Path, *, package: Package = BUNDLED) -> Path | None:
    """Install these plugins, and bring those already there to this version.

    Naming a plugin approves the access it has now. One that is there, needs more and is not
    named refuses the whole install, because the plugins share files and have one version.
    Returns where the old folder is now, when it had changes or was from before the rename.
    """
    prefix = prefix.absolute()
    with naming_write_failures(prefix), locked(prefix):
        found = read_folder(prefix)
        already = frozenset(found.plugins) if found is not None else frozenset()
        if found is not None and (needs := access_added(prefix, found, already - plugins, package)):
            named = " ".join(name for name in LITE_PLUGINS if name in plugins or name in needs)
            said = "; ".join(f"{plugin} now needs {what}" for plugin, what in needs.items())
            raise LiteInstallRefused(InstallCode.NEEDS_ACCESS, f"{said}. Run `synth-code lite install {named}`.")
        kept = replace_folder(prefix, already | plugins, found, package)
        declined_path(prefix).unlink(missing_ok=True)
        return kept


def _discard(folder: Path, aside: Path) -> None:
    if folder.exists():
        folder.rename(aside / folder.name)


def remove(plugins: frozenset[str], prefix: Path) -> None:
    """Remove these plugins, and the earlier version too, so that going back cannot bring one again."""
    prefix = prefix.absolute()
    with naming_write_failures(prefix), locked(prefix):
        found = read_folder(prefix)
        if isinstance(found, EarlierInstall):
            raise LiteInstallRefused(
                InstallCode.FOLDER_BEFORE_RENAME,
                f"{prefix} holds a program from before the command was renamed. Install a plugin first, or delete the folder.",
            )
        installed = frozenset(found.plugins) if found is not None else frozenset()
        if missing := sorted(plugins - installed):
            raise LiteInstallRefused(InstallCode.NOT_INSTALLED, f"{', '.join(missing)} is not installed in {prefix}")
        assert found is not None, "a plugin is installed"
        left = installed - plugins
        refuse_other_files(prefix, found, frozenset({CONTROLLER}) if left else frozenset())
        aside = Path(tempfile.mkdtemp(prefix=f".{prefix.name}-", dir=prefix.parent))
        try:
            if left:
                _build_from_installed(aside / "new", prefix, left, found)
                swap(aside / "new", prefix, aside / "old")
            else:
                _discard(prefix, aside)
            _discard(previous_path(prefix), aside)
            declined_path(prefix).unlink(missing_ok=True)
        finally:
            shutil.rmtree(aside)
