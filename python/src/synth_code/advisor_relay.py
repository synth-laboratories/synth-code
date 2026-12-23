"""Inside Advisor's sandbox on Linux: loopback on one side, the socket of the gate on the other (SUB-314).

    python -I advisor_relay.py SOCKET PORT PROGRAM...

The sandbox has a network of its own with nothing on it, and a program can only be given a proxy by
port. This carries bytes and decides nothing: the gate behind the socket checks every connection.
It runs beside PROGRAM, which takes the place of this process, and ends with it or with the sandbox.

Before that it closes the kernel's key store to itself and everything it starts. Bubblewrap leaves
the user's keys there within reach, and sign-ins such as Kerberos tickets are kept in it.
"""

from __future__ import annotations

import ctypes
import os
import platform
import select
import socket
import struct
import sys
import threading
from pathlib import Path

_LOOK_SECONDS = 1.0
# linux/audit.h and asm/unistd.h: the machine, then add_key, request_key and keyctl.
_KEY_CALLS = {"x86_64": (0xC000003E, (248, 249, 250)), "aarch64": (0xC00000B7, (217, 218, 219))}
_NO_NEW_PRIVILEGES, _SET_FILTER, _FILTER_MODE = 38, 22, 2  # linux/prctl.h, linux/seccomp.h
_LOAD, _EQUAL, _AT_LEAST, _ANSWER = 0x20, 0x15, 0x35, 0x06  # linux/bpf_common.h
_ALLOW, _KILL, _REFUSE = 0x7FFF0000, 0x80000000, 0x00050001  # SECCOMP_RET_ERRNO with EPERM
_OTHER_TABLE = 0x40000000  # x86-64 numbers every call a second time from here (x32).


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("steps", ctypes.c_char_p)]


def key_filter(machine: str) -> bytes:
    """The seccomp program that refuses the key calls. A program for another machine is ended."""
    audit, (add, request, control) = _KEY_CALLS[machine]
    steps = ((_LOAD, 0, 0, 4), (_EQUAL, 1, 0, audit), (_ANSWER, 0, 0, _KILL), (_LOAD, 0, 0, 0),
             (_AT_LEAST, 4, 0, _OTHER_TABLE), (_EQUAL, 3, 0, add), (_EQUAL, 2, 0, request), (_EQUAL, 1, 0, control),
             (_ANSWER, 0, 0, _ALLOW), (_ANSWER, 0, 0, _REFUSE))
    return b"".join(struct.pack("=HBBI", *step) for step in steps)


def close_keys() -> None:
    """For this process and every one it starts, for good. Raises OSError, and then no program runs."""
    steps = key_filter(platform.machine())
    program = _Program(len(steps) // 8, steps)
    control = ctypes.CDLL(None, use_errno=True).prctl
    control.argtypes = [ctypes.c_int, *[ctypes.c_ulong] * 4]
    if (control(_NO_NEW_PRIVILEGES, 1, 0, 0, 0)
            or control(_SET_FILTER, _FILTER_MODE, ctypes.addressof(program), 0, 0)):
        raise OSError(ctypes.get_errno(), "the kernel's key store could not be closed")


def carry(near: socket.socket, name: str) -> None:
    """Both ways until one side ends."""
    with near, socket.socket(socket.AF_UNIX) as gate:
        try:
            gate.connect(name)
            peers = {near: gate, gate: near}
            while True:
                for source in select.select(list(peers), [], [])[0]:
                    if not (block := source.recv(65_536)):
                        return
                    peers[source].sendall(block)
        except OSError:
            return


def runs(program: int) -> bool:
    try:
        os.kill(program, 0)
    except ProcessLookupError:
        return False
    return True


def serve(listener: socket.socket, path: Path, program: int) -> None:
    os.chdir(path.parent)  # The path of a socket has a small limit; its name fits.
    listener.settimeout(_LOOK_SECONDS)
    while runs(program):
        try:
            near, _ = listener.accept()
        except TimeoutError:
            continue
        threading.Thread(target=carry, args=(near, path.name), daemon=True).start()


def main() -> None:
    path, port, *program = sys.argv[1:]
    close_keys()
    listener, here = socket.create_server(("127.0.0.1", int(port))), os.getpid()
    if (child := os.fork()) == 0:
        # Not a child of the program: the sandbox's own first process collects it.
        if os.fork() == 0:
            serve(listener, Path(path), here)
        os._exit(0)
    os.waitpid(child, 0)
    os.execv(program[0], program)


if __name__ == "__main__":
    main()
