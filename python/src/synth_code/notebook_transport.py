"""Offline boundaries for the private, single-request Python processes."""

from __future__ import annotations

import sys

__all__ = ("is_offline_process", "offline")

_OFFLINE_HOOK_INSTALLED = False


def _deny_socket(event: str, args: tuple) -> None:
    if event.startswith("socket."):
        raise PermissionError("offline_notebook")


def is_offline_process() -> bool:
    """Return whether ``offline()`` has installed the process-wide socket audit hook."""
    return _OFFLINE_HOOK_INSTALLED


def offline() -> None:
    # Never install a process-wide hook in the shared CLI or coding companion.
    # This is an additional guard for the trusted, short-lived notebook router.
    # Untrusted tool processes require independent kernel confinement.
    global _OFFLINE_HOOK_INSTALLED
    sys.addaudithook(_deny_socket)
    _OFFLINE_HOOK_INSTALLED = True
