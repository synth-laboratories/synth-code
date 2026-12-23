"""Content-addressed bounded JSON cache for TracePress map-stage findings."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .contracts import (
    ANALYZER_VERSION,
    DEFAULT_LIMITS,
    AnalysisLimits,
    Finding,
    FindingProvenance,
    TracePressError,
    TracePressErrorCode,
)

__all__ = ("CACHE_SCHEMA", "AnalysisCache", "CachedMapResult", "make_cache_key")

CACHE_SCHEMA = "synth.tracepress-cache-entry.v1"


@dataclass(frozen=True, slots=True)
class CachedMapResult:
    """Cached per-source map output keyed by immutable content and analyzer identity."""

    findings: tuple[Finding, ...]
    redacted_kinds: tuple[str, ...]
    tokens_in: int | None
    tokens_out: int | None
    insufficient: int = 0


def make_cache_key(
    *,
    content_sha256: str,
    trace_path: str,
    prompt_version: str,
    model: str | None,
    provider_route: str,
    limits: AnalysisLimits,
    redact_exports: bool,
    provenance: FindingProvenance = FindingProvenance.DETERMINISTIC_RULE,
    native_grade: float | None = None,
    grader_evidence_ref: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 cache key bound to trace content and spec."""
    material = {
        "analyzer_version": ANALYZER_VERSION,
        "content_sha256": content_sha256,
        "trace_path": trace_path,
        "prompt_version": prompt_version,
        "model": model,
        "provider_route": provider_route,
        "limits": limits.fingerprint(),
        "redact_exports": redact_exports,
        "provenance": provenance.value,
        "native_grade": native_grade,
        "grader_evidence_ref": grader_evidence_ref,
    }
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _open_cache_dir(cache_dir: Path) -> int:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        resolved = cache_dir.resolve(strict=True)
        return os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        code = (
            TracePressErrorCode.SYMLINK_REFUSED
            if exc.errno in (errno.ELOOP, errno.EMLINK)
            else TracePressErrorCode.INVALID_SCOPE
        )
        raise TracePressError(code, str(cache_dir), f"cannot open cache dir: {exc}") from exc


class AnalysisCache:
    """Fail-closed per-file map cache with atomic writes and O_NOFOLLOW reads."""

    def __init__(self, cache_dir: Path, *, limits: AnalysisLimits = DEFAULT_LIMITS) -> None:
        self._dir = cache_dir
        self._limits = limits

    def _entry_name(self, key: str) -> str:
        if len(key) != 64 or any(ch not in "0123456789abcdef" for ch in key):
            raise TracePressError(
                TracePressErrorCode.CACHE_CORRUPT, key, "cache key must be 64 lowercase hex chars"
            )
        return f"{key}.json"

    def get(self, key: str) -> CachedMapResult | None:
        name = self._entry_name(key)
        if not self._dir.exists():
            return None
        dir_fd = _open_cache_dir(self._dir)
        try:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EMLINK):
                    raise TracePressError(
                        TracePressErrorCode.SYMLINK_REFUSED,
                        name,
                        "refused symlink inside TracePress cache directory",
                    ) from exc
                raise TracePressError(
                    TracePressErrorCode.CACHE_CORRUPT, name, f"cannot open cache entry: {exc}"
                ) from exc
            with os.fdopen(fd, "rb") as stream:
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise TracePressError(
                        TracePressErrorCode.NOT_REGULAR_FILE,
                        name,
                        "cache entry must be a regular file",
                    )
                if st.st_size > self._limits.max_cache_entry_bytes:
                    raise TracePressError(
                        TracePressErrorCode.CACHE_CORRUPT,
                        name,
                        f"cache entry exceeds {self._limits.max_cache_entry_bytes} bytes",
                    )
                raw = stream.read(self._limits.max_cache_entry_bytes + 1)
                if len(raw) > self._limits.max_cache_entry_bytes:
                    raise TracePressError(
                        TracePressErrorCode.CACHE_CORRUPT,
                        name,
                        "cache entry exceeded byte cap while reading",
                    )
        finally:
            os.close(dir_fd)
        return _decode_entry(name, key, raw)

    def put(self, key: str, result: CachedMapResult) -> None:
        name = self._entry_name(key)
        dir_fd = _open_cache_dir(self._dir)
        os.close(dir_fd)
        payload: dict[str, Any] = {
            "schema": CACHE_SCHEMA,
            "key": key,
            "findings": [item.to_dict() for item in result.findings],
            "redacted_kinds": list(result.redacted_kinds),
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "insufficient": result.insufficient,
        }
        encoded = json.dumps(
            payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(encoded) > self._limits.max_cache_entry_bytes:
            raise TracePressError(
                TracePressErrorCode.CACHE_CORRUPT,
                name,
                f"encoded cache entry ({len(encoded)} bytes) exceeds cap",
            )
        resolved = self._dir.resolve(strict=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tp-cache-", suffix=".tmp", dir=resolved)
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
            os.replace(tmp_path, resolved / name)
        except BaseException:
            if tmp_path.exists():
                tmp_path.unlink()
            raise


def _decode_entry(name: str, expected_key: str, raw: bytes) -> CachedMapResult:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TracePressError(
            TracePressErrorCode.CACHE_CORRUPT, name, f"invalid JSON in cache entry: {exc}"
        ) from exc
    if not isinstance(doc, dict) or doc.get("schema") != CACHE_SCHEMA or doc.get("key") != expected_key:
        raise TracePressError(
            TracePressErrorCode.CACHE_CORRUPT, name, "cache entry schema or key mismatch"
        )
    try:
        findings = tuple(Finding.from_dict(item) for item in doc["findings"])
        redacted = tuple(str(k) for k in doc.get("redacted_kinds", ()))
    except (KeyError, TypeError, ValueError, TracePressError) as exc:
        raise TracePressError(
            TracePressErrorCode.CACHE_CORRUPT, name, f"corrupt cached finding: {exc}"
        ) from exc
    tokens_in = doc.get("tokens_in")
    tokens_out = doc.get("tokens_out")
    if tokens_in is not None and (type(tokens_in) is not int or tokens_in < 0):
        raise TracePressError(TracePressErrorCode.CACHE_CORRUPT, name, "invalid tokens_in")
    if tokens_out is not None and (type(tokens_out) is not int or tokens_out < 0):
        raise TracePressError(TracePressErrorCode.CACHE_CORRUPT, name, "invalid tokens_out")
    insufficient = doc.get("insufficient", 0)
    if type(insufficient) is not int or insufficient < 0:
        raise TracePressError(TracePressErrorCode.CACHE_CORRUPT, name, "invalid insufficient evidence count")
    return CachedMapResult(findings, redacted, tokens_in, tokens_out, insufficient)
