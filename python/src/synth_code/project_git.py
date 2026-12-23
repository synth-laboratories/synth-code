"""The one way Synth Code runs git.

A project folder is not trusted, and its git configuration can name programs and other folders.
:func:`opened` therefore never lets git read that configuration: each use gets a private git folder
with settings written here, and borrows only the project's history, index and branch names. The
commands are the closed list :class:`GitRead`, and git inherits no environment. On macOS it also
runs in a sandbox where it can start nothing but itself and write nothing.

:class:`OwnRepository` is for a repository that Synth Code made and commits to. It refuses to run
when the configuration holds a setting that neither git nor a plain remote writes.

``tests/test_project_git.py`` fails when another module names git as a program.
"""

from __future__ import annotations

import os
import re
import select
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Final

from .limits import LIMITS

__all__ = ("GitCode", "GitRead", "GitRefused", "GitReply", "GitStage", "OwnRepository", "ProjectRepository", "opened")


class GitCode(StrEnum):
    NOT_A_REPOSITORY = "git_not_a_repository"
    MISSING = "git_missing"
    SANDBOX_MISSING = "git_sandbox_missing"
    START_FAILED = "git_start_failed"
    TIMED_OUT = "git_timed_out"
    EXITED = "git_exited"
    LINKED = "git_folder_linked"
    OTHER_OWNER = "git_folder_other_owner"
    POINTER_INVALID = "git_folder_pointer_invalid"
    HEAD_INVALID = "git_head_invalid"
    SETTING_REFUSED = "git_setting_refused"


class GitStage(StrEnum):
    LOCATE = "locate"
    SETTINGS = "settings"
    RUN = "run"


class GitRefused(RuntimeError):
    def __init__(self, code: GitCode, stage: GitStage, cause: str, *, status: int | None = None) -> None:
        super().__init__(f"{code.value} at {stage.value}: {cause}")
        self.code = code
        self.stage = stage
        self.cause = cause
        self.status = status


class GitRead(Enum):
    """Every git command that a project folder can receive. Submodules are never entered."""

    LIST_FILES = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    IS_TRACKED = ("ls-files", "--error-unmatch")
    HEAD = ("rev-parse", "--verify", "HEAD")
    HEAD_COMMIT = ("rev-parse", "--verify", "HEAD^{commit}")
    BRANCH = ("symbolic-ref", "--short", "HEAD")
    TREE_ENTRY = ("ls-tree", "-z")
    COMMITTED_PATHS = ("ls-tree", "-r", "-z", "--name-only", "HEAD")
    OBJECT_SIZE = ("cat-file", "-s")
    BLOB = ("cat-file", "blob")
    STATUS = ("status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=all")
    DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=3", "--ignore-submodules=all")
    CHANGED_PATHS = ("diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "--ignore-submodules=all", "HEAD")


@dataclass(frozen=True, slots=True)
class GitReply:
    status: int
    output: bytes
    truncated: bool


# macOS keeps a launcher at /usr/bin/git that starts one of the first two. The sandbox lets git
# start only itself, so the real program comes first.
_PROGRAMS: Final = (
    (
        Path("/Library/Developer/CommandLineTools/usr/bin/git"),
        Path("/Applications/Xcode.app/Contents/Developer/usr/bin/git"),
        Path("/usr/bin/git"),
    )
    if sys.platform == "darwin"
    else (Path("/usr/bin/git"), Path("/usr/local/bin/git"), Path("/bin/git"))
)
_SANDBOX: Final = Path("/usr/bin/sandbox-exec")
_PROFILE: Final = "\n".join((
    "(version 1)",
    "(deny default)",
    *(f'(allow process-exec (literal "{program}"))' for program in _PROGRAMS),
    "(allow sysctl-read)",
    "(allow file-read-metadata)",
    '(allow file-read* (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share")',
    '  (literal "/usr/bin/git") (subpath "/Library/Developer/CommandLineTools")',
    '  (subpath "/Applications/Xcode.app/Contents/Developer")',
    '  (subpath "/private/var/db/xcode_select_link") (subpath "/Library/Preferences")',
    '  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))',
    '(allow file-write-data (literal "/dev/null"))',
))
_ENVIRONMENT: Final[Mapping[str, str]] = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/var/empty",
    "LANG": "C",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
}
_FLAGS: Final = ("--literal-pathspecs", "--no-pager")

