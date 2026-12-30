"""The inside end of an outside agent's one way out, and the frames of both ends (SUB-1537).

A box has no network and no folder of this computer. So the runtime starts this file in the box with `docker exec -i`,
and all goes over that one stream: the program itself, its start with the stand-in key, its input and output, and each
connection that it makes to the port below, which is the box's own. No port and no socket on this computer leads here.

The runtime's end sends this file as text, before the first frame. It imports nothing of Synth Code and needs Python 3.11.
What it says is not trusted by the other end: the agent can end it or speak in its place.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from typing import BinaryIO, NoReturn

PORT = 8099  # nothing else is in the box yet, so it is free
PROGRAM = "/tmp/program"
FRAME_BYTES = 65536
_STALLED_SECONDS = 60
_HEAD = struct.Struct(">BII")

# To the box.
START, PART, INPUT = 1, 2, 3
# Both ways, for one connection.
DATA, CLOSE = 4, 5
# From the box. GONE: the program hung up, and nobody reads the rest of the answer.
OPEN, OUTPUT, ERROR, ENDED, FAULT, GONE = 6, 7, 8, 9, 10, 11


class FramesBroken(Exception):
    """The other end does not speak this way."""


class Frames:
    """Kind, connection and bytes, in order. Any thread may send; one reads."""

    def __init__(self, source: BinaryIO, sink: BinaryIO) -> None:
        self._source, self._sink, self._lock = source, sink, threading.Lock()

    def send(self, kind: int, stream: int = 0, body: bytes = b"") -> None:
        for at in range(0, len(body) or 1, FRAME_BYTES):
            piece = body[at : at + FRAME_BYTES]
            with self._lock:
                self._sink.write(_HEAD.pack(kind, stream, len(piece)) + piece)
                self._sink.flush()

    def next(self) -> tuple[int, int, bytes] | None:
        """None at the end. Raises FramesBroken."""
        head = self._exactly(_HEAD.size)
        if head is None:
            return None
        kind, stream, length = _HEAD.unpack(head)
        if length > FRAME_BYTES:
            raise FramesBroken("length")
        body = self._exactly(length) if length else b""
        if body is None:
            raise FramesBroken("cut off")
        return kind, stream, body

    def _exactly(self, length: int) -> bytes | None:
        held = bytearray()
        while len(held) < length:
            piece = self._source.read(length - len(held))
            if not piece:
                if held:
                    raise FramesBroken("cut off")
                return None
            held += piece
        return bytes(held)


class _Arriving(io.RawIOBase):
    """The program's archive as it comes, and its digest."""

    def __init__(self, frames: Frames, length: int) -> None:
        self._frames, self._left, self._held = frames, length, b""
        self.digest = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, into) -> int:
        if not self._held and self._left:
            found = self._frames.next()
            if found is None or found[0] != PART or not 0 < len(found[2]) <= self._left:
                raise FramesBroken("program")
            self._held = found[2]
            self._left -= len(self._held)
            self.digest.update(self._held)
        size = min(len(into), len(self._held))
        into[:size], self._held = self._held[:size], self._held[size:]
        return size


def _unpack(frames: Frames, archive: dict) -> str | None:
    """Take the named files out of the archive, below its `root`. Why not, when it is not exactly the one that was named."""
    arriving = _Arriving(frames, archive["bytes"])
    wanted = set(archive["take"])
    try:
        with tarfile.open(fileobj=arriving, mode="r|gz") as packed:
            for member in packed:
                name = member.name.removeprefix("./")
                if name in wanted and member.isreg():
                    wanted.discard(name)
                    place = Path(archive["root"], name)
                    place.parent.mkdir(parents=True, exist_ok=True)
                    with open(place, "xb", opener=lambda path, flags: os.open(path, flags, 0o700)) as file:
                        shutil.copyfileobj(packed.extractfile(member), file)
        while arriving.read(FRAME_BYTES):
            pass
    except (tarfile.TarError, OSError, EOFError) as error:
        return f"the program could not be unpacked: {type(error).__name__}"
    if arriving.digest.hexdigest() != archive["sha256"]:
        return "the program is not the one that was named"
    return f"the program lacks {', '.join(sorted(wanted))}" if wanted else None


class _Box:
    def __init__(self, frames: Frames) -> None:
        self.frames, self._open, self._lock = frames, {}, threading.Lock()

    def listen(self, port: int) -> None:
        listener = socket.create_server(("127.0.0.1", port), backlog=64)
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def _accept(self, listener: socket.socket) -> None:
        stream = 0
        while True:
            link, _ = listener.accept()
            link.settimeout(None)
            stream += 1
            with self._lock:
                self._open[stream] = link
            self.frames.send(OPEN, stream)
            threading.Thread(target=self._from, args=(stream, link), daemon=True).start()

    def _from(self, stream: int, link: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while piece := link.recv(FRAME_BYTES):
                self.frames.send(DATA, stream, piece)
        self.frames.send(CLOSE, stream)

    def to(self, stream: int, piece: bytes | None) -> None:
        """PIECE for one connection; None ends it."""
        with self._lock:
            link = self._open.get(stream) if piece is not None else self._open.pop(stream, None)
        if link is None:
            return
        try:
            if piece is not None:
                link.sendall(piece)
                return
        except OSError:
            self.frames.send(GONE, stream)
        with contextlib.suppress(OSError):
            link.shutdown(socket.SHUT_RDWR)
        if piece is None:
            link.close()


def _carry(frames: Frames, kind: int, source: BinaryIO) -> None:
    while piece := source.read1(FRAME_BYTES):
        frames.send(kind, 0, piece)


def _leave(frames: Frames, why: str) -> NoReturn:
    frames.send(FAULT, 0, why.encode())
    os._exit(1)


def main() -> None:
    frames = Frames(sys.stdin.buffer, sys.stdout.buffer)
    found = frames.next()
    if found is None or found[0] != START:
        os._exit(1)
    start = json.loads(found[2])
    if start["archive"] is not None and (why := _unpack(frames, start["archive"])) is not None:
        _leave(frames, why)
    for folder in start["folders"]:
        Path(folder).mkdir(parents=True, exist_ok=True)
    for name, text in start["files"].items():
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text)
    box = _Box(frames)
    box.listen(start["port"])
    try:
        program = subprocess.Popen(start["program"], env=start["environment"], cwd=start["cwd"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as error:
        _leave(frames, f"the program did not start: {error.strerror}")
    said = [threading.Thread(target=_carry, args=(frames, kind, source), daemon=True)
            for kind, source in ((OUTPUT, program.stdout), (ERROR, program.stderr))]

    def ended() -> None:
        code = program.wait()
        for each in said:
            each.join(_STALLED_SECONDS)
        frames.send(ENDED, 0, str(code).encode())

    for each in (*said, threading.Thread(target=ended, daemon=True)):
        each.start()
    try:
        while (found := frames.next()) is not None:
            kind, stream, body = found
            if kind == INPUT:
                with contextlib.suppress(OSError, ValueError):
                    if body:
                        program.stdin.write(body)
                        program.stdin.flush()
                    else:
                        program.stdin.close()
            elif kind in (DATA, CLOSE):
                box.to(stream, body if kind == DATA else None)
    finally:
        # The runtime's end is gone. What the program started ends with the box.
        with contextlib.suppress(OSError):
            os.killpg(program.pid, signal.SIGKILL)
        os._exit(0)


if __name__ == "__main__":
    main()
