"""Optional disposable postings for one already-authorized snapshot.

The caller owns the canonical records, a private cache root and the trusted
native library path. No notebook or plugin input chooses an executable.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import struct
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import astuple, dataclass
from pathlib import Path

from .limits_python import LIMITS as PY_LIMITS

__all__ = ("Assertion", "IndexRecord", "IndexSnapshot", "IndexUnavailable", "ResearchIndex")


def let_go(descriptor: int) -> None:
    """Release an flock on ``descriptor`` and close it (kept local for pre-notebook scopes)."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)

_HEADER = struct.Struct(">8sQ32s32s")
_SCHEMA = b"POSTING2"
_MAX_BYTES = PY_LIMITS.research_index_bytes
_MAX_ROWS = PY_LIMITS.research_index_rows
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _check_dir_fd(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
        raise PermissionError("unsafe posting directory")


class IndexUnavailable(RuntimeError):
    """The owner may explicitly rebuild or use canonical reads."""


@dataclass(frozen=True, slots=True)
class Assertion:
    id: str
    target: str
    reason: str
    citation: str


@dataclass(frozen=True, slots=True)
class IndexRecord:
    id: str
    revision: int
    text: str
    properties: tuple[tuple[str, str], ...] = ()
    assertions: tuple[Assertion, ...] = ()


@dataclass(frozen=True, slots=True)
class IndexSnapshot:
    scope: str
    watermark: int
    records: tuple[IndexRecord, ...]

    def __post_init__(self) -> None:
        if not self.scope or type(self.watermark) is not int or not 0 <= self.watermark < 2**64:
            raise ValueError("invalid scope or watermark")
        if type(self.records) is not tuple or len(self.records) > _MAX_ROWS:
            raise ValueError("invalid record count")
        ids = set()
        assertions = set()
        for row in self.records:
            if not row.id or type(row.revision) is not int or row.revision < 1 or (row.id, row.revision) in ids:
                raise ValueError("invalid or duplicate revision")
            ids.add((row.id, row.revision))
            if type(row.assertions) is not tuple or type(row.properties) is not tuple or len(row.text) > 65536:
                raise ValueError("invalid record")
            for edge in row.assertions:
                if not edge.id or not edge.target or edge.id in assertions or len(assertions) >= _MAX_ROWS:
                    raise ValueError("invalid or duplicate assertion")
                assertions.add(edge.id)

    def digest(self) -> bytes:
        return hashlib.sha256(json.dumps(astuple(self), separators=(",", ":"), allow_nan=False).encode()).digest()


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def _key(scope: str, kind: str, value: str) -> bytes:
    return hashlib.sha256(json.dumps([scope, kind, value], separators=(",", ":")).encode()).digest()


def _postings(view: IndexSnapshot, *, legacy: bool = False) -> bytes:
    rows = []
    edge_index = 0

    def add(kind: str, value: str, position: int) -> None:
        if len(rows) >= _MAX_BYTES // 36:
            raise IndexUnavailable("posting budget exceeded")
        rows.append(_key(view.scope, kind, value) + position.to_bytes(4, "big"))

    for i, record in enumerate(view.records):
        add("revision", record.id, i)
        if legacy:
            for word in _tokens(record.text):
                add("token", word, i)
        else:
            # Substring candidates include interior matches.
            text = record.text.casefold()
            for gram in {text[j : j + 3] for j in range(len(text) - 2)}:
                add("trigram", gram, i)
        for edge in record.assertions:
            add("incoming", edge.target, edge_index)
            add("outgoing", record.id, edge_index)
            edge_index += 1
    return b"".join(sorted(rows))


def _legacy_generation(view: IndexSnapshot) -> bytes:
    """Reconstruct POSTING1 only for exact comparison before retiring a trusted selection."""
    body = _postings(view, legacy=True)
    return _HEADER.pack(b"POSTING1", view.watermark, view.digest(), hashlib.sha256(body).digest()) + body


def _verified(raw: bytes, view: IndexSnapshot) -> bytes:
    if len(raw) < _HEADER.size or len(raw) > _HEADER.size + _MAX_BYTES:
        raise IndexUnavailable("invalid generation length")
    schema, watermark, digest, checksum = _HEADER.unpack_from(raw)
    body = raw[_HEADER.size :]
    if schema != _SCHEMA or watermark != view.watermark or digest != view.digest():
        raise IndexUnavailable("incompatible or stale generation")
    if len(body) % 36 or hashlib.sha256(body).digest() != checksum:
        raise IndexUnavailable("corrupt generation")
    return body


class ResearchIndex:
    def __init__(
        self,
        root: Path,
        scope: str,
        *,
        authorized: Callable[[], IndexSnapshot],
        library: Path | None = None,
        persistent: bool = True,
        selected_query: str | None = None,
    ):
        self._persistent = persistent
        self._selected_query = selected_query
        self._authorized = authorized
        self._scope = scope
        self._root = root
        self._scope_name = hashlib.sha256(scope.encode()).hexdigest()
        self._directory = root / self._scope_name
        self._native = None
        if library is not None:
            if not library.is_absolute():
                raise ValueError("trusted absolute library path required")
            native = ctypes.CDLL(str(library)).synth_postings_v1
            native.argtypes = (
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_size_t,
            )
            native.restype = ctypes.c_size_t
            self._native = native

    def _view(self, *, writing: bool = False, dir_fd: int | None = None) -> IndexSnapshot:
        try:
            view = self._authorized()
            if view.scope != self._scope:
                raise PermissionError("index scope changed")
            return view
        except PermissionError:
            if writing:
                if dir_fd is not None:
                    self._clear_locked(dir_fd)
            elif self._persistent:
                self.discard()
            raise

    def _confirm(self, view: IndexSnapshot, *, writing: bool = False, dir_fd: int | None = None) -> None:
        if self._view(writing=writing, dir_fd=dir_fd) != view:
            raise IndexUnavailable("authority changed during read")

    def _open_dir_fd(self, *, create: bool = False) -> int:
        if create:
            self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            root_fd = os.open(self._root, _DIR_FLAGS)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionError("unsafe posting directory") from exc
            raise
        try:
            _check_dir_fd(root_fd)
            if create:
                try:
                    os.mkdir(self._scope_name, 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
            try:
                dir_fd = os.open(self._scope_name, _DIR_FLAGS, dir_fd=root_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError("unsafe posting directory") from exc
                raise
            try:
                _check_dir_fd(dir_fd)
            except BaseException:
                os.close(dir_fd)
                raise
            return dir_fd
        finally:
            os.close(root_fd)

    @contextmanager
    def _writer(self) -> Iterator[int]:
        fd = self._open_dir_fd(create=True)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise IndexUnavailable("scope writer busy") from exc
            self._clear_pending(fd)
            yield fd
            os.fsync(fd)
        finally:
            let_go(fd)

    @staticmethod
    def _clear_pending(dir_fd: int) -> None:
        for name in os.listdir(dir_fd):
            if name.startswith(".pending-"):
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass

    def _clear_locked(self, dir_fd: int) -> None:
        self._clear_pending(dir_fd)
        try:
            os.unlink("active", dir_fd=dir_fd)
        except FileNotFoundError:
            pass

    def _read(self, view: IndexSnapshot, *, dir_fd: int | None = None) -> bytes:
        if not self._persistent:
            return _postings(view)
        owned_fd: int | None = None
        try:
            active_dir_fd = dir_fd
            if active_dir_fd is None:
                owned_fd = self._open_dir_fd(create=False)
                active_dir_fd = owned_fd
            fd = os.open(
                "active",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
                dir_fd=active_dir_fd,
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or info.st_nlink > 1
                ):
                    raise IndexUnavailable("unsafe posting file")
                return _verified(stream.read(_MAX_BYTES + _HEADER.size + 1), view)
        except OSError as exc:
            raise IndexUnavailable("cannot read generation") from exc
        finally:
            if owned_fd is not None:
                os.close(owned_fd)

    def rebuild(self, *, watermark: int | None = None) -> bool:
        """Replace from authority only. Delayed deltas cannot regress the generation."""
        if self._native is None:
            return False
        if not self._persistent:
            view = self._view()
            self._check_watermark(view, watermark)
            _postings(view)
            self._confirm(view)
            return True
        with self._writer() as dir_fd:
            view = self._view(writing=True, dir_fd=dir_fd)
            self._check_watermark(view, watermark)
            body = _postings(view)
            raw = _HEADER.pack(_SCHEMA, view.watermark, view.digest(), hashlib.sha256(body).digest()) + body
            try:
                prior = self._read(view, dir_fd=dir_fd)
            except IndexUnavailable:
                prior = None
            if prior == body:
                self._confirm(view, writing=True, dir_fd=dir_fd)
                return False
            pending_name = f".pending-{secrets.token_hex(16)}"
            pending_fd = os.open(
                pending_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                0o600,
                dir_fd=dir_fd,
            )
            try:
                with os.fdopen(pending_fd, "w+b") as pending:
                    pending.write(raw)
                    pending.flush()
                    os.fsync(pending.fileno())
                    pending.seek(0)
                    if _verified(pending.read(), view) != body:
                        raise IndexUnavailable("candidate mismatch")
                self._confirm(view, writing=True, dir_fd=dir_fd)
                os.replace(pending_name, "active", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                try:
                    os.unlink(pending_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
                raise
            return True

    @staticmethod
    def _check_watermark(view: IndexSnapshot, watermark: int | None) -> None:
        if watermark is not None and (type(watermark) is not int or watermark != view.watermark):
            raise IndexUnavailable("out-of-order delta")

    def discard(self) -> None:
        if self._native is None or not self._persistent:
            return
        try:
            fd = self._open_dir_fd(create=False)
        except FileNotFoundError:
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise IndexUnavailable("scope writer busy") from exc
            self._clear_locked(fd)
            os.fsync(fd)
        finally:
            let_go(fd)

    def _select(self, body: bytes, kind: str, value: str) -> tuple[int, ...]:
        if self._native is None:
            raise IndexUnavailable("native index disabled")
        out = (ctypes.c_uint32 * _MAX_ROWS)()
        n = self._native(body, len(body), _key(self._scope, kind, value), out, _MAX_ROWS)
        if n > _MAX_ROWS:
            raise IndexUnavailable("oversized selection")
        return tuple(out[:n])

    @staticmethod
    def _limit(limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid result limit")

    def search(self, query: str, *, limit: int = 20) -> tuple[IndexRecord, ...]:
        self._limit(limit)
        if not 0 < len(query) <= PY_LIMITS.research_query_chars or not query.strip():
            raise ValueError("invalid search")
        if query == self._selected_query:
            # The authority already ranked this query. A displayed excerpt can omit the match.
            view = self._view()
            self._confirm(view)
            return view.records[:limit]
        terms = _tokens(query)
        if not terms:
            raise ValueError("invalid search")
        view = self._view()
        indices: Sequence[int] = range(len(view.records))
        if self._native is not None:
            body = self._read(view)
            anchor = max(terms, key=len)
            if len(anchor) >= 3:
                indices = self._select(body, "trigram", anchor[:3])
        hits = []
        for i in indices:
            record = view.records[i]
            text = record.text.casefold()
            if all(term in text for term in terms):
                hits.append(record)
                if len(hits) == limit:
                    break
        self._confirm(view)
        return tuple(hits)

    def lookup(self, id: str, revision: int) -> IndexRecord | None:
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid revision")
        view = self._view()
        indices = range(len(view.records)) if self._native is None else self._select(self._read(view), "revision", id)
        result = next(
            (view.records[i] for i in indices if (view.records[i].id, view.records[i].revision) == (id, revision)), None
        )
        self._confirm(view)
        return result

    def neighbors(self, id: str, *, incoming: bool = False, limit: int = 20) -> tuple[tuple[str, Assertion], ...]:
        self._limit(limit)
        if type(incoming) is not bool:
            raise ValueError("invalid direction")
        view = self._view()
        edges = [(row.id, edge) for row in view.records for edge in row.assertions]
        indices = (
            range(len(edges))
            if self._native is None
            else self._select(self._read(view), "incoming" if incoming else "outgoing", id)
        )
        result = []
        for i in indices:
            source, edge = edges[i]
            if (edge.target if incoming else source) == id:
                result.append((source, edge))
                if len(result) == limit:
                    break
        self._confirm(view)
        return tuple(result)