_POINTER_BYTES_MAX: Final = LIMITS.project_git_pointer_bytes_max
_SETTINGS_BYTES_MAX: Final = LIMITS.project_git_settings_bytes_max
_SETTINGS_SECONDS: Final = LIMITS.project_git_settings_seconds
_HEAD: Final = re.compile(rb"(?:ref: refs/[^\x00-\x20\x7f]+|[0-9a-f]{40}|[0-9a-f]{64})\n?")
_BOOLEANS: Final = {
    "true": "true", "yes": "true", "on": "true", "1": "true", "": "true",
    "false": "false", "no": "false", "off": "false", "0": "false",
}


def _switch(value: str | None) -> str | None:
    return "true" if value is None else _BOOLEANS.get(value.lower())


def _one_of(*allowed: str) -> Callable[[str | None], str | None]:
    return lambda value: value if value in allowed else None


# What git needs to read this repository's files correctly. Each value is checked before it is
# written to the private configuration; every other setting stays behind.
_CARRIED: Final[Mapping[str, Callable[[str | None], str | None]]] = {
    "core.repositoryformatversion": _one_of("0", "1"),
    "core.filemode": _switch,
    "core.ignorecase": _switch,
    "core.precomposeunicode": _switch,
    "core.symlinks": _switch,
    "extensions.objectformat": _one_of("sha1", "sha256"),
    "extensions.refstorage": _one_of("files", "reftable"),
}
_OWN_SETTINGS: Final = re.compile(
    r"core\.(?:bare|logallrefupdates)|user\.(?:name|email)|branch\..+\.(?:remote|merge|rebase)"
    r"|remote\..+\.(?:url|pushurl|fetch)|" + "|".join(re.escape(name) for name in _CARRIED)
)


@dataclass(frozen=True, slots=True)
class _Places:
    """Where a project keeps its git data. ``private`` and ``shared`` differ in a linked worktree."""

    root: Path
    private: Path
    shared: Path


def _program() -> Path:
    for program in _PROGRAMS:
        if program.is_file():
            return program
    raise GitRefused(GitCode.MISSING, GitStage.RUN, "no git at the system paths")


def _confined(readable: Sequence[Path]) -> list[str]:
    if sys.platform != "darwin":
        return []
    if not _SANDBOX.is_file():
        raise GitRefused(GitCode.SANDBOX_MISSING, GitStage.RUN, str(_SANDBOX))
    definitions = [part for index, place in enumerate(readable) for part in ("-D", f"place{index}={place}")]
    rules = [f'(allow file-read* (subpath (param "place{index}")))' for index in range(len(readable))]
    return [str(_SANDBOX), *definitions, "-p", "\n".join((_PROFILE, *rules))]


def _spawn(
    arguments: Sequence[str], *, stage: GitStage, folder: Path, environment: Mapping[str, str],
    seconds: float, bytes_max: int, readable: Sequence[Path] | None, flags: Sequence[str] = (),
    errors: int = subprocess.DEVNULL,
) -> GitReply:
    """Start git once and read at most ``bytes_max``. ``readable`` is None only for our own repository."""
    launcher = [] if readable is None else _confined(readable)
    try:
        process = subprocess.Popen(
            [*launcher, str(_program()), *_FLAGS, *flags, *arguments], cwd=folder, env={**_ENVIRONMENT, **environment},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors,
        )
    except OSError as error:
        raise GitRefused(GitCode.START_FAILED, stage, f"errno {error.errno}") from error
    deadline = time.monotonic() + seconds
    kept = bytearray()
    with process:
        assert process.stdout is not None
        try:
            while len(kept) <= bytes_max:
                if not select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))[0]:
                    raise GitRefused(GitCode.TIMED_OUT, stage, f"{arguments[0]} ran past {seconds} s")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                kept += chunk
            truncated = len(kept) > bytes_max
            if truncated:
                process.kill()
            status = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            raise GitRefused(GitCode.TIMED_OUT, stage, f"{arguments[0]} did not end in {seconds} s") from error
        finally:
            if process.poll() is None:
                process.kill()
    return GitReply(status, bytes(kept[:bytes_max]), truncated)


