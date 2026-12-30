"""The kernel filter of a confined Linux process: no Unix sockets, as in the Mac sandbox.

Making one is refused with "Operation not permitted". A connected pair (``socketpair``) stays allowed for
streams and packets, and refused for datagrams, whose ends can send to any address. A filter cannot read
an address, so it cannot tell the process's own sockets from another program's.

The rules hold for each way into the kernel: the machine's own calls, its 32-bit calls and x32. ``io_uring``
makes sockets without a call of its own, so it is not there.

This is all that stands between a command and the sockets of Docker, ssh-agent or D-Bus, which it can see. The ways round it:

- ``io_uring``: ``io_uring_setup`` answers that there is no such call, so ``IORING_OP_SOCKET`` has no ring to run on.
- 32-bit calls: ``socket`` and ``socketcall`` of that table are refused too, and every x32 number.
- A connected pair: the kernel connects it to nothing else.
- A descriptor: a command gets none that is a socket, but a panel's program its panel. Bubblewrap closes the others in the first
  process, and a new process namespace shows no process outside. Without a Unix socket none can be handed in later.

``tests/host_socket_ways.py`` tries each against a program that listens. Bubblewrap ends when a filter does not load, so the
command does not run. On a machine without a filter here each socket is closed by name (`bubblewrap.host_view`).
"""

from __future__ import annotations

import platform
import struct
import sys
from dataclasses import dataclass
from typing import Final

__all__ = ("CLOSED", "LINUX_ENOSYS", "closed", "socket_filter")

# Linux ABI errnos (explicitly pinned; host `errno.ENOSYS` is 78 on macOS, which is Linux EREMCHG).
_LINUX_EPERM: Final = 1
LINUX_ENOSYS: Final = 38

# linux/filter.h: load a word, compare, mask, return.
_LOAD, _EQUAL, _AT_LEAST, _MASK, _RETURN = 0x20, 0x15, 0x35, 0x54, 0x06
# struct seccomp_data: the call's number, the architecture, and the low halves of the first two arguments.
_NUMBER, _ARCHITECTURE, _FIRST, _SECOND = 0, 4, 16, 24
_ALLOW, _ERRNO = 0x7FFF0000, 0x00050000
_AF_UNIX, _SOCK_STREAM, _SOCK_SEQPACKET, _SOCK_KIND = 1, 1, 5, 0xF

_Step = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class _Calls:
    """One architecture's numbers. SOCKETCALL is the old single call; its arguments are out of a filter's sight."""

    architecture: int
    socket: int
    socketpair: int
    x32: int | None = None  # Where the numbers of the x32 calls begin.
    socketcall: int | None = None
    io_uring_setup: int = 425


# By `platform.machine()`: the machine's own calls, then its 32-bit ones.
_MACHINES: Final = {
    "x86_64": (_Calls(0xC000003E, 41, 53, x32=0x40000000), _Calls(0x40000003, 359, 360, socketcall=102)),
    "aarch64": (_Calls(0xC00000B7, 198, 199), _Calls(0x40000028, 281, 288)),
}
_SOCKETCALL_SOCKET, _SOCKETCALL_SOCKETPAIR = 1, 8


def _load(offset: int) -> _Step:
    return (_LOAD, 0, 0, offset)


def _refuse(code: int) -> _Step:
    return (_RETURN, 0, 0, _ERRNO | code)


def _when(value: int, then: list[_Step], compare: int = _EQUAL) -> list[_Step]:
    return [(compare, 0, len(then), value), *then]


def _rules(calls: _Calls) -> list[_Step]:
    allow, refuse = (_RETURN, 0, 0, _ALLOW), _refuse(_LINUX_EPERM)
    pair = [_load(_SECOND), (_MASK, 0, 0, _SOCK_KIND), *_when(_SOCK_STREAM, [allow]), *_when(_SOCK_SEQPACKET, [allow]), refuse]
    old = [_load(_FIRST), *_when(_SOCKETCALL_SOCKET, [refuse]), *_when(_SOCKETCALL_SOCKETPAIR, [refuse]), allow]
    return _when(calls.architecture, [
        _load(_NUMBER),
        *(() if calls.x32 is None else _when(calls.x32, [_refuse(LINUX_ENOSYS)], _AT_LEAST)),
        *_when(calls.io_uring_setup, [_refuse(LINUX_ENOSYS)]),
        *_when(calls.socket, [_load(_FIRST), *_when(_AF_UNIX, [refuse]), allow]),
        *_when(calls.socketpair, [_load(_FIRST), *_when(_AF_UNIX, pair), allow]),
        *(() if calls.socketcall is None else _when(calls.socketcall, old)),
        allow,
    ])


def socket_filter(machine: str) -> bytes | None:
    """The filter in the form ``bwrap --seccomp`` reads, or None for a MACHINE whose calls are not known here."""
    if machine not in _MACHINES:
        return None
    steps = [_load(_ARCHITECTURE), *(step for calls in _MACHINES[machine] for step in _rules(calls)), _refuse(LINUX_ENOSYS)]
    return b"".join(struct.pack("=HBBI", *step) for step in steps)


CLOSED: Final = socket_filter(platform.machine())
# Bubblewrap reads the filter from a descriptor, and the argv is all that every caller hands on. So a small
# program opens one and becomes Bubblewrap: whoever runs the argv gets the filter with it.
_START: Final = """import os, sys
filter = os.memfd_create("filter")
os.write(filter, bytes.fromhex(sys.argv[1]))
os.lseek(filter, 0, os.SEEK_SET)
os.set_inheritable(filter, True)
os.execv(sys.argv[2], [sys.argv[2], "--seccomp", str(filter), *sys.argv[3:]])
"""


def closed(argv: list[str], rules: bytes | None = CLOSED) -> list[str]:
    """ARGV of Bubblewrap, started with RULES; as it is on a machine that has none."""
    return argv if rules is None else [sys.executable, "-I", "-S", "-c", _START, rules.hex(), *argv]
