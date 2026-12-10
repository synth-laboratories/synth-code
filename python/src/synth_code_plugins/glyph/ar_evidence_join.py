"""Deterministic AR experiment evidence join for Glyph, TUI inspector, and Rex views (SYN-6607)."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from synth_code.limits import LIMITS

__all__ = [
    "AR_EVIDENCE_SCHEMA", "MAX_BOARD_CHANNELS", "MAX_BOARD_CHANNEL_LINES", "MAX_CHANNELS_PER_ATTEMPT",
    "MAX_CHANNEL_LINES", "MAX_CHANNEL_LINE_CHARS", "MAX_CHANNEL_READ_BYTES", "MAX_EXPERIMENTS",
    "REX_EVIDENCE_SCHEMA",
    "AttemptCounts", "AttemptUsage", "ChannelState", "EvidenceJoinCode", "EvidenceJoinError",
    "JoinedAttemptEvidence", "JoinedRunEvidence", "OutputChannel", "QualifiedIdentity",
    "UsageState", "VerifierStatus", "VerifierVerdict",
    "attach_evidence_to_snapshot", "build_rex_evidence_snapshot", "deduplicate_execution_records",
    "join_ar_run_evidence", "match_swarm_worker", "read_bounded_channel",
    "resolve_worker_evidence", "to_worker_evidence_fields",
]

AR_EVIDENCE_SCHEMA = "synth-code.ar-evidence-join.v1"
REX_EVIDENCE_SCHEMA = "synth-code.rex-ar-evidence.v1"
MAX_CHANNELS_PER_ATTEMPT, MAX_CHANNEL_LINES, MAX_CHANNEL_LINE_CHARS = 8, 16, 240
MAX_CHANNEL_READ_BYTES, MAX_RECORD_FILE_BYTES, MAX_EXPERIMENTS = 65_536, 4 * 1024 * 1024, 64
MAX_BOARD_CHANNELS, MAX_BOARD_CHANNEL_LINES, MAX_BOARD_LINE_CHARS = 4, 4, 180
MAX_ID_CHARS, MAX_SHORT_ID_CHARS, MAX_HYPOTHESIS_CHARS, MAX_REASON_CHARS = 128, 95, 240, 240

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_HYPOTHESIS_LINE = re.compile(r"^\[(?P<tag>[^/\]]+)/[^\]]*\]\s*(?P<text>.+)$")
_WORKER_TAG = re.compile(r"^r\d+-(?P<worker>.+)$")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "total_tokens", "cost_usd_micros", "turns", "wall_ms")
_SLOT_CHANNELS = (
    ("verifier/stdout", ("verifier", "test_stdout.txt")),
    ("verifier/stderr", ("verifier", "test_stderr.txt")),
    ("verifier/error", ("verifier", "error.txt")),
    ("verifier/events", ("verifier", "research_events.jsonl")),
    ("agent/output", ("agent", "codex.txt")),
)


class EvidenceJoinCode(StrEnum):
    INVALID_IDENTITY = "ar_evidence_invalid_identity"
    INVALID_RECORD = "ar_evidence_invalid_record"
    INVALID_MEASUREMENT = "ar_evidence_invalid_measurement"
    NOT_RUN_DIRECTORY = "ar_evidence_not_run_directory"
    RUN_IDENTITY_MISMATCH = "ar_evidence_run_identity_mismatch"
    SANDBOX_IDENTITY_CONFLICT = "ar_evidence_sandbox_identity_conflict"
    UNSAFE_FILE = "ar_evidence_unsafe_file"
    FILE_TOO_LARGE = "ar_evidence_file_too_large"


class EvidenceJoinError(ValueError):
    """Typed fail-closed error raised when evidence identity or bounds are violated."""

    def __init__(self, code: EvidenceJoinCode, cause: str) -> None:
        super().__init__(f"{code.value}: {cause}")
        self.code = code
        self.cause = cause


class VerifierStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    CANCELLED = "cancelled"
    PENDING = "pending"
    IN_DOUBT = "in_doubt"
    UNAVAILABLE = "unavailable"


_TERMINAL_VERDICTS = frozenset({VerifierStatus.PASSED, VerifierStatus.FAILED, VerifierStatus.ERROR, VerifierStatus.CANCELLED})
_CONTAINER_FAILURES = frozenset({VerifierStatus.FAILED, VerifierStatus.ERROR, VerifierStatus.CANCELLED, VerifierStatus.IN_DOUBT})
_VERDICT_MAP: dict[str, VerifierStatus] = {
    **dict.fromkeys(("passed", "pass", "ok", "success", "completed", "accept", "accepted", "approved", "kept"), VerifierStatus.PASSED),
    **dict.fromkeys(("failed", "fail", "verifier_failed", "reject", "rejected", "disqualified"), VerifierStatus.FAILED),
    **dict.fromkeys(("error", "errored", "timeout", "crashed", "infra_error"), VerifierStatus.ERROR),
    **dict.fromkeys(("cancelled", "canceled", "stopped", "abandoned"), VerifierStatus.CANCELLED),
    **dict.fromkeys(("pending", "running", "queued", "active"), VerifierStatus.PENDING),
    "in_doubt": VerifierStatus.IN_DOUBT, "unavailable": VerifierStatus.UNAVAILABLE, "unknown": VerifierStatus.UNAVAILABLE,
}


class UsageState(StrEnum):
    MEASURED = "measured"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    IN_DOUBT = "in_doubt"


class ChannelState(StrEnum):
    AVAILABLE = "available"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"
    UNSAFE_REFUSED = "unsafe_refused"


def _sanitize_text(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = _ANSI_ESCAPE.sub("", value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHARS.sub("?", stripped).strip()
    return cleaned[:limit] if cleaned else None


def _require_id(value: object, field: str, limit: int = MAX_ID_CHARS) -> str:
    cleaned = _sanitize_text(value, limit)
    if cleaned is None or cleaned != value or len(cleaned) > limit:
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_IDENTITY, f"invalid {field}")
    return cleaned


def _optional_id(value: object, limit: int = MAX_ID_CHARS) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_IDENTITY, f"expected string id, got {type(value).__name__}")
    return _sanitize_text(value, limit)


def _strict_int(value: object, field: str, *, nonneg: bool = False) -> int | None:
    if value is None:
        return None
    if type(value) is not int or (nonneg and value < 0):
        kind = "non-negative integer" if nonneg else "integer"
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_MEASUREMENT, f"{field} must be {kind} or null, got {value!r}")
    return value


def _strict_float(value: object, field: str) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(float(value)):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_MEASUREMENT, f"{field} must be finite number or null, got {value!r}")
    return float(value)


def _normalize_verdict(raw: object) -> VerifierStatus:
    if raw is None or isinstance(raw, VerifierStatus):
        return VerifierStatus.UNAVAILABLE if raw is None else raw
    if not isinstance(raw, str):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"invalid verdict {raw!r}")
    if (status := _VERDICT_MAP.get(raw.strip().lower())) is None:
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"unknown verifier status {raw!r}")
    return status


@dataclass(frozen=True, slots=True)
class QualifiedIdentity:
    source_id: str
    run_id: str
    experiment_id: str | None = None
    attempt_id: str | None = None
    sandbox_id: str | None = None
    worker_id: str | None = None
    lane: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.source_id, "source_id")
        _require_id(self.run_id, "run_id")

    def qualified_ref(self) -> str:
        return f"{self.source_id}:{self.run_id}:{self.attempt_id or self.experiment_id or self.worker_id or 'unavailable'}"

    def to_dict(self) -> dict[str, str | None]:
        return {**asdict(self), "qualified_ref": self.qualified_ref()}


@dataclass(frozen=True, slots=True)
class AttemptUsage:
    state: UsageState = UsageState.UNAVAILABLE
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd_micros: int | None = None
    turns: int | None = None
    wall_ms: int | None = None
    reason_code: str | None = None

    @classmethod
    def from_fields(cls, *, state: UsageState | None = None, reason_code: str | None = None, **raw: object) -> AttemptUsage:
        parsed = {k: _strict_int(raw.get(k), k, nonneg=True) for k in _USAGE_FIELDS}
        if state is None:
            if not any(v is not None for v in parsed.values()):
                state = UsageState.UNAVAILABLE
            elif all(parsed[k] is not None for k in ("input_tokens", "output_tokens", "cost_usd_micros")):
                state = UsageState.MEASURED
            else:
                state = UsageState.PARTIAL
        why = _sanitize_text(reason_code, 64) if reason_code else ("usage_absent" if state is UsageState.UNAVAILABLE else None)
        return cls(state=state, reason_code=why, **parsed)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "state": self.state.value}


@dataclass(frozen=True, slots=True)
class VerifierVerdict:
    verdict: VerifierStatus = VerifierStatus.UNAVAILABLE
    raw_status: str | None = None
    exit_code: int | None = None
    reward: float | None = None
    reward_state: str = "unavailable"
    reason: str | None = None
    source: str = "unavailable"
    container_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "verdict": self.verdict.value}


@dataclass(frozen=True, slots=True)
class OutputChannel:
    name: str
    state: ChannelState
    lines: tuple[str, ...] = ()
    total_bytes: int | None = None
    truncated: bool = False
    reason_code: str | None = None

    def to_dict(self, *, max_lines: int = MAX_CHANNEL_LINES, max_chars: int = MAX_CHANNEL_LINE_CHARS) -> dict[str, Any]:
        return {
            "name": self.name[:64], "state": self.state.value,
            "lines": [line[:max_chars] for line in self.lines[-max_lines:]],
            "total_bytes": self.total_bytes, "truncated": self.truncated or len(self.lines) > max_lines,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class AttemptCounts:
    total: int
    passed: int
    failed: int
    error: int
    cancelled: int
    pending: int
    in_doubt: int
    unavailable: int
    deduplicated_container_records: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class JoinedAttemptEvidence:
    row_key: str
    step: int | None
    identity: QualifiedIdentity
    hypothesis: str | None
    verifier_verdict: VerifierVerdict
    output_channels: tuple[OutputChannel, ...]
    usage: AttemptUsage
    merged_sources: tuple[str, ...]
    container_rollout_id: str | None = None
    producer_refs: tuple[str, ...] = ()
    harbor_trial_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "row_key": self.row_key, "step": self.step, "identity": self.identity.to_dict(),
            "hypothesis": self.hypothesis, "verifier_verdict": self.verifier_verdict.to_dict(),
            "output_channels": [ch.to_dict() for ch in self.output_channels],
            "usage": self.usage.to_dict(), "merged_sources": list(self.merged_sources),
            "container_rollout_id": self.container_rollout_id,
            "producer_refs": list(self.producer_refs), "harbor_trial_id": self.harbor_trial_id,
        }


@dataclass(frozen=True, slots=True)
class JoinedRunEvidence:
    source_id: str
    run_id: str
    lifecycle: str
    algorithm: str | None
    topology: str | None
    temper_backend_digest: str | None
    counts: AttemptCounts
    entries: tuple[JoinedAttemptEvidence, ...]
    content_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": AR_EVIDENCE_SCHEMA, "source_id": self.source_id, "run_id": self.run_id,
            "lifecycle": self.lifecycle, "algorithm": self.algorithm, "topology": self.topology,
            "temper_backend_digest": self.temper_backend_digest, "counts": self.counts.to_dict(),
            "entries": [e.to_dict() for e in self.entries], "content_sha256": self.content_sha256,
        }


def _open_no_follow_bytes(root: Path, parts: Sequence[str], max_bytes: int) -> tuple[bytes | None, int | None, str | None]:
    if not parts or any(p in ("", ".", "..") or "/" in p or "\0" in p for p in parts):
        return None, None, "path_escape_refused"
    fds: list[int] = []
    try:
        fds.append(os.open(root, _DIR_FLAGS))
        for idx, segment in enumerate(parts):
            flags = _DIR_FLAGS if idx < len(parts) - 1 else _FILE_FLAGS
            try:
                fds.append(os.open(segment, flags, dir_fd=fds[-1]))
            except FileNotFoundError:
                return None, None, "channel_missing"
            except OSError as error:
                sym = (errno.ELOOP, errno.ENOTDIR) if (flags & os.O_DIRECTORY) else (errno.ELOOP,)
                return None, None, "symlink_refused" if error.errno in sym else "read_error"
        file_fd = fds[-1]
        meta = os.fstat(file_fd)
        if not stat.S_ISREG(meta.st_mode):
            return None, None, "non_regular_refused"
        if meta.st_nlink != 1:
            return None, None, "hardlink_refused"
        if meta.st_size > max_bytes:
            os.lseek(file_fd, meta.st_size - max_bytes, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0 and (block := os.read(file_fd, min(remaining, 16_384))):
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks), meta.st_size, None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def read_bounded_channel(
    root: Path, relative_path: str | Sequence[str], name: str, *,
    max_bytes: int = MAX_CHANNEL_READ_BYTES, max_lines: int = MAX_CHANNEL_LINES,
    max_line_chars: int = MAX_CHANNEL_LINE_CHARS,
) -> OutputChannel:
    """Read the bounded sanitized tail of one read-only compute output channel."""
    parts = tuple(relative_path.split("/")) if isinstance(relative_path, str) else tuple(relative_path)
    data, total_bytes, reason = _open_no_follow_bytes(root, parts, max_bytes)
    if reason is not None:
        state = ChannelState.UNAVAILABLE if reason in ("channel_missing", "read_error") else ChannelState.UNSAFE_REFUSED
        return OutputChannel(name=name, state=state, reason_code=reason)
    assert data is not None and total_bytes is not None
    if total_bytes == 0:
        return OutputChannel(name=name, state=ChannelState.EMPTY, total_bytes=0)
    byte_truncated = total_bytes > max_bytes
    raw_lines = data.decode("utf-8", errors="replace").splitlines()
    if byte_truncated and raw_lines:
        raw_lines = raw_lines[1:]
    sanitized = tuple((_sanitize_text(line, max_line_chars) or "") for line in raw_lines[-max_lines:])
    return OutputChannel(name, ChannelState.AVAILABLE, sanitized, total_bytes, byte_truncated or len(raw_lines) > max_lines)


def _channel_from_inline(raw: Mapping[str, Any]) -> OutputChannel:
    name = _sanitize_text(raw.get("name"), 64)
    if not name:
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "output channel requires name")
    raw_state = raw.get("state")
    if raw_state is None:
        if raw.get("lines") is None:
            return OutputChannel(name=name, state=ChannelState.UNAVAILABLE, reason_code="channel_missing")
        state = ChannelState.AVAILABLE if raw["lines"] else ChannelState.EMPTY
    else:
        try:
            state = ChannelState(raw_state)
        except ValueError as error:
            raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"unknown channel state {raw_state!r}") from error
    raw_lines = raw.get("lines") or ()
    if not isinstance(raw_lines, (list, tuple)) or any(not isinstance(item, str) for item in raw_lines):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"invalid lines on channel {name}")
    lines = tuple((_sanitize_text(item, MAX_CHANNEL_LINE_CHARS) or "") for item in raw_lines[-MAX_CHANNEL_LINES:])
    return OutputChannel(
        name, state, lines,
        _strict_int(raw.get("total_bytes"), f"channel.{name}.total_bytes", nonneg=True),
        bool(raw.get("truncated", False)) or len(raw_lines) > MAX_CHANNEL_LINES,
        _sanitize_text(raw.get("reason_code"), 64),
    )


def _merge_usage(left: AttemptUsage, right: AttemptUsage) -> AttemptUsage:
    merged: dict[str, int | None] = {}
    conflict = False
    for key in _USAGE_FIELDS:
        a, b = getattr(left, key), getattr(right, key)
        if a is None:
            merged[key] = b
        elif b is None or a == b:
            merged[key] = a
        else:
            merged[key], conflict = None, True
    if conflict or UsageState.IN_DOUBT in (left.state, right.state):
        why = "usage_source_conflict" if conflict else (left.reason_code or right.reason_code)
        return AttemptUsage(state=UsageState.IN_DOUBT, reason_code=why, **merged)
    why = left.reason_code if left.state is UsageState.UNAVAILABLE and right.state is UsageState.UNAVAILABLE else None
    return AttemptUsage.from_fields(reason_code=why, **merged)


def _merge_channels(left: Sequence[OutputChannel], right: Sequence[OutputChannel]) -> tuple[OutputChannel, ...]:
    by_name: dict[str, OutputChannel] = {}
    for ch in (*left, *right):
        existing = by_name.get(ch.name)
        if existing is None or (existing.state is ChannelState.UNAVAILABLE and ch.state is not ChannelState.UNAVAILABLE):
            by_name[ch.name] = ch
    return tuple(list(by_name.values())[:MAX_CHANNELS_PER_ATTEMPT])


def _merge_verdict(harbor: VerifierVerdict | None, container: VerifierVerdict | None, hillclimb: VerifierVerdict | None) -> VerifierVerdict:
    c_status = (container.raw_status or container.verdict.value) if container is not None else None
    if harbor is not None and harbor.verdict is not VerifierStatus.UNAVAILABLE:
        if harbor.verdict is VerifierStatus.PASSED and harbor.reward_state != "measured" and container and container.verdict is VerifierStatus.IN_DOUBT:
            return VerifierVerdict(
                VerifierStatus.IN_DOUBT, harbor.raw_status, harbor.exit_code,
                reason="container outcome in doubt without measured verifier reward", source="harbor", container_status=c_status,
            )
        if harbor.verdict in _TERMINAL_VERDICTS:
            return replace(harbor, source="harbor", container_status=c_status)
    if container is not None and container.verdict in _CONTAINER_FAILURES:
        return replace(container, source="synth_containers", container_status=c_status)
    if hillclimb is not None and hillclimb.verdict is not VerifierStatus.UNAVAILABLE:
        return replace(hillclimb, source="hillclimb", container_status=c_status)
    if harbor is not None:
        return replace(harbor, container_status=c_status)
    return container if container is not None else VerifierVerdict()


def _parse_usage(raw: object) -> AttemptUsage:
    if raw is None:
        return AttemptUsage()
    if not isinstance(raw, Mapping):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "usage must be an object")
    wall_ms = raw.get("wall_ms")
    if wall_ms is None and raw.get("wall_seconds") is not None:
        wall_s = _strict_float(raw.get("wall_seconds"), "usage.wall_seconds")
        if wall_s is not None:
            if wall_s < 0:
                raise EvidenceJoinError(EvidenceJoinCode.INVALID_MEASUREMENT, "wall_seconds must be >= 0")
            wall_ms = round(wall_s * 1000)
    raw_state = raw.get("state")
    return AttemptUsage.from_fields(
        state=UsageState(raw_state) if isinstance(raw_state, str) else None,
        reason_code=raw.get("reason_code"), wall_ms=wall_ms,
        **{k: raw.get(k) for k in _USAGE_FIELDS if k != "wall_ms"},
    )


def _normalize_record(raw: Mapping[str, Any], *, expected_run_id: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "execution record must be an object")
    source = _sanitize_text(raw.get("source"), 32)
    if source not in ("harbor", "synth_containers", "hillclimb"):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"unsupported record source {source!r}")
    run_id = _optional_id(raw.get("run_id"))
    if run_id is not None and run_id != expected_run_id:
        raise EvidenceJoinError(EvidenceJoinCode.RUN_IDENTITY_MISMATCH, f"{source} record belongs to {run_id!r}, expected {expected_run_id!r}")
    block = raw.get("verifier_verdict")
    vm = block if isinstance(block, Mapping) else raw
    raw_v = vm.get("verdict") or vm.get("status") or vm.get("eval_status")
    v_status = _normalize_verdict(raw_v)
    reward = _strict_float(vm.get("reward", vm.get("score")), "verifier_verdict.reward")
    verdict = VerifierVerdict(
        v_status, _sanitize_text(vm.get("raw_status") or raw_v, 48),
        _strict_int(vm.get("exit_code"), "verifier_verdict.exit_code"),
        reward, "measured" if reward is not None else "unavailable",
        _sanitize_text(vm.get("reason") or vm.get("error"), MAX_REASON_CHARS),
        source if v_status is not VerifierStatus.UNAVAILABLE else "unavailable",
    )
    return {
        "source": source,
        "producer_ref": _optional_id(raw.get("producer_ref"), MAX_ID_CHARS),
        "attempt_id": _optional_id(raw.get("attempt_id") or raw.get("trial_id"), MAX_SHORT_ID_CHARS),
        "linked_trial": _optional_id(raw.get("harbor_trial_id") or raw.get("parent_attempt_id"), MAX_SHORT_ID_CHARS),
        "rollout_id": _optional_id(raw.get("container_rollout_id") or raw.get("delegated_attempt_id") or raw.get("rollout_id"), MAX_SHORT_ID_CHARS),
        "sandbox_id": _optional_id(raw.get("sandbox_id"), MAX_ID_CHARS),
        "lane": _optional_id(raw.get("lane") or raw.get("slot_tag"), MAX_SHORT_ID_CHARS),
        "worker_id": _optional_id(raw.get("worker_id") or raw.get("worker"), MAX_SHORT_ID_CHARS),
        "experiment_id": _optional_id(raw.get("experiment_id") or raw.get("policy_id"), MAX_SHORT_ID_CHARS),
        "step": _strict_int(raw.get("step"), "step", nonneg=True),
        "hypothesis": _sanitize_text(raw.get("hypothesis"), MAX_HYPOTHESIS_CHARS),
        "verdict": verdict, "usage": _parse_usage(raw.get("usage")),
        "channels": tuple(_channel_from_inline(ch) for ch in (raw.get("output_channels") or ())),
    }


def _records_share_attempt(group: dict[str, Any], rec: dict[str, Any]) -> bool:
    if rec["producer_ref"] or group["producer_refs"]:
        if not rec["producer_ref"] or not group["producer_refs"] or any(
            group[key] != rec[key] for key in ("experiment_id", "worker_id", "lane", "step")
        ):
            return False
        trial = rec["linked_trial"] if rec["source"] == "synth_containers" else rec["attempt_id"]
        known_trial = group["harbor_attempt_id"] or group["linked_harbor_trial_id"]
        return bool(
            (trial and trial == known_trial)
            or (rec["rollout_id"] and rec["rollout_id"] in group["rollout_ids"])
        )
    trial = rec["linked_trial"]
    if trial is None and rec["source"] != "synth_containers":
        trial = rec["attempt_id"]
    exact_trial = trial is not None and trial in group["attempt_ids"]
    exact_rollout = rec["rollout_id"] is not None and rec["rollout_id"] in group["rollout_ids"]
    if not (exact_trial or exact_rollout):
        return False
    known_trial = group["harbor_attempt_id"] or group["linked_harbor_trial_id"]
    if any(
        group[key] is not None and rec[key] is not None and group[key] != rec[key]
        for key in ("experiment_id", "lane", "step")
    ) or (known_trial is not None and trial is not None and known_trial != trial):
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "attempt identity crosses settlements")
    return True


def _merge_record_into_group(target: dict[str, Any], rec: dict[str, Any]) -> None:
    src = rec["source"]
    if rec["producer_ref"]:
        target["producer_refs"].add(rec["producer_ref"])
    if src == "harbor" and rec["attempt_id"]:
        target["harbor_attempt_id"] = rec["attempt_id"]
    if rec["attempt_id"]:
        if src != "synth_containers":
            target["attempt_ids"].add(rec["attempt_id"])
        if target["primary_attempt_id"] is None or src == "harbor":
            target["primary_attempt_id"] = rec["attempt_id"]
    if rec["linked_trial"]:
        target["linked_harbor_trial_id"] = target["linked_harbor_trial_id"] or rec["linked_trial"]
        target["attempt_ids"].add(rec["linked_trial"])
        target["primary_attempt_id"] = target["primary_attempt_id"] or rec["linked_trial"]
    if rec["rollout_id"]:
        target["rollout_ids"].add(rec["rollout_id"])
        target["container_rollout_id"] = target["container_rollout_id"] or rec["rollout_id"]
    if rec["sandbox_id"]:
        if target["sandbox_id"] and target["sandbox_id"] != rec["sandbox_id"]:
            raise EvidenceJoinError(EvidenceJoinCode.SANDBOX_IDENTITY_CONFLICT, f"attempt binds both {target['sandbox_id']!r} and {rec['sandbox_id']!r}")
        target["sandbox_id"] = rec["sandbox_id"]
    for field in ("experiment_id", "worker_id", "lane", "hypothesis", "step"):
        if target[field] is None and rec[field] is not None:
            target[field] = rec[field]
    prior = target["verdicts"].get(src)
    if prior and prior.verdict in _TERMINAL_VERDICTS and rec["verdict"].verdict in _TERMINAL_VERDICTS and prior.verdict != rec["verdict"].verdict:
        target["replay_conflict"] = True
    elif prior is None or prior.verdict is VerifierStatus.UNAVAILABLE:
        target["verdicts"][src] = rec["verdict"]
    target["sources"].add(src)
    target["usage"] = _merge_usage(target["usage"], rec["usage"])
    target["channels"] = _merge_channels(target["channels"], rec["channels"])


def _new_group() -> dict[str, Any]:
    return {
        "producer_refs": set(), "linked_harbor_trial_id": None,
        "sources": set(), "attempt_ids": set(), "rollout_ids": set(), "verdicts": {}, "usage": AttemptUsage(),
        "channels": (), "replay_conflict": False,
        **dict.fromkeys(("harbor_attempt_id", "primary_attempt_id", "experiment_id", "sandbox_id", "worker_id", "lane", "step", "hypothesis", "container_rollout_id")),
    }


def deduplicate_execution_records(records: Sequence[Mapping[str, Any]], *, source_id: str, run_id: str) -> tuple[tuple[JoinedAttemptEvidence, ...], AttemptCounts]:
    """Merge Harbor, Synth Containers, and Hillclimb records into single deduplicated attempts."""
    _require_id(source_id, "source_id")
    _require_id(run_id, "run_id")
    order = {"hillclimb": 0, "harbor": 1, "synth_containers": 2}
    normalized = sorted(
        (_normalize_record(raw, expected_run_id=run_id) for raw in records),
        key=lambda r: (order[r["source"]], r["step"] if r["step"] is not None else -1, r["lane"] or "", r["attempt_id"] or r["rollout_id"] or ""),
    )
    groups: list[dict[str, Any]] = []
    dedup_containers = 0
    for rec in normalized:
        matches = [group for group in groups if _records_share_attempt(group, rec)]
        if len(matches) > 1:
            raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "attempt matches multiple settlements")
        if matches:
            target, = matches
            if rec["source"] == "synth_containers" and (target["sources"] & {"harbor", "hillclimb"}):
                dedup_containers += 1
        else:
            groups.append(target := _new_group())
        _merge_record_into_group(target, rec)
    entries: list[JoinedAttemptEvidence] = []
    for idx, g in enumerate(groups[:MAX_EXPERIMENTS]):
        verdict = VerifierVerdict(VerifierStatus.IN_DOUBT, reason="conflicting_replay_verdict") if g["replay_conflict"] else _merge_verdict(g["verdicts"].get("harbor"), g["verdicts"].get("synth_containers"), g["verdicts"].get("hillclimb"))
        lane, wid = g["lane"], g["worker_id"]
        if wid is None and lane is not None:
            wid = match["worker"] if (match := _WORKER_TAG.match(lane)) else lane
        key = (g["primary_attempt_id"] or g["container_rollout_id"] or lane or wid or g["experiment_id"] or g["sandbox_id"] or f"attempt-{idx + 1}")[:MAX_SHORT_ID_CHARS]
        ident = QualifiedIdentity(source_id, run_id, g["experiment_id"], g["primary_attempt_id"], g["sandbox_id"], wid, lane)
        entries.append(JoinedAttemptEvidence(key, g["step"], ident, g["hypothesis"], verdict, g["channels"], g["usage"], tuple(sorted(g["sources"])), g["container_rollout_id"], tuple(sorted(g["producer_refs"]))[:8],
            g["harbor_attempt_id"] or g["linked_harbor_trial_id"],
        ))
    result = tuple(sorted(entries, key=lambda e: (e.step is None, e.step or 0, e.identity.lane or "", e.row_key)))
    tally = {s: sum(e.verifier_verdict.verdict is s for e in result) for s in VerifierStatus}
    return result, AttemptCounts(len(result), *(tally[s] for s in VerifierStatus), dedup_containers)


def _parse_json_obj(raw: bytes, *, strict_type: str | None = None) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        if strict_type is not None:
            raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, f"{strict_type} must be a JSON object")
        return None
    return parsed


def _read_doc(root: Path, name: str, *, jsonl: bool = False):
    data, total, reason = _open_no_follow_bytes(root, (name,), MAX_RECORD_FILE_BYTES)
    if reason == "channel_missing":
        return [] if jsonl else None
    if reason is not None:
        raise EvidenceJoinError(EvidenceJoinCode.UNSAFE_FILE, f"{name}: {reason}")
    assert data is not None and total is not None
    if total > MAX_RECORD_FILE_BYTES:
        raise EvidenceJoinError(EvidenceJoinCode.FILE_TOO_LARGE, name)
    if jsonl:
        return [row for line in data.splitlines() if (row := _parse_json_obj(line)) is not None]
    return _parse_json_obj(data, strict_type=name)


def _hypotheses_by_tag(checkpoint: Mapping[str, Any] | None) -> tuple[dict[str, str], dict[str, str]]:
    hypotheses: dict[str, str] = {}
    policy_by_tag: dict[str, str] = {}
    if isinstance(candidates := (checkpoint or {}).get("candidates"), Mapping):
        for cand_id, item in candidates.items():
            policy = item.get("policy") if isinstance(item, Mapping) else None
            for line in policy.splitlines() if isinstance(policy, str) else ():
                if match := _HYPOTHESIS_LINE.match(line.strip()):
                    tag = match["tag"][:MAX_SHORT_ID_CHARS]
                    if text := _sanitize_text(match["text"], MAX_HYPOTHESIS_CHARS):
                        hypotheses[tag] = text
                    policy_by_tag[tag] = str(cand_id)[:MAX_SHORT_ID_CHARS]
    for outcome in (checkpoint or {}).get("outcomes") or ():
        if isinstance(outcome, Mapping) and (tag := _optional_id(outcome.get("tag"), MAX_SHORT_ID_CHARS)) and tag not in hypotheses and isinstance(policy := outcome.get("policy_code"), str):
            lines = [ln.strip() for ln in policy.splitlines() if ln.strip()]
            if lines and (match := _HYPOTHESIS_LINE.match(lines[-1])) and (text := _sanitize_text(match["text"], MAX_HYPOTHESIS_CHARS)):
                hypotheses[tag] = text
    return hypotheses, policy_by_tag


def _hillclimb_records_from_run(
    run_id: str, events: Sequence[dict[str, Any]], checkpoint: Mapping[str, Any] | None, receipt: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    hypotheses, policy_by_tag = _hypotheses_by_tag(checkpoint)
    flags, tok_rec = (checkpoint or {}).get("flags"), (receipt or {}).get("tokens_used")
    no_tok = (isinstance(flags, Mapping) and flags.get("saw_tokens") is False) or (isinstance(tok_rec, Mapping) and tok_rec.get("state") == "unavailable")
    tok_reason = _sanitize_text(tok_rec.get("reason_code"), 64) if isinstance(tok_rec, Mapping) and no_tok else ("tokens_unreported" if no_tok else None)
    slots: dict[str, dict[str, Any]] = {}

    def _slot(tag: str, status: str = "pending", **extra: Any) -> dict[str, Any]:
        return slots.setdefault(tag, {
            "source": "hillclimb", "run_id": run_id, "lane": tag, "attempt_id": None, "sandbox_id": None,
            "experiment_id": policy_by_tag.get(tag), "step": None, "hypothesis": hypotheses.get(tag),
            "status": status, "reward": None, "reason": None, "exit_code": None, "usage": {}, **extra,
        })

    for ev in events:
        if not (tag := _optional_id(ev.get("slot_tag") or ev.get("tag") or ev.get("lane_id"), MAX_SHORT_ID_CHARS)) or tag == "seed":
            continue
        slot = _slot(tag)
        if type(ev.get("step")) is int and ev["step"] >= 0:
            slot["step"] = ev["step"]
        for dst, src_key, lim in (("attempt_id", "attempt_id", MAX_SHORT_ID_CHARS), ("sandbox_id", "sandbox_id", MAX_ID_CHARS), ("experiment_id", "policy_id", MAX_SHORT_ID_CHARS)):
            if ev.get(src_key) is not None:
                slot[dst] = _optional_id(ev.get(src_key), lim)
        for key in () if no_tok else ("input_tokens", "output_tokens", "cached_tokens", "total_tokens"):
            if ev.get(key) is not None:
                slot["usage"][key] = _strict_int(ev.get(key), key, nonneg=True)
        if ev.get("spent_micros") is not None:
            slot["usage"]["cost_usd_micros"] = _strict_int(ev.get("spent_micros"), "spent_micros", nonneg=True)
        kind = ev.get("kind")
        if kind == "settled":
            if ev.get("turns") is not None:
                slot["usage"]["turns"] = _strict_int(ev.get("turns"), "turns", nonneg=True)
            slot["status"], slot["reward"] = ev.get("eval_status") or "passed", _strict_float(ev.get("val_score"), "val_score")
        elif kind == "lane_failed":
            slot["status"], slot["reason"] = "failed", _sanitize_text(f"{ev.get('error_type', 'error')}: {ev.get('error', '')}", MAX_REASON_CHARS)
        elif kind == "lane_abandoned_on_restart":
            slot["status"], slot["reason"] = "cancelled", "abandoned_on_restart"
        elif kind == "promotion_reviewed" and slot["status"] == "pending":
            slot["reason"] = _sanitize_text(ev.get("reason"), MAX_REASON_CHARS)
    for o in (checkpoint or {}).get("outcomes") or ():
        if not isinstance(o, Mapping) or not (tag := _optional_id(o.get("tag"), MAX_SHORT_ID_CHARS)) or tag == "seed":
            continue
        slot = _slot(
            tag, o.get("status") or "unavailable",
            attempt_id=_optional_id(o.get("attempt_id"), MAX_SHORT_ID_CHARS), sandbox_id=_optional_id(o.get("sandbox_id"), MAX_ID_CHARS),
            step=_strict_int(o.get("step"), "outcome.step", nonneg=True), reward=_strict_float(o.get("score"), "outcome.score"),
            reason=_sanitize_text(o.get("summary"), MAX_REASON_CHARS), exit_code=_strict_int(o.get("exit_code"), "outcome.exit_code"),
        )
        if slot["usage"].get("wall_ms") is None and (ws := _strict_float(o.get("wall_seconds"), "outcome.wall_seconds")) is not None and ws >= 0:
            slot["usage"]["wall_ms"] = round(ws * 1000)
    return [
        {**slot, "usage": ({**slot["usage"], "reason_code": tok_reason} if tok_reason and not any(slot["usage"].get(k) is not None for k in _USAGE_FIELDS) else dict(slot["usage"]))}
        for slot in slots.values()
    ]


def _producer_channels(root: Path, worker: str, layout: object, trial: str) -> list[dict[str, Any]]:
    if layout == "local":
        verifier = ("work", worker, "logs", "verifier")
        token, _, _ = _open_no_follow_bytes(root, (*verifier, "trial_id.txt"), MAX_ID_CHARS)
        if token is None or token.decode("utf-8", errors="replace").strip() != trial:
            return []
        channels = [
            read_bounded_channel(root, (*verifier, *tail[1:]), name)
            for name, tail in _SLOT_CHANNELS if tail[0] == "verifier"
        ]
    elif isinstance(layout, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", layout):
        trial_path = ("work", worker, f"{layout}_trial")
        raw, _, _ = _open_no_follow_bytes(root, (*trial_path, "result.json"), MAX_CHANNEL_READ_BYTES)
        result = _parse_json_obj(raw) if raw is not None else None
        if (
            result is None or type(result.get("schema_version")) is not int
            or result["schema_version"] != 1 or result.get("id") != trial
        ):
            return []
        channels = [
            read_bounded_channel(root, (*trial_path, *tail), name)
            for name, tail in (
                ("verifier/stdout", ("verifier", "test-stdout.txt")),
                ("verifier/stderr", ("verifier", "test-stderr.txt")),
                *_SLOT_CHANNELS[2:],
            )
        ]
    else:
        return []
    return [channel.to_dict() for channel in channels if channel.state is not ChannelState.UNAVAILABLE]


def _settled_producer_records(
    root: Path, events: Sequence[dict[str, Any]], run_id: str,
) -> tuple[list[dict[str, Any]], set[tuple[str, int]]]:
    records: list[dict[str, Any]] = []
    bound: set[tuple[str, int]] = set()
    locations: dict[tuple[str, str], tuple[str, int, str]] = {}
    harbor_rollouts: dict[str, str] = {}
    sequences: set[int] = set()
    for event in events:
        evidence = event.get("attempt_evidence")
        if event.get("kind") != "settled" or evidence is None:
            continue
        if not isinstance(evidence, Mapping) or evidence.get("schema") != "hillclimb.attempt-evidence.v1":
            continue
        worker = evidence.get("worker")
        experiment = evidence.get("experiment_id")
        step, seq = evidence.get("step"), event.get("seq")
        attempts = evidence.get("attempts")
        if (
            event.get("run_id") != run_id or evidence.get("run_id") != run_id
            or not isinstance(worker, str) or _optional_id(worker, MAX_SHORT_ID_CHARS) != worker
            or worker != event.get("slot_tag") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", worker)
            or not isinstance(experiment, str) or _optional_id(experiment, MAX_SHORT_ID_CHARS) != experiment
            or experiment != event.get("policy_id")
            or type(step) is not int or step < 0 or step != event.get("step")
            or type(seq) is not int or seq < 1 or seq in sequences
            or not isinstance(attempts, list) or not 1 <= len(attempts) <= MAX_EXPERIMENTS
        ):
            raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "producer evidence is not bound to its settlement")
        sequences.add(seq)
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "invalid producer attempt")
            source = attempt.get("source")
            trial, rollout = attempt.get("harbor_trial_id"), attempt.get("rollout_id")
            if (
                source not in ("harbor", "synth_containers")
                or (source == "harbor" and (trial is None or rollout is not None))
                or (source == "synth_containers" and rollout is None)
                or any(
                    value is not None and (not isinstance(value, str) or _optional_id(value, MAX_SHORT_ID_CHARS) != value)
                    for value in (trial, rollout)
                )
            ):
                raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "producer attempt lacks exact references")
            coordinate = (worker, step, experiment)
            for namespace, ref in (("harbor", trial), ("synth_containers", rollout)):
                if ref is not None and locations.setdefault((namespace, ref), coordinate) != coordinate:
                    raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "producer reference reused by another settlement")
            if trial is not None and rollout is not None and harbor_rollouts.setdefault(trial, rollout) != rollout:
                raise EvidenceJoinError(EvidenceJoinCode.INVALID_RECORD, "Harbor trial bound to multiple rollouts")
            records.append({
                "source": source, "run_id": run_id, "lane": worker, "worker_id": worker,
                "experiment_id": experiment, "step": step,
                "attempt_id": trial if source == "harbor" else rollout,
                "harbor_trial_id": trial if source == "synth_containers" else None,
                "rollout_id": rollout, "sandbox_id": attempt.get("sandbox_id"),
                "status": attempt.get("status"), "reward": attempt.get("reward"),
                "exit_code": attempt.get("exit_code"),
                "usage": attempt.get("usage"),
                "producer_ref": f"events.jsonl:seq:{seq}",
                "output_channels": _producer_channels(root, worker, attempt.get("channel_layout"), trial)
                if source == "harbor" and trial is not None else (),
            })
            bound.add((worker, step))
    return records, bound


def join_ar_run_evidence(
    run_dir: Path, *, source_id: str, harbor_records: Sequence[Mapping[str, Any]] = (),
    container_records: Sequence[Mapping[str, Any]] = (), expected_run_id: str | None = None,
) -> JoinedRunEvidence:
    """Read-only join of a Temper AR run directory with Harbor and Synth Containers records."""
    _require_id(source_id, "source_id")
    if not run_dir.is_dir() or run_dir.is_symlink():
        raise EvidenceJoinError(EvidenceJoinCode.NOT_RUN_DIRECTORY, str(run_dir))
    events, transitions = _read_doc(run_dir, "events.jsonl", jsonl=True), _read_doc(run_dir, "temper_transitions.jsonl", jsonl=True)
    checkpoint, receipt, summary = _read_doc(run_dir, "temper_checkpoint.json"), _read_doc(run_dir, "receipt.json"), _read_doc(run_dir, "summary.json")
    observed = {
        _require_id(doc["run_id"], f"{name}.run_id")
        for name, doc in (("temper_checkpoint.json", checkpoint), ("receipt.json", receipt), ("summary.json", summary))
        if doc is not None and doc.get("run_id") is not None
    } | {row["run_id"] for row in events if isinstance(row.get("run_id"), str)}
    if expected_run_id is not None:
        _require_id(expected_run_id, "expected_run_id")
        if observed and observed != {expected_run_id}:
            raise EvidenceJoinError(EvidenceJoinCode.RUN_IDENTITY_MISMATCH, f"run files carry {sorted(observed)}, expected {expected_run_id!r}")
        run_id = expected_run_id
    elif len(observed) > 1:
        raise EvidenceJoinError(EvidenceJoinCode.RUN_IDENTITY_MISMATCH, f"multiple run_ids: {sorted(observed)}")
    else:
        run_id = next(iter(observed), run_dir.name)
    producer_records, producer_slots = _settled_producer_records(run_dir, events, run_id)
    legacy = _hillclimb_records_from_run(run_id, events, checkpoint, receipt)
    legacy_by_slot = {(record["lane"], record["step"]): record for record in legacy}
    for record in producer_records:
        slot = legacy_by_slot.get((record["lane"], record["step"]), {})
        record["hypothesis"] = slot.get("hypothesis")
    combined = [
        *(record for record in legacy if (record["lane"], record["step"]) not in producer_slots),
        *producer_records,
        *({"source": "harbor", **dict(r)} for r in harbor_records),
        *({"source": "synth_containers", **dict(r)} for r in container_records),
    ]
    entries, counts = deduplicate_execution_records(combined, source_id=source_id, run_id=run_id)
    lifecycle = _sanitize_text((receipt or {}).get("status") or (summary or {}).get("status") or ((checkpoint or {}).get("machine") or {}).get("phase"), 32) or "unavailable"
    algorithm = _sanitize_text((receipt or {}).get("algorithm") or (summary or {}).get("algorithm"), 64)
    topology = _sanitize_text((receipt or {}).get("topology") or (summary or {}).get("topology"), 64)
    defn = transitions[0].get("definition") if transitions else None
    backend_digest = _sanitize_text(defn.get("digest"), 96) if isinstance(defn, Mapping) else None
    semantic = {
        "schema_version": AR_EVIDENCE_SCHEMA, "source_id": source_id, "run_id": run_id, "lifecycle": lifecycle,
        "algorithm": algorithm, "topology": topology, "temper_backend_digest": backend_digest,
        "counts": counts.to_dict(), "entries": [e.to_dict() for e in entries],
    }
    digest = "sha256:" + hashlib.sha256(json.dumps(semantic, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    return JoinedRunEvidence(source_id, run_id, lifecycle, algorithm, topology, backend_digest, counts, entries, digest)


def resolve_worker_evidence(joined: JoinedRunEvidence, selected_key: str | None) -> JoinedAttemptEvidence | None:
    """Resolve one attempt entry by row key, attempt, lane, experiment, sandbox, worker, or rollout ID."""
    if not joined.entries or selected_key is None:
        return joined.entries[0] if joined.entries else None
    for getter in (lambda e: e.row_key, lambda e: e.identity.attempt_id, lambda e: e.identity.lane, lambda e: e.identity.experiment_id, lambda e: e.identity.sandbox_id, lambda e: e.identity.worker_id, lambda e: e.container_rollout_id):
        matches = [entry for entry in joined.entries if getter(entry) == selected_key]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def match_swarm_worker(workers: Sequence[Mapping[str, Any]], selected: str) -> dict[str, Any] | None:
    """Match a Glyph AR-swarm worker dict by id, attempt_id, lane, experiment_id, or sandbox_id."""
    for field in ("id", "attempt_id", "lane", "experiment_id", "sandbox_id"):
        matches = [worker for worker in workers if worker.get(field) == selected]
        if matches:
            return dict(matches[0]) if len(matches) == 1 else None
    return None


def to_worker_evidence_fields(entry: JoinedAttemptEvidence) -> dict[str, Any]:
    """Bounded dict of optional ``ar-swarm-worker`` schema fields for one joined attempt."""
    return {
        "experiment_id": entry.identity.experiment_id, "attempt_id": entry.identity.attempt_id, "sandbox_id": entry.identity.sandbox_id,
        "hypothesis": entry.hypothesis, "verifier_verdict": entry.verifier_verdict.to_dict(),
        "output_channels": [ch.to_dict(max_lines=MAX_BOARD_CHANNEL_LINES, max_chars=MAX_BOARD_LINE_CHARS) for ch in entry.output_channels[:MAX_BOARD_CHANNELS]],
        "usage": entry.usage.to_dict(), "merged_sources": list(entry.merged_sources),
        **({"producer_refs": list(entry.producer_refs)} if entry.producer_refs else {}),
        **({"harbor_trial_id": entry.harbor_trial_id} if entry.harbor_trial_id else {}),
        **({"container_rollout_id": entry.container_rollout_id} if entry.container_rollout_id else {}),
    }


def attach_evidence_to_snapshot(snapshot: dict[str, Any], joined: JoinedRunEvidence) -> dict[str, Any]:
    """Attach source-qualified joined evidence onto an ``ar_swarm`` board snapshot."""
    enriched: list[dict[str, Any]] = []
    matched: set[str] = set()
    for w in snapshot.get("workers") or ():
        if attempt := w.get("attempt_id"):
            matches = [entry for entry in joined.entries if entry.identity.attempt_id == attempt]
            entry = matches[0] if len(matches) == 1 else None
        else:
            key = w.get("id") or w.get("lane")
            entry = resolve_worker_evidence(joined, key) if key is not None else None
        if entry is not None:
            matched.add(entry.row_key)
        enriched.append({**w, **to_worker_evidence_fields(entry)} if entry is not None else dict(w))
    for e in joined.entries:
        if e.row_key not in matched:
            score = e.verifier_verdict.reward if e.verifier_verdict.reward_state == "measured" else None
            enriched.append({"id": e.row_key, "role": "worker", "status": e.verifier_verdict.verdict.value, "lane": e.identity.lane, "best_score": score, **to_worker_evidence_fields(e)})
    return {**snapshot, "source_id": joined.source_id, "evidence_counts": joined.counts.to_dict(), "content_sha256": joined.content_sha256, "workers": enriched[:LIMITS.glyph_ar_board_items_max]}


def build_rex_evidence_snapshot(joined: JoinedRunEvidence, *, revision: int, selected_key: str | None = None) -> dict[str, Any]:
    """Build a revision-pinned, source-qualified Rex evidence snapshot with replay parity."""
    if type(revision) is not int or revision <= 0:
        raise EvidenceJoinError(EvidenceJoinCode.INVALID_MEASUREMENT, "revision must be a positive integer")
    sel = resolve_worker_evidence(joined, selected_key) if selected_key is not None else None
    return {
        "schema_version": REX_EVIDENCE_SCHEMA, "source_id": joined.source_id, "run_id": joined.run_id, "revision": revision,
        "lifecycle": joined.lifecycle, "temper_backend_digest": joined.temper_backend_digest, "content_sha256": joined.content_sha256,
        "counts": joined.counts.to_dict(), "selected_key": sel.row_key if sel is not None else selected_key,
        "trial_link": f"synth://trial/{joined.source_id}/{sel.row_key}@rev={revision}" if sel is not None else None,
        "selected": sel.to_dict() if sel is not None else None,
        "entries": [
            {
                "row_key": e.row_key, "qualified_ref": e.identity.qualified_ref(), "worker_id": e.identity.worker_id,
                "lane": e.identity.lane, "experiment_id": e.identity.experiment_id, "attempt_id": e.identity.attempt_id,
                "sandbox_id": e.identity.sandbox_id, "verdict": e.verifier_verdict.verdict.value,
                "reward": e.verifier_verdict.reward, "reward_state": e.verifier_verdict.reward_state, "merged_sources": list(e.merged_sources),
            }
            for e in joined.entries
        ],
    }