def _settings(shared: Path, *, confined: bool) -> dict[str, str | None]:
    """The repository's own settings, read by git as data and without following an include."""
    file = shared / "config"
    if not file.is_file():
        return {}
    reply = _spawn(
        ("config", "--file", str(file), "--no-includes", "--null", "--list"), stage=GitStage.SETTINGS,
        folder=Path("/"), environment={}, seconds=_SETTINGS_SECONDS, bytes_max=_SETTINGS_BYTES_MAX,
        readable=(shared,) if confined else None,
    )
    if reply.status or reply.truncated:
        raise GitRefused(GitCode.SETTING_REFUSED, GitStage.SETTINGS, "config unreadable", status=reply.status)
    found: dict[str, str | None] = {}
    for entry in reply.output.decode("utf-8", errors="replace").split("\0"):
        name, separator, value = entry.partition("\n")
        if name:
            found[name] = value if separator else None
    return found


def _pointer(file: Path) -> str:
    try:
        descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, f"{file.name}: errno {error.errno}") from error
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, f"{file.name} is not a file")
        data = stream.read(_POINTER_BYTES_MAX + 1)
    text = os.fsdecode(data).strip()
    if len(data) > _POINTER_BYTES_MAX or not text or "\0" in text:
        raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, f"{file.name} names no folder")
    return text


def _folder(base: Path, target: str) -> Path:
    try:
        found = (base / target).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, "the named folder is missing") from error
    if not found.is_dir():
        raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, "the named place is not a folder")
    return found


def _points_back(entry: Path, private: Path) -> bool:
    """Whether a git folder outside the project names this project as its own."""
    if os.path.lexists(private / "gitdir"):
        return (private / _pointer(private / "gitdir")).resolve() == entry
    work_tree = _settings(private, confined=True).get("core.worktree")
    return work_tree is not None and (private / work_tree).resolve() == entry.parent


def _locate(root: Path, user: int) -> _Places:
    entry = root / ".git"
    try:
        kind = entry.lstat().st_mode
    except OSError as error:
        raise GitRefused(GitCode.NOT_A_REPOSITORY, GitStage.LOCATE, "no .git here") from error
    if stat.S_ISLNK(kind):
        raise GitRefused(GitCode.LINKED, GitStage.LOCATE, ".git is a link")
    if stat.S_ISDIR(kind):
        private = shared = entry
        if os.path.lexists(entry / "commondir"):
            raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, "commondir in a main git folder")
    else:
        marker, _, target = _pointer(entry).partition(":")
        if marker != "gitdir":
            raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, ".git names no folder")
        private = _folder(root, target.strip())
        if not _points_back(entry, private):
            raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, "the git folder belongs to another project")
        shared = private
        if os.path.lexists(private / "commondir"):
            shared = _folder(private, _pointer(private / "commondir"))
            if private.parent != shared / "worktrees":
                raise GitRefused(GitCode.POINTER_INVALID, GitStage.LOCATE, "commondir names another repository")
    if not os.path.lexists(private / "HEAD"):
        raise GitRefused(GitCode.NOT_A_REPOSITORY, GitStage.LOCATE, ".git has no HEAD")
    for place in {private, shared}:
        if place.stat().st_uid != user:
            raise GitRefused(GitCode.OTHER_OWNER, GitStage.LOCATE, "another user owns the git folder")
    for place, names in (
        (private, ("HEAD", "index")),
        (shared, ("config", "objects", "objects/info", "objects/pack", "refs", "packed-refs", "reftable")),
    ):
        for name in names:
            if (place / name).is_symlink():
                raise GitRefused(GitCode.LINKED, GitStage.LOCATE, f"{name} is a link")
    return _Places(root, private, shared)


def _write_private_folder(folder: Path, places: _Places) -> None:
    settings = _settings(places.shared, confined=True)
    values: dict[str, str] = {}
    for name, checked in _CARRIED.items():
        if name in settings:
            value = checked(settings[name])
            if value is None:
                raise GitRefused(GitCode.SETTING_REFUSED, GitStage.SETTINGS, name)
            values[name] = value
    lines = ["[core]", "\tquotepath = false"]
    for section in ("core", "extensions"):
        lines.append(f"[{section}]")
        lines += [f"\t{name.split('.')[1]} = {value}" for name, value in values.items() if name.startswith(section)]
    (folder / "config").write_text("\n".join(lines) + "\n", encoding="ascii")
    head = os.fsencode(_pointer(places.private / "HEAD"))
    if not _HEAD.fullmatch(head):
        raise GitRefused(GitCode.HEAD_INVALID, GitStage.LOCATE, "HEAD names neither a branch nor a commit")
    (folder / "HEAD").write_bytes(head + b"\n")
    (folder / "objects").mkdir()
    (folder / "info").mkdir()
    borrowed = {name: places.shared / name for name in ("refs", "packed-refs", "reftable")}
    borrowed["info/exclude"] = places.shared / "info" / "exclude"
    borrowed.update((shared.name, shared) for shared in places.private.glob("sharedindex.*"))
    for name, source in borrowed.items():
        if source.exists() and not source.is_symlink():
            (folder / name).symlink_to(source)


