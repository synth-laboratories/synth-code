"""Strictly read-only bounded reader for owner-selected local research ledgers and logs.

This module provides keyword search and exact-open/reopen over an explicit,
owner-selected workspace SQLite ``ResultsLedger``, append-only research log
(``.jsonl`` / ``.ndjson`` / ``.log``), or complete document without ever:

* creating directories or files on disk,
* creating SQLite ``-wal`` or ``-shm`` sidecars (opens strictly via
  ``file:<path>?mode=ro&immutable=1`` with ``PRAGMA query_only = ON``),
* altering database schemas, or
* falling back to any shared or default ledger path.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

__all__ = [
    "DEFAULT_MAX_EXCERPT_BYTES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_RESULTS",
    "DOCUMENT_AUTHORITY",
    "LOG_AUTHORITY",
    "SQLITE_AUTHORITY",
    "IndexExcerpt",
    "IndexReadResult",
    "IntegrityMode",
    "ReadOnlyLocalIndex",
    "ReadStatus",
    "clip_utf8_bytes",
    "sha256_hex",
]

from .limits import LIMITS

DEFAULT_MAX_EXCERPT_BYTES = LIMITS.local_index_excerpt_bytes
DEFAULT_MAX_RESULTS = LIMITS.local_index_results
DEFAULT_MAX_FILE_BYTES = LIMITS.local_index_file_bytes
MAX_QUERY_CHARS = LIMITS.local_index_query_chars

SQLITE_AUTHORITY = "workspace_sqlite_ledger"
LOG_AUTHORITY = "workspace_research_log"
DOCUMENT_AUTHORITY = "workspace_document"

_SQLITE_MAGIC = b"SQLite format 3\x00"
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_PREFERRED_LEDGER_TABLES = ("results_ledger", "ledger_entries", "entries", "results", "runs")
_ID_COLUMNS = ("item_id", "entry_id", "trial_id", "run_id", "id")
_CONTENT_COLUMNS = ("content", "excerpt", "body", "summary", "payload", "claim")
_REVISION_COLUMNS = ("revision", "version", "seq")
_RUNS_SUMMARY_COLUMNS = (
    "run_id",
    "created_at_utc",
    "created_at",
    "suite",
    "task_id",
    "subtask_label",
    "mode",
    "topology_name",
    "topology_version",
    "topology_sha256",
    "topology_spec",
    "reward",
    "baseline_score",
    "delta_score",
    "llm_cost_usd",
    "sandbox_cost_usd",
    "combined_cost_usd",
    "total_tokens",
    "total_input_tokens",
    "total_output_tokens",
    "output_dir",
    "champion_policy_path",
    "objectives_json",
)


class ReadStatus(StrEnum):
    """Closed set of typed outcomes for read-only local index operations."""

    OK = "ok"
    NO_MATCH = "no_match"
    NO_LEDGER = "no_ledger"
    MOVED = "moved"
    CHANGED = "changed"
    WITHDRAWN = "withdrawn"
    DENIED = "denied"
    UNREADABLE = "unreadable"


class IntegrityMode(StrEnum):
    """Digest verification mode bound to an ``IndexExcerpt``."""

    FULL_DIGEST = "full_digest"
    APPEND_ONLY_PREFIX = "append_only_prefix"


@dataclass(frozen=True, slots=True)
class IndexExcerpt:
    """Bounded, provenance-carrying excerpt returned by the read-only local index."""

    authority: str
    run_id: str
    item_id: str
    locator: str
    excerpt: str
    revision: str
    content_sha256: str
    truncated: bool = False
    integrity_mode: IntegrityMode = IntegrityMode.FULL_DIGEST
    prefix_length: int | None = None
    prefix_sha256: str | None = None
    status: str = "active"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "authority": self.authority,
            "run_id": self.run_id,
            "item_id": self.item_id,
            "locator": self.locator,
            "excerpt": self.excerpt,
            "revision": self.revision,
            "content_sha256": self.content_sha256,
            "truncated": self.truncated,
            "integrity_mode": self.integrity_mode.value,
            "status": self.status,
        }
        if self.prefix_length is not None:
            payload["prefix_length"] = self.prefix_length
        if self.prefix_sha256 is not None:
            payload["prefix_sha256"] = self.prefix_sha256
        return payload


@dataclass(frozen=True, slots=True)
class IndexReadResult:
    """Structured result envelope for every read-only local index operation."""

    status: ReadStatus
    excerpts: tuple[IndexExcerpt, ...] = ()
    detail: str = ""
    source: str | None = None
    total_matches: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "excerpts": [item.to_dict() for item in self.excerpts],
            "detail": self.detail,
            "source": self.source,
            "total_matches": self.total_matches,
        }


def sha256_hex(data: bytes) -> str:
    """Return the lowercase 64-char SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def clip_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Return ``(clipped_text, truncated)`` guaranteed to fit within ``max_bytes`` UTF-8 bytes."""
    if max_bytes <= 0:
        return ("", bool(text))
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return (text, False)
    cut = encoded[:max_bytes]
    while cut and (cut[-1] & 0xC0) == 0x80:
        cut = cut[:-1]
    clipped = cut.decode("utf-8", errors="ignore")
    # Ensure a truncated leading multi-byte sequence never lingers at the end.
    while len(clipped.encode("utf-8")) > max_bytes and clipped:
        clipped = clipped[:-1]
    return (clipped, True)


def _tokenize_query(query: str) -> tuple[str, ...]:
    if not isinstance(query, str):
        return ()
    cleaned = query.strip()
    if not cleaned or len(cleaned) > MAX_QUERY_CHARS:
        return ()
    return tuple(token for token in cleaned.lower().split() if token)


def _matches_tokens(haystack: str, tokens: Sequence[str]) -> int:
    lowered = haystack.lower()
    score = 0
    for token in tokens:
        count = lowered.count(token)
        if count == 0:
            return 0
        score += count
    return score


def _safe_identifier(name: str) -> str:
    if not _IDENT_RE.fullmatch(name):
        raise ValueError(f"unsafe_sql_identifier:{name!r}")
    return name


def _normalize_sha256(value: Any) -> str | None:
    if isinstance(value, str) and _HEX64_RE.fullmatch(value):
        return value
    return None


@dataclass(frozen=True, slots=True)
class _ResolvedTarget:
    path: Path | None = None
    rel_posix: str | None = None
    error_status: ReadStatus | None = None
    detail: str = ""


class ReadOnlyLocalIndex:
    """Strictly read-only reader confined to a single owner-approved root directory."""

    def __init__(
        self,
        approved_root: Path | str,
        *,
        max_excerpt_bytes: int = DEFAULT_MAX_EXCERPT_BYTES,
        max_results: int = DEFAULT_MAX_RESULTS,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        if max_excerpt_bytes <= 0:
            raise ValueError("max_excerpt_bytes must be positive")
        if max_results <= 0:
            raise ValueError("max_results must be positive")
        if max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be positive")
        self._approved_root_raw = Path(approved_root)
        self._max_excerpt_bytes = int(max_excerpt_bytes)
        self._max_results = int(max_results)
        self._max_file_bytes = int(max_file_bytes)

    @property
    def approved_root(self) -> Path:
        return self._approved_root_raw

    def _effective_excerpt_bytes(self, override: int | None) -> int:
        if override is None:
            return self._max_excerpt_bytes
        if override <= 0:
            raise ValueError("max_excerpt_bytes must be positive")
        return min(int(override), self._max_excerpt_bytes)

    def _effective_limit(self, override: int | None) -> int:
        if override is None:
            return self._max_results
        if override <= 0:
            raise ValueError("limit must be positive")
        return min(int(override), self._max_results)

    def _resolve_target(
        self,
        source_path: Path | str | None,
        *,
        missing_status: ReadStatus = ReadStatus.NO_LEDGER,
    ) -> _ResolvedTarget:
        if source_path is None or (isinstance(source_path, str) and not source_path.strip()):
            return _ResolvedTarget(error_status=missing_status, detail="explicit_source_required")

        raw_root = self._approved_root_raw
        try:
            root_lstat = os.lstat(raw_root)
        except FileNotFoundError:
            return _ResolvedTarget(error_status=missing_status, detail="approved_root_missing")
        except PermissionError:
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="approved_root_permission_denied")
        except OSError as exc:
            return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail=f"approved_root_error:{exc.errno}")

        if stat.S_ISLNK(root_lstat.st_mode):
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="approved_root_symlink_rejected")
        if not stat.S_ISDIR(root_lstat.st_mode):
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="approved_root_not_directory")

        try:
            root_real = raw_root.resolve(strict=True)
        except PermissionError:
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="approved_root_permission_denied")
        except OSError as exc:
            return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail=f"approved_root_resolve:{exc.errno}")

        raw_target = Path(source_path)
        if "\x00" in str(raw_target):
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="null_byte_in_path")
        if ".." in raw_target.parts:
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="parent_traversal_rejected")

        rel: Path
        if raw_target.is_absolute():
            rel_candidate: Path | None = None
            for base in (raw_root, root_real):
                try:
                    rel_candidate = raw_target.relative_to(base)
                    break
                except ValueError:
                    continue
            if rel_candidate is None:
                return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="outside_approved_root")
            rel = rel_candidate
        else:
            rel = raw_target

        parts = [part for part in rel.parts if part not in ("", ".")]
        if not parts:
            return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail="target_is_root_directory")

        current = root_real
        for part in parts:
            current = current / part
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                return _ResolvedTarget(error_status=missing_status, detail=f"missing:{part}")
            except PermissionError:
                return _ResolvedTarget(error_status=ReadStatus.DENIED, detail=f"permission_denied:{part}")
            except OSError as exc:
                return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail=f"lstat_failed:{exc.errno}")
            if stat.S_ISLNK(st.st_mode):
                return _ResolvedTarget(error_status=ReadStatus.DENIED, detail=f"symlink_rejected:{part}")

        if not stat.S_ISREG(st.st_mode):
            return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail="not_regular_file")

        try:
            resolved = current.resolve(strict=True)
        except PermissionError:
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="permission_denied")
        except OSError as exc:
            return _ResolvedTarget(error_status=ReadStatus.UNREADABLE, detail=f"resolve_failed:{exc.errno}")

        if not resolved.is_relative_to(root_real):
            return _ResolvedTarget(error_status=ReadStatus.DENIED, detail="outside_approved_root")

        rel_posix = PurePosixPath(*parts).as_posix()
        return _ResolvedTarget(path=resolved, rel_posix=rel_posix)

    def _open_readonly_fd(
        self,
        resolved: Path,
        *,
        missing_status: ReadStatus,
    ) -> tuple[int | None, ReadStatus | None, str]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(resolved, flags)
        except FileNotFoundError:
            return (None, missing_status, "file_missing")
        except PermissionError:
            return (None, ReadStatus.DENIED, "permission_denied")
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return (None, ReadStatus.DENIED, "symlink_rejected")
            if exc.errno in (errno.EACCES, errno.EPERM):
                return (None, ReadStatus.DENIED, "permission_denied")
            return (None, ReadStatus.UNREADABLE, f"open_failed:{exc.errno}")

        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            return (None, ReadStatus.UNREADABLE, f"fstat_failed:{exc.errno}")

        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return (None, ReadStatus.UNREADABLE, "not_regular_file")
        return (fd, None, "")

    def _read_regular_bytes(
        self,
        resolved: Path,
        *,
        missing_status: ReadStatus,
    ) -> tuple[bytes | None, ReadStatus | None, str]:
        fd, err_status, detail = self._open_readonly_fd(resolved, missing_status=missing_status)
        if err_status is not None or fd is None:
            return (None, err_status, detail)
        try:
            with os.fdopen(fd, "rb", closefd=True) as stream:
                data = stream.read(self._max_file_bytes + 1)
        except PermissionError:
            return (None, ReadStatus.DENIED, "permission_denied")
        except OSError as exc:
            return (None, ReadStatus.UNREADABLE, f"read_failed:{exc.errno}")
        if len(data) > self._max_file_bytes:
            return (None, ReadStatus.UNREADABLE, f"file_exceeds_max_bytes:{self._max_file_bytes}")
        return (data, None, "")

    def _connect_sqlite_readonly(
        self,
        resolved: Path,
        *,
        missing_status: ReadStatus,
    ) -> tuple[sqlite3.Connection | None, ReadStatus | None, str]:
        # Verify readability, no-symlink, regular file, and SQLite header before SQLite touches disk.
        fd, err_status, detail = self._open_readonly_fd(resolved, missing_status=missing_status)
        if err_status is not None or fd is None:
            return (None, err_status, detail)
        try:
            with os.fdopen(fd, "rb", closefd=True) as stream:
                header = stream.read(len(_SQLITE_MAGIC))
        except PermissionError:
            return (None, ReadStatus.DENIED, "permission_denied")
        except OSError as exc:
            return (None, ReadStatus.UNREADABLE, f"header_read_failed:{exc.errno}")

        if header != _SQLITE_MAGIC:
            return (None, ReadStatus.UNREADABLE, "invalid_sqlite_header")

        # Strict read-only + immutable URI prevents SQLite from ever creating -wal/-shm sidecars.
        uri = f"file:{quote(str(resolved), safe='/')}?mode=ro&immutable=1"
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
        except sqlite3.Error as exc:
            return (None, ReadStatus.UNREADABLE, f"sqlite_open_failed:{type(exc).__name__}")
        return (conn, None, "")

    def _discover_ledger_table(
        self, conn: sqlite3.Connection
    ) -> tuple[str | None, dict[str, str], str]:
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        except sqlite3.Error as exc:
            return (None, {}, f"sqlite_master_failed:{type(exc).__name__}")

        names = [str(row["name"]) for row in rows if _IDENT_RE.fullmatch(str(row["name"]))]
        if not names:
            return (None, {}, "no_ledger_tables")

        chosen: str | None = None
        for preferred in _PREFERRED_LEDGER_TABLES:
            if preferred in names:
                chosen = preferred
                break
        if chosen is None:
            return (None, {}, "recognized_ledger_table_absent")

        safe_table = _safe_identifier(chosen)
        try:
            col_rows = conn.execute(f'PRAGMA table_info("{safe_table}")').fetchall()
        except sqlite3.Error as exc:
            return (None, {}, f"table_info_failed:{type(exc).__name__}")

        available = {str(row["name"]) for row in col_rows if _IDENT_RE.fullmatch(str(row["name"]))}
        id_col = next((col for col in _ID_COLUMNS if col in available), None)
        content_col = next((col for col in _CONTENT_COLUMNS if col in available), None)
        summary_cols = tuple(col for col in _RUNS_SUMMARY_COLUMNS if col in available)
        if id_col is None or (content_col is None and (chosen != "runs" or len(summary_cols) < 2)):
            return (None, {}, "missing_required_ledger_columns")

        mapping = {
            "item_id": id_col,
            "content": content_col or "",
            "run_id": "run_id" if "run_id" in available else "",
            "authority": "authority" if "authority" in available else "",
            "title": "title" if "title" in available else "",
            "revision": next((col for col in _REVISION_COLUMNS if col in available), ""),
            "status": "status" if "status" in available else "",
            "content_sha256": "content_sha256" if "content_sha256" in available else "",
            "_summary_cols": ",".join(summary_cols) if content_col is None else "",
        }
        return (safe_table, mapping, "")

    @staticmethod
    def _selected_ledger_columns(columns: dict[str, str]) -> list[str]:
        selected: list[str] = []
        for key, col in columns.items():
            if not col:
                continue
            if key == "_summary_cols":
                selected.extend(part for part in col.split(",") if part)
            else:
                selected.append(col)
        return list(dict.fromkeys(selected))

    @staticmethod
    def _extract_row_content(row: sqlite3.Row, columns: dict[str, str]) -> str:
        if columns["content"]:
            raw = row[columns["content"]]
            return "" if raw is None else str(raw)
        summary_cols = [part for part in columns.get("_summary_cols", "").split(",") if part]
        projected = {col: row[col] for col in summary_cols if row[col] is not None}
        return json.dumps(projected, sort_keys=True, separators=(",", ":"))

    def _row_to_excerpt(
        self,
        row: sqlite3.Row,
        *,
        table: str,
        columns: dict[str, str],
        rel_posix: str,
        max_excerpt_bytes: int,
    ) -> tuple[IndexExcerpt, bool]:
        item_id = str(row[columns["item_id"]])
        content = self._extract_row_content(row, columns)
        run_id = ""
        if columns["run_id"] and row[columns["run_id"]] is not None:
            run_id = str(row[columns["run_id"]])
        authority = SQLITE_AUTHORITY
        if columns["authority"] and row[columns["authority"]]:
            authority = str(row[columns["authority"]])
        revision = "1"
        if columns["revision"] and row[columns["revision"]] is not None:
            revision = str(row[columns["revision"]])
        status = "active"
        if columns["status"] and row[columns["status"]]:
            status = str(row[columns["status"]]).strip().lower()

        computed_sha = sha256_hex(content.encode("utf-8"))
        stored_sha = (
            _normalize_sha256(row[columns["content_sha256"]])
            if columns["content_sha256"] and row[columns["content_sha256"]] is not None
            else None
        )
        digest_drifted = stored_sha is not None and stored_sha != computed_sha

        clipped, truncated = clip_utf8_bytes(content, max_excerpt_bytes)
        locator = f"sqlite:///{quote(rel_posix, safe='/')}#table={quote(table)}&item={quote(item_id)}"
        excerpt = IndexExcerpt(
            authority=authority,
            run_id=run_id,
            item_id=item_id,
            locator=locator,
            excerpt=clipped,
            revision=revision,
            content_sha256=computed_sha,
            truncated=truncated,
            integrity_mode=IntegrityMode.FULL_DIGEST,
            status=status,
        )
        return (excerpt, digest_drifted)

    def search_ledger(
        self,
        ledger_path: Path | str,
        query: str,
        *,
        run_id: str | None = None,
        limit: int | None = None,
        max_excerpt_bytes: int | None = None,
    ) -> IndexReadResult:
        """Bounded keyword search over an owner-selected SQLite ``ResultsLedger``."""
        target = self._resolve_target(ledger_path, missing_status=ReadStatus.NO_LEDGER)
        if target.error_status is not None or target.path is None or target.rel_posix is None:
            return IndexReadResult(
                status=target.error_status or ReadStatus.UNREADABLE,
                detail=target.detail,
            )

        tokens = _tokenize_query(query)
        max_bytes = self._effective_excerpt_bytes(max_excerpt_bytes)
        max_items = self._effective_limit(limit)

        conn, err_status, detail = self._connect_sqlite_readonly(
            target.path, missing_status=ReadStatus.NO_LEDGER
        )
        if err_status is not None or conn is None:
            return IndexReadResult(status=err_status or ReadStatus.UNREADABLE, detail=detail, source=target.rel_posix)

        try:
            table, cols, err = self._discover_ledger_table(conn)
            if table is None:
                return IndexReadResult(status=ReadStatus.UNREADABLE, detail=err, source=target.rel_posix)

            if not tokens:
                return IndexReadResult(status=ReadStatus.NO_MATCH, detail="empty_query", source=target.rel_posix)

            selected_cols = self._selected_ledger_columns(cols)
            quoted_cols = ", ".join(f'"{_safe_identifier(col)}"' for col in selected_cols)
            sql = f'SELECT {quoted_cols} FROM "{table}"'
            params: list[Any] = []
            if run_id is not None and cols["run_id"]:
                sql += f' WHERE "{_safe_identifier(cols["run_id"])}" = ?'
                params.append(run_id)
            sql += " ORDER BY rowid DESC"

            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                return IndexReadResult(
                    status=ReadStatus.UNREADABLE,
                    detail=f"sqlite_query_failed:{type(exc).__name__}",
                    source=target.rel_posix,
                )

            active_hits: list[tuple[int, int, IndexExcerpt]] = []
            withdrawn_hits = 0
            for idx, row in enumerate(rows):
                content = self._extract_row_content(row, cols)
                title = "" if not cols["title"] or row[cols["title"]] is None else str(row[cols["title"]])
                item_id = str(row[cols["item_id"]])
                haystack = f"{item_id}\n{title}\n{content}"
                score = _matches_tokens(haystack, tokens)
                if score <= 0:
                    continue
                excerpt, _ = self._row_to_excerpt(
                    row,
                    table=table,
                    columns=cols,
                    rel_posix=target.rel_posix,
                    max_excerpt_bytes=max_bytes,
                )
                if excerpt.status == "withdrawn":
                    withdrawn_hits += 1
                    continue
                active_hits.append((score, -idx, excerpt))

            if not active_hits:
                if withdrawn_hits > 0:
                    return IndexReadResult(
                        status=ReadStatus.WITHDRAWN,
                        detail=f"matching_entries_withdrawn:{withdrawn_hits}",
                        source=target.rel_posix,
                        total_matches=0,
                    )
                return IndexReadResult(
                    status=ReadStatus.NO_MATCH,
                    detail="no_matching_ledger_entries",
                    source=target.rel_posix,
                    total_matches=0,
                )

            active_hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
            bounded = tuple(item[2] for item in active_hits[:max_items])
            return IndexReadResult(
                status=ReadStatus.OK,
                excerpts=bounded,
                source=target.rel_posix,
                total_matches=len(active_hits),
            )
        finally:
            conn.close()

    def open_ledger_item(
        self,
        ledger_path: Path | str,
        item_id: str,
        *,
        expected_sha256: str | None = None,
        max_excerpt_bytes: int | None = None,
        missing_status: ReadStatus = ReadStatus.NO_LEDGER,
    ) -> IndexReadResult:
        """Exact-open one item from an owner-selected SQLite ``ResultsLedger``."""
        target = self._resolve_target(ledger_path, missing_status=missing_status)
        if target.error_status is not None or target.path is None or target.rel_posix is None:
            return IndexReadResult(
                status=target.error_status or ReadStatus.UNREADABLE,
                detail=target.detail,
            )

        max_bytes = self._effective_excerpt_bytes(max_excerpt_bytes)
        conn, err_status, detail = self._connect_sqlite_readonly(
            target.path, missing_status=missing_status
        )
        if err_status is not None or conn is None:
            return IndexReadResult(status=err_status or ReadStatus.UNREADABLE, detail=detail, source=target.rel_posix)

        try:
            table, cols, err = self._discover_ledger_table(conn)
            if table is None:
                return IndexReadResult(status=ReadStatus.UNREADABLE, detail=err, source=target.rel_posix)

            selected_cols = self._selected_ledger_columns(cols)
            quoted_cols = ", ".join(f'"{_safe_identifier(col)}"' for col in selected_cols)
            id_col = _safe_identifier(cols["item_id"])
            try:
                row = conn.execute(
                    f'SELECT {quoted_cols} FROM "{table}" WHERE "{id_col}" = ? ORDER BY rowid DESC LIMIT 1',
                    (item_id,),
                ).fetchone()
            except sqlite3.Error as exc:
                return IndexReadResult(
                    status=ReadStatus.UNREADABLE,
                    detail=f"sqlite_query_failed:{type(exc).__name__}",
                    source=target.rel_posix,
                )

            if row is None:
                not_found_status = ReadStatus.MOVED if expected_sha256 is not None else ReadStatus.NO_MATCH
                return IndexReadResult(
                    status=not_found_status,
                    detail=f"item_not_found:{item_id}",
                    source=target.rel_posix,
                )

            excerpt, stored_drifted = self._row_to_excerpt(
                row,
                table=table,
                columns=cols,
                rel_posix=target.rel_posix,
                max_excerpt_bytes=max_bytes,
            )
            if excerpt.status == "withdrawn":
                return IndexReadResult(
                    status=ReadStatus.WITHDRAWN,
                    excerpts=(excerpt,),
                    detail=f"item_withdrawn:{item_id}",
                    source=target.rel_posix,
                    total_matches=0,
                )
            if stored_drifted or (expected_sha256 is not None and excerpt.content_sha256 != expected_sha256):
                return IndexReadResult(
                    status=ReadStatus.CHANGED,
                    excerpts=(excerpt,),
                    detail="content_sha256_mismatch",
                    source=target.rel_posix,
                    total_matches=1,
                )
            return IndexReadResult(
                status=ReadStatus.OK,
                excerpts=(excerpt,),
                source=target.rel_posix,
                total_matches=1,
            )
        finally:
            conn.close()

    def _parse_log_lines(
        self, raw: bytes
    ) -> tuple[list[tuple[int, int, int, bytes, dict[str, Any] | None]], set[str]]:
        """Parse an append-only log into ``(line_no, offset, length, line_bytes, parsed_json)``."""
        records: list[tuple[int, int, int, bytes, dict[str, Any] | None]] = []
        withdrawn_ids: set[str] = set()
        offset = 0
        for line_no, chunk in enumerate(raw.splitlines(keepends=True), start=1):
            length = len(chunk)
            stripped = chunk.rstrip(b"\r\n")
            parsed: dict[str, Any] | None = None
            if stripped.startswith(b"{") and stripped.endswith(b"}"):
                try:
                    decoded = json.loads(stripped.decode("utf-8"))
                    if isinstance(decoded, dict):
                        parsed = decoded
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = None
            if parsed is not None:
                status = str(parsed.get("status", "")).strip().lower()
                kind = str(parsed.get("kind", "")).strip().lower()
                if status == "withdrawn":
                    wid = parsed.get("item_id") or parsed.get("entry_id") or parsed.get("id")
                    if isinstance(wid, str) and wid:
                        withdrawn_ids.add(wid)
                if kind == "withdrawal":
                    target_id = parsed.get("target_item_id") or parsed.get("target_entry_id") or parsed.get("item_id")
                    if isinstance(target_id, str) and target_id:
                        withdrawn_ids.add(target_id)
            records.append((line_no, offset, length, chunk, parsed))
            offset += length
        return (records, withdrawn_ids)

    def _log_record_to_excerpt(
        self,
        *,
        raw: bytes,
        rel_posix: str,
        line_no: int,
        offset: int,
        length: int,
        chunk: bytes,
        parsed: dict[str, Any] | None,
        withdrawn_ids: set[str],
        max_excerpt_bytes: int,
    ) -> IndexExcerpt:
        stripped = chunk.rstrip(b"\r\n")
        if parsed is not None:
            item_id = str(parsed.get("item_id") or parsed.get("entry_id") or parsed.get("id") or f"line-{line_no}")
            run_id = str(parsed.get("run_id") or "")
            authority = str(parsed.get("authority") or LOG_AUTHORITY)
            revision = str(parsed.get("revision") or parsed.get("seq") or f"line:{line_no}")
            body = parsed.get("content") or parsed.get("excerpt") or parsed.get("claim") or parsed.get("message")
            text = str(body) if body is not None else stripped.decode("utf-8", errors="replace")
            status = str(parsed.get("status") or "active").strip().lower()
            if item_id in withdrawn_ids:
                status = "withdrawn"
        else:
            item_id = f"line-{line_no}"
            run_id = ""
            authority = LOG_AUTHORITY
            revision = f"line:{line_no}"
            text = stripped.decode("utf-8", errors="replace")
            status = "withdrawn" if item_id in withdrawn_ids else "active"

        prefix_end = offset + length
        clipped, truncated = clip_utf8_bytes(text, max_excerpt_bytes)
        locator = f"log:///{quote(rel_posix, safe='/')}#offset={offset}&len={length}"
        return IndexExcerpt(
            authority=authority,
            run_id=run_id,
            item_id=item_id,
            locator=locator,
            excerpt=clipped,
            revision=revision,
            content_sha256=sha256_hex(chunk),
            truncated=truncated,
            integrity_mode=IntegrityMode.APPEND_ONLY_PREFIX,
            prefix_length=prefix_end,
            prefix_sha256=sha256_hex(raw[:prefix_end]),
            status=status,
        )

    def search_log(
        self,
        log_path: Path | str,
        query: str,
        *,
        run_id: str | None = None,
        limit: int | None = None,
        max_excerpt_bytes: int | None = None,
    ) -> IndexReadResult:
        """Bounded keyword search over an append-only workspace research log."""
        target = self._resolve_target(log_path, missing_status=ReadStatus.NO_LEDGER)
        if target.error_status is not None or target.path is None or target.rel_posix is None:
            return IndexReadResult(
                status=target.error_status or ReadStatus.UNREADABLE,
                detail=target.detail,
            )

        raw, err_status, detail = self._read_regular_bytes(target.path, missing_status=ReadStatus.NO_LEDGER)
        if err_status is not None or raw is None:
            return IndexReadResult(status=err_status or ReadStatus.UNREADABLE, detail=detail, source=target.rel_posix)

        tokens = _tokenize_query(query)
        if not tokens:
            return IndexReadResult(status=ReadStatus.NO_MATCH, detail="empty_query", source=target.rel_posix)

        max_bytes = self._effective_excerpt_bytes(max_excerpt_bytes)
        max_items = self._effective_limit(limit)
        records, withdrawn_ids = self._parse_log_lines(raw)

        active_hits: list[tuple[int, int, IndexExcerpt]] = []
        withdrawn_hits = 0
        for line_no, offset, length, chunk, parsed in records:
            if parsed is not None and str(parsed.get("kind", "")).strip().lower() == "withdrawal":
                continue
            if run_id is not None:
                rec_run = "" if parsed is None else str(parsed.get("run_id") or "")
                if rec_run != run_id:
                    continue
            searchable = chunk.decode("utf-8", errors="replace")
            score = _matches_tokens(searchable, tokens)
            if score <= 0:
                continue
            excerpt = self._log_record_to_excerpt(
                raw=raw,
                rel_posix=target.rel_posix,
                line_no=line_no,
                offset=offset,
                length=length,
                chunk=chunk,
                parsed=parsed,
                withdrawn_ids=withdrawn_ids,
                max_excerpt_bytes=max_bytes,
            )
            if excerpt.status == "withdrawn":
                withdrawn_hits += 1
                continue
            active_hits.append((score, line_no, excerpt))

        if not active_hits:
            if withdrawn_hits > 0:
                return IndexReadResult(
                    status=ReadStatus.WITHDRAWN,
                    detail=f"matching_log_entries_withdrawn:{withdrawn_hits}",
                    source=target.rel_posix,
                )
            return IndexReadResult(
                status=ReadStatus.NO_MATCH,
                detail="no_matching_log_entries",
                source=target.rel_posix,
            )

        active_hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
        bounded = tuple(item[2] for item in active_hits[:max_items])
        return IndexReadResult(
            status=ReadStatus.OK,
            excerpts=bounded,
            source=target.rel_posix,
            total_matches=len(active_hits),
        )

    def open_document(
        self,
        doc_path: Path | str,
        *,
        run_id: str = "",
        item_id: str | None = None,
        expected_sha256: str | None = None,
        max_excerpt_bytes: int | None = None,
        missing_status: ReadStatus = ReadStatus.NO_LEDGER,
    ) -> IndexReadResult:
        """Read a complete workspace document with full-digest verification."""
        target = self._resolve_target(doc_path, missing_status=missing_status)
        if target.error_status is not None or target.path is None or target.rel_posix is None:
            return IndexReadResult(
                status=target.error_status or ReadStatus.UNREADABLE,
                detail=target.detail,
            )

        raw, err_status, detail = self._read_regular_bytes(target.path, missing_status=missing_status)
        if err_status is not None or raw is None:
            return IndexReadResult(status=err_status or ReadStatus.UNREADABLE, detail=detail, source=target.rel_posix)

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return IndexReadResult(status=ReadStatus.UNREADABLE, detail="invalid_utf8_document", source=target.rel_posix)

        digest = sha256_hex(raw)
        max_bytes = self._effective_excerpt_bytes(max_excerpt_bytes)
        clipped, truncated = clip_utf8_bytes(text, max_bytes)
        locator = f"doc:///{quote(target.rel_posix, safe='/')}"
        excerpt = IndexExcerpt(
            authority=DOCUMENT_AUTHORITY,
            run_id=run_id,
            item_id=item_id or target.rel_posix,
            locator=locator,
            excerpt=clipped,
            revision=f"bytes:{len(raw)}",
            content_sha256=digest,
            truncated=truncated,
            integrity_mode=IntegrityMode.FULL_DIGEST,
            status="active",
        )
        if expected_sha256 is not None and digest != expected_sha256:
            return IndexReadResult(
                status=ReadStatus.CHANGED,
                excerpts=(excerpt,),
                detail="document_sha256_mismatch",
                source=target.rel_posix,
                total_matches=1,
            )
        return IndexReadResult(
            status=ReadStatus.OK,
            excerpts=(excerpt,),
            source=target.rel_posix,
            total_matches=1,
        )

    def reopen(
        self,
        excerpt: IndexExcerpt,
        *,
        max_excerpt_bytes: int | None = None,
    ) -> IndexReadResult:
        """Re-open a previously returned ``IndexExcerpt`` and verify integrity/lifecycle."""
        parsed = urlsplit(excerpt.locator)
        scheme = parsed.scheme
        rel_path = unquote(parsed.netloc + parsed.path).lstrip("/")
        if not rel_path:
            return IndexReadResult(status=ReadStatus.UNREADABLE, detail="invalid_locator")

        if scheme == "sqlite":
            frag = parse_qs(parsed.fragment, keep_blank_values=False)
            item_values = frag.get("item")
            item_id = unquote(item_values[0]) if item_values else excerpt.item_id
            return self.open_ledger_item(
                rel_path,
                item_id,
                expected_sha256=excerpt.content_sha256,
                max_excerpt_bytes=max_excerpt_bytes,
                missing_status=ReadStatus.MOVED,
            )

        if scheme == "doc":
            return self.open_document(
                rel_path,
                run_id=excerpt.run_id,
                item_id=excerpt.item_id,
                expected_sha256=excerpt.content_sha256,
                max_excerpt_bytes=max_excerpt_bytes,
                missing_status=ReadStatus.MOVED,
            )

        if scheme == "log":
            return self._reopen_log_excerpt(excerpt, rel_path, parsed.fragment, max_excerpt_bytes=max_excerpt_bytes)

        return IndexReadResult(status=ReadStatus.UNREADABLE, detail=f"unsupported_locator_scheme:{scheme}")

    def _reopen_log_excerpt(
        self,
        excerpt: IndexExcerpt,
        rel_path: str,
        fragment: str,
        *,
        max_excerpt_bytes: int | None,
    ) -> IndexReadResult:
        target = self._resolve_target(rel_path, missing_status=ReadStatus.MOVED)
        if target.error_status is not None or target.path is None or target.rel_posix is None:
            return IndexReadResult(
                status=target.error_status or ReadStatus.UNREADABLE,
                detail=target.detail,
            )

        frag = parse_qs(fragment, keep_blank_values=False)
        try:
            offset = int(frag["offset"][0])
            length = int(frag["len"][0])
        except (KeyError, IndexError, ValueError):
            return IndexReadResult(status=ReadStatus.UNREADABLE, detail="invalid_log_locator_range", source=target.rel_posix)
        if offset < 0 or length <= 0:
            return IndexReadResult(status=ReadStatus.UNREADABLE, detail="invalid_log_locator_bounds", source=target.rel_posix)

        raw, err_status, detail = self._read_regular_bytes(target.path, missing_status=ReadStatus.MOVED)
        if err_status is not None or raw is None:
            return IndexReadResult(status=err_status or ReadStatus.UNREADABLE, detail=detail, source=target.rel_posix)

        prefix_end = excerpt.prefix_length if excerpt.prefix_length is not None else (offset + length)
        if len(raw) < prefix_end or len(raw) < offset + length:
            return IndexReadResult(
                status=ReadStatus.CHANGED,
                detail="append_only_log_truncated",
                source=target.rel_posix,
            )

        if excerpt.prefix_sha256 is not None and sha256_hex(raw[:prefix_end]) != excerpt.prefix_sha256:
            return IndexReadResult(
                status=ReadStatus.CHANGED,
                detail="append_only_prefix_mutated",
                source=target.rel_posix,
            )

        chunk = raw[offset : offset + length]
        if sha256_hex(chunk) != excerpt.content_sha256:
            return IndexReadResult(
                status=ReadStatus.CHANGED,
                detail="log_excerpt_sha256_mismatch",
                source=target.rel_posix,
            )

        records, withdrawn_ids = self._parse_log_lines(raw)
        matched_line = next(
            (rec for rec in records if rec[1] == offset and rec[2] == length),
            None,
        )
        line_no = matched_line[0] if matched_line is not None else 1
        parsed = matched_line[4] if matched_line is not None else None
        max_bytes = self._effective_excerpt_bytes(max_excerpt_bytes)
        refreshed = self._log_record_to_excerpt(
            raw=raw,
            rel_posix=target.rel_posix,
            line_no=line_no,
            offset=offset,
            length=length,
            chunk=chunk,
            parsed=parsed,
            withdrawn_ids=withdrawn_ids,
            max_excerpt_bytes=max_bytes,
        )
        if refreshed.status == "withdrawn" or excerpt.item_id in withdrawn_ids:
            return IndexReadResult(
                status=ReadStatus.WITHDRAWN,
                excerpts=(refreshed,),
                detail=f"log_item_withdrawn:{excerpt.item_id}",
                source=target.rel_posix,
            )
        return IndexReadResult(
            status=ReadStatus.OK,
            excerpts=(refreshed,),
            source=target.rel_posix,
            total_matches=1,
        )
