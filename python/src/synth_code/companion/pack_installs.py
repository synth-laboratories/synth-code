"""Installs the packs that approvals in the app switched on, beside the bridge's requests.

An approval is answered as soon as the runtime applied it. The install runs in a program of its own, once for each
effect, and ends with the bridge. An install that was cut off is finished by the next start of the bridge.
"""

from __future__ import annotations

import json
import logging
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

from synth_code_plugins._sdk.backend_process import BackendRefused

from ..client import Rejected
from ..plugin_commands import (
    ApprovedPack,
    PackInstall,
    approved_pack,
    environment_sealed,
    install_pack,
    unfinished_packs,
)
from ..process_group import signal_group

__all__ = ("ChildInstaller", "Installer", "PackInstalls")

_LOG = logging.getLogger(__name__)
_AT_ONCE = 3
_INSTALL_SECONDS = 240.0  # The build itself has 110 s; another session may hold the same pack for as long before.
_END_SECONDS = 5.0  # The time an ended install has to remove its half-built environment.
_READ_ERRORS = (Rejected, OSError, KeyError, ValueError, TypeError)


class Installer(Protocol):
    def install(self, approved: ApprovedPack) -> PackInstall:
        """Install APPROVED; it returns early once `close` was called."""

    def close(self) -> None:
        """End every install that runs, and start no other."""


class ChildInstaller:
    """Each install in a child process, so that closing the bridge can end it."""

    def __init__(self, command: Sequence[str] = (sys.executable, "-P", "-m", __name__),
                 seconds: float = _INSTALL_SECONDS) -> None:
        self._command, self._seconds = tuple(command), seconds
        self._lock = threading.Lock()
        self._children: set[subprocess.Popen[bytes]] = set()
        self._closed = False

    def install(self, approved: ApprovedPack) -> PackInstall:
        with self._lock:
            if self._closed:
                return _refused(approved, "Closed")
            try:
                child = subprocess.Popen(
                    [*self._command, approved.pack, approved.digest], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as error:
                return _refused(approved, type(error).__name__)
            self._children.add(child)
        try:
            said, _ = child.communicate(timeout=self._seconds)
        except subprocess.TimeoutExpired as error:
            _end(child)
            child.communicate()
            return _refused(approved, type(error).__name__)
        finally:
            with self._lock:
                self._children.discard(child)
        return _read(approved, said)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            children = tuple(self._children)
        for child in children:
            _end(child)


def _end(child: subprocess.Popen[bytes]) -> None:
    child.terminate()
    try:
        child.wait(timeout=_END_SECONDS)
    except subprocess.TimeoutExpired:
        signal_group(child.pid, signal.SIGKILL)
        child.wait()


def _refused(approved: ApprovedPack, cause: str) -> PackInstall:
    return PackInstall(approved.pack, refused=BackendRefused("plugin_backend_unavailable", "build", cause))


def _read(approved: ApprovedPack, said: bytes) -> PackInstall:
    try:
        answer = json.loads(said)
        if answer["environment"] is not None:
            return PackInstall(approved.pack, answer["environment"])
        refused = answer["refused"]
        return PackInstall(approved.pack, refused=BackendRefused(
            refused["code"], refused["stage"], refused["cause"], refused.get("detail"), refused.get("next_action")))
    except (ValueError, KeyError, TypeError) as error:
        return _refused(approved, type(error).__name__)


class PackInstalls:
    """The installs of one bridge, and what became of each."""

    def __init__(self, client: Any, installer: Installer, changed: Callable[[], None],
                 unfinished: Callable[[Any], list[tuple[str, ApprovedPack]]] = unfinished_packs) -> None:
        """CHANGED runs when an install ended, so that the app reads the conversation again."""
        self._client, self._installer, self._changed, self._unfinished = client, installer, changed, unfinished
        self._lock = threading.Lock()
        self._effects: dict[str, tuple[ApprovedPack, PackInstall | None]] = {}
        self._pool = ThreadPoolExecutor(max_workers=_AT_ONCE, thread_name_prefix="pack-install")
        self._closed = False

    def approve(self, client: Any, effect: str) -> None:
        """Start the install that the applied EFFECT asks for. The approval does not wait for it."""
        if (approved := approved_pack(client, effect)) is not None:
            self._start(effect, approved)

    def resume(self) -> None:
        """Finish, in the background, the installs that an earlier bridge left."""
        with self._lock:
            if not self._closed:
                self._pool.submit(self._resume)

    def words(self, effect: str) -> str:
        """`Installing econ`, `econ installed` or `econ cannot start: cannot find uv`; empty for another effect."""
        with self._lock:
            known = self._effects.get(effect)
        if known is None:
            return ""
        approved, ended = known
        if ended is None:
            return f"Installing {approved.pack}"
        # A person may have installed it from the list of plugins since.
        return f"{approved.pack} installed" if environment_sealed(approved) else ended.fault or f"{approved.pack} installed"

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._installer.close()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _start(self, effect: str, approved: ApprovedPack) -> None:
        with self._lock:
            if self._closed or effect in self._effects:
                return
            self._effects[effect] = (approved, None)
            self._pool.submit(self._install, effect, approved)

    def _install(self, effect: str, approved: ApprovedPack) -> None:
        try:
            ended = self._installer.install(approved)
        except Exception as error:  # noqa: BLE001 -- the row must not say `Installing` for good
            _LOG.exception("pack not installed: pack=%s", approved.pack)
            ended = _refused(approved, type(error).__name__)
        with self._lock:
            if self._closed:
                return
            self._effects[effect] = (approved, ended)
        self._changed()

    def _resume(self) -> None:
        try:
            left = self._unfinished(self._client)
        except _READ_ERRORS as error:
            _LOG.warning("unfinished packs not read: error=%s: %s", type(error).__name__, error)
            return
        for effect, approved in left:
            self._start(effect, approved)
        if left:
            self._changed()


def _stop(_signal: int, _frame: object) -> None:
    raise SystemExit(1)  # The build ends its own program and removes what it had written.


def main(pack: str, digest: str) -> None:
    signal.signal(signal.SIGTERM, _stop)
    done = install_pack(ApprovedPack(pack, digest))
    refused = None if done.refused is None else done.refused.payload()
    print(json.dumps({"environment": done.environment, "refused": refused}))


if __name__ == "__main__":
    main(*sys.argv[1:])