@dataclass(frozen=True, slots=True)
class ProjectRepository:
    """A project's repository, open for the reads of :class:`GitRead`."""

    _places: _Places
    _folder: Path

    def read(self, command: GitRead, *arguments: str, seconds: float, bytes_max: int) -> GitReply:
        places = self._places
        objects = places.shared / "objects"
        # An alternates file makes git read another repository's objects. Without a store, a
        # command that needs objects fails, and a listing still works.
        if os.path.lexists(objects / "info" / "alternates"):
            objects = self._folder / "objects"
        return _spawn(
            (*command.value, *arguments), stage=GitStage.RUN, folder=places.root, seconds=seconds,
            bytes_max=bytes_max, readable=(places.root, places.private, places.shared, self._folder),
            environment={
                "GIT_DIR": str(self._folder),
                "GIT_WORK_TREE": str(places.root),
                "GIT_INDEX_FILE": str(places.private / "index"),
                "GIT_OBJECT_DIRECTORY": str(objects),
            },
        )


@contextmanager
def opened(root: Path, *, user: int | None = None) -> Iterator[ProjectRepository]:
    """The repository whose work tree is ``root``; :class:`GitRefused` when it is not safe to read."""
    places = _locate(root.resolve(strict=True), os.geteuid() if user is None else user)
    with tempfile.TemporaryDirectory(prefix="synth-git-") as name:
        folder = Path(name).resolve(strict=True)
        _write_private_folder(folder, places)
        yield ProjectRepository(places, folder)


def _stamp(file: Path) -> tuple[int, ...]:
    """Changes whenever FILE is written or replaced."""
    try:
        facts = file.lstat()
    except FileNotFoundError:
        return ()
    return facts.st_dev, facts.st_ino, facts.st_size, facts.st_mtime_ns, facts.st_ctime_ns


@lru_cache(maxsize=1)
def _check_own_settings(folder: Path, stamp: tuple[int, ...]) -> None:
    """Refuse a setting that Synth Code does not write. Read again only when STAMP differs; a refusal is not kept."""
    for name in _settings(folder, confined=False):
        if not _OWN_SETTINGS.fullmatch(name):
            raise GitRefused(GitCode.SETTING_REFUSED, GitStage.SETTINGS, name)


@dataclass(frozen=True, slots=True)
class OwnRepository:
    """A repository that Synth Code made, with one fixed author."""

    root: Path
    author: str
    email: str

    def run(self, *arguments: str, seconds: float, bytes_max: int = _SETTINGS_BYTES_MAX) -> bytes:
        folder = self.root / ".git"
        if arguments[0] != "init":
            if folder.is_symlink() or not folder.is_dir():
                raise GitRefused(GitCode.NOT_A_REPOSITORY, GitStage.LOCATE, "no git folder of our own")
            _check_own_settings(folder, _stamp(folder / "config"))
        with tempfile.TemporaryFile() as errors:
            reply = _spawn(
                arguments, stage=GitStage.RUN, folder=self.root, seconds=seconds, bytes_max=bytes_max,
                readable=None, flags=("-c", f"core.hooksPath={os.devnull}"), errors=errors.fileno(),
                environment={
                    "GIT_CEILING_DIRECTORIES": str(self.root.parent),
                    "GIT_AUTHOR_NAME": self.author, "GIT_AUTHOR_EMAIL": self.email,
                    "GIT_COMMITTER_NAME": self.author, "GIT_COMMITTER_EMAIL": self.email,
                },
            )
            errors.seek(0)
            detail = errors.read(_POINTER_BYTES_MAX).decode("utf-8", errors="replace").strip()
        if reply.status or reply.truncated:
            raise GitRefused(GitCode.EXITED, GitStage.RUN, f"{arguments[0]} exited {reply.status}: {detail}", status=reply.status)
        return reply.output
