"""Which Synth account is signed in, for the notebook process that may not open a connection.

The Studio worker holds no sign-in and has no network. The installed ``synth-code`` has both, and it
is what the terminal uses. So the worker starts it, and it answers with a mark of the account or
with why there is none. The sign-in stays in that process: nothing here reads it, passes it on or
keeps the answer. Each request asks again, so a sign-out or another account counts at once.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .edition import ACCOUNT_ENVIRONMENT
from .notebook_index_custody import AccountGap, PinReader, UnknownAccount
from .notebook_model_providers import is_offline
from .notebook_runtime import (
    RuntimeConfigError,
    _check_executable_file,
    _host_search_path,
    _normalize_forbidden,
)

__all__ = ("CHECK_SECONDS", "account_answer", "installed_account", "read_answer")

# Below the app's limit for one reply. The check is one start of the command and one free request.
CHECK_SECONDS = 10.0
_COMMAND = "synth-code"
_SCHEMA = "synth.notebook-index-account.v1"
_ANSWER_BYTES_MAX = 1024
_MARK = re.compile(r"acct-[0-9a-f]{32}")
_STANDARD_DIRECTORIES = ("/opt/homebrew/bin", "/usr/local/bin")
# Which sign-in the command reads, never a sign-in itself. A token in the environment is not passed on.
_ENVIRONMENT = ("LANG", "TMPDIR", *ACCOUNT_ENVIRONMENT)


def account_answer(account: str | None, gap: AccountGap | None = None) -> str:
    """The one line ``synth-code notebook index-account`` prints."""
    return json.dumps({"schema": _SCHEMA, "account": account, "gap": gap})


def read_answer(raw: bytes) -> PinReader:
    """Read that line. Anything else, such as the help text of an older command, is no account."""
    failed = UnknownAccount(AccountGap.COMMAND_FAILED)
    if len(raw) > _ANSWER_BYTES_MAX:
        return failed
    try:
        answer = json.loads(raw)
        if set(answer) != {"schema", "account", "gap"} or answer["schema"] != _SCHEMA:
            return failed
        if answer["gap"] is not None:
            return UnknownAccount(AccountGap(answer["gap"]))
        return answer["account"] if _MARK.fullmatch(answer["account"]) else failed
    except (TypeError, ValueError):
        return failed


def _candidates(home: Path, env: Mapping[str, str], standard: Sequence[str]) -> list[Path]:
    """Where the Mac app looks for the command, in its order: `CliBootstrap.resolve`."""
    bundled = [
        parent / "cli" / _COMMAND
        for parent in Path(__file__).resolve().parents
        if parent.name == "Resources" and parent.parent.name == "Contents"
    ]
    folders = [str(home / ".local/bin"), *standard, *_host_search_path(env).split(os.pathsep)]
    return [*bundled, *(Path(folder) / _COMMAND for folder in folders if folder)]


def installed_account(
    owner: Path, project_roots: tuple[Path, ...], *, env: Mapping[str, str] | None = None,
    seconds: float = CHECK_SECONDS, standard: Sequence[str] = _STANDARD_DIRECTORIES,
) -> PinReader:
    """Ask the installed command. Every failure is an ``UnknownAccount`` that says which one."""
    active = os.environ if env is None else env
    if is_offline(active):
        return UnknownAccount(AccountGap.OFFLINE)
    # Without this name the app was set up to stay apart from the owner's account.
    named = active.get("SYNTH_NOTEBOOK_HOST_HOME", "")
    if not named.startswith("/") or "\x00" in named or not Path(named).is_dir():
        return UnknownAccount(AccountGap.NOT_LINKED)
    home = Path(named).resolve()
    found = next((path for path in _candidates(home, active, standard) if os.path.lexists(path)), None)
    if found is None:
        return UnknownAccount(AccountGap.COMMAND_MISSING)
    try:
        # A program inside the project could name any account as the signed-in one.
        command = _check_executable_file(
            found, forbidden_roots=_normalize_forbidden((*project_roots, owner)), allow_any_safe_symlink=True
        )
    except RuntimeConfigError:
        return UnknownAccount(AccountGap.COMMAND_UNSAFE)
    child_env = {name: active[name] for name in _ENVIRONMENT if name in active}
    return _ask(command, {**child_env, "HOME": str(home), "PATH": "/usr/bin:/bin"}, owner, seconds)


def _ask(command: Path, env: Mapping[str, str], folder: Path, seconds: float) -> PinReader:
    try:
        child = subprocess.Popen(
            [str(command), "notebook", "index-account"], env=dict(env), cwd=folder, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        return UnknownAccount(AccountGap.COMMAND_FAILED)
    try:
        raw, _ = child.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        child.stdout.close()
        # Not killed: it may be renewing the sign-in, and a renewal cut off before it is saved signs
        # the owner out everywhere. Its own time limits end it.
        return UnknownAccount(AccountGap.TIMED_OUT)
    return read_answer(raw)
