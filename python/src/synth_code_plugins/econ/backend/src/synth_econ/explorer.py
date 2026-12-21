"""Zero-credential public benchmark explorer, question intake, and resumable 0o600 session store."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

__all__ = [
    "PUBLIC_BENCHMARK_RESULTS",
    "EconSession",
    "EconSessionStore",
    "PublicResultEntry",
    "PublicResultsExplorer",
]

_SESSION_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MAX_SESSION_BYTES: Final[int] = 4 * 1024 * 1024


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Disallowed JSON constant {token!r} in econ session")


def _read_regular_session_json(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(f"Session file {path} must be a regular non-symlink file") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"Session file {path} must be a regular non-symlink file")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_MAX_SESSION_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_SESSION_BYTES:
        raise ValueError(f"Session file {path} exceeds maximum allowed size")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Corrupt econ session JSON at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"Corrupt econ session JSON at {path}: root must be an object")
    return data


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class PublicResultEntry:
    """OSS-clean public mathematical-economics benchmark result entry."""

    result_id: str
    title: str
    topic: str
    statement_latex: str
    assumptions: tuple[str, ...]
    trust_summary: str
    reference_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "result_id": self.result_id,
            "title": self.title,
            "topic": self.topic,
            "statement_latex": self.statement_latex,
            "assumptions": list(self.assumptions),
            "trust_summary": self.trust_summary,
            "reference_note": self.reference_note,
        }


PUBLIC_BENCHMARK_RESULTS: Final[tuple[PublicResultEntry, ...]] = (
    PublicResultEntry(
        result_id="cournot-duopoly-uniqueness",
        title="Symmetric Cournot Duopoly Equilibrium Uniqueness",
        topic="industrial_organization",
        statement_latex=r"q^* = \frac{a - c}{3b}, \quad P^* = \frac{a + 2c}{3}",
        assumptions=("Linear inverse demand P(Q) = a - bQ", "a > c >= 0", "b > 0"),
        trust_summary="Public textbook benchmark; formalization and audit tracked separately.",
        reference_note="Classic Cournot (1838) two-firm quantity competition equilibrium.",
    ),
    PublicResultEntry(
        result_id="rubinstein-bargaining-spe",
        title="Rubinstein Alternating-Offers Bargaining Unique SPE",
        topic="game_theory",
        statement_latex=r"x^* = \frac{1 - \delta_2}{1 - \delta_1 \delta_2}",
        assumptions=("Complete information", "Discount factors 0 < delta_1, delta_2 < 1", "Unit surplus"),
        trust_summary="Public textbook benchmark; stationary subgame-perfect equilibrium.",
        reference_note="Rubinstein (1982) perfect equilibrium in a bargaining model.",
    ),
    PublicResultEntry(
        result_id="mm1-queue-stability",
        title="M/M/1 Dynamic Queue Ergodic Stability & Mean Wait",
        topic="operations_economics",
        statement_latex=r"W_q = \frac{\lambda}{\mu(\mu - \lambda)} \quad \text{for } \rho = \frac{\lambda}{\mu} < 1",
        assumptions=("Poisson arrivals rate lambda >= 0", "Exponential service rate mu > lambda", "FIFO discipline"),
        trust_summary="Public textbook benchmark; stability fails sharply as rho -> 1.",
        reference_note="Standard queueing-theory benchmark for dynamic congestion pricing.",
    ),
    PublicResultEntry(
        result_id="vickrey-dominant-strategy",
        title="Second-Price Sealed-Bid (Vickrey) Auction Truthful Bidding",
        topic="mechanism_design",
        statement_latex=r"b_i^*(v_i) = v_i \quad \forall v_i \in [0, \bar{v}]",
        assumptions=("Private independent values", "Quasilinear risk-neutral utility", "No collusion"),
        trust_summary="Public textbook benchmark; weakly dominant strategy incentive compatibility.",
        reference_note="Vickrey (1961) counterspeculation and sealed-bid tenders.",
    ),
)


class PublicResultsExplorer:
    """Zero-credential explorer over curated public mathematical-economics results."""

    requires_credentials: Final[bool] = False

    def __init__(self, entries: tuple[PublicResultEntry, ...] = PUBLIC_BENCHMARK_RESULTS) -> None:
        self._entries = tuple(entries)
        self._by_id = {entry.result_id: entry for entry in self._entries}

    def list_results(
        self,
        *,
        topic: str | None = None,
        query: str | None = None,
    ) -> list[PublicResultEntry]:
        """Browse public benchmark entries with zero credentials or network access."""
        results = list(self._entries)
        if topic:
            topic_norm = topic.strip().lower()
            results = [entry for entry in results if entry.topic.lower() == topic_norm]
        if query:
            needle = query.strip().lower()
            results = [
                entry
                for entry in results
                if needle in entry.title.lower()
                or needle in entry.result_id.lower()
                or needle in entry.topic.lower()
                or needle in entry.reference_note.lower()
            ]
        return results

    def get_result(self, result_id: str) -> PublicResultEntry:
        if result_id not in self._by_id:
            raise KeyError(f"Unknown public result {result_id!r}")
        return self._by_id[result_id]

    def topics(self) -> tuple[str, ...]:
        return tuple(sorted({entry.topic for entry in self._entries}))


@dataclass(frozen=True, slots=True)
class EconSession:
    """Resumable local research session stored with strict ``0o600`` permissions."""

    session_id: str
    title: str
    question: str
    topic: str = "microeconomics"
    stage: str = "intake_novelty"
    assumptions: tuple[str, ...] = ()
    counterexamples: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    target_path: str | None = None
    target_sha256: str | None = None
    created_at: str = field(default_factory=_utc_now)
    updated_at: str = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not _SESSION_ID_RE.fullmatch(self.session_id):
            raise ValueError(f"Invalid session_id {self.session_id!r}")
        if not self.title.strip():
            raise ValueError("Session title must be non-empty")
        if not self.question.strip():
            raise ValueError("Session question must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "question": self.question,
            "topic": self.topic,
            "stage": self.stage,
            "assumptions": list(self.assumptions),
            "counterexamples": list(self.counterexamples),
            "notes": list(self.notes),
            "target_path": self.target_path,
            "target_sha256": self.target_sha256,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EconSession:
        if not isinstance(raw, dict):
            raise TypeError("EconSession payload must be a JSON object")
        for req_key in ("session_id", "title", "question"):
            if req_key not in raw or not isinstance(raw[req_key], str):
                raise ValueError(f"EconSession missing valid string field {req_key!r}")
        for seq_key in ("assumptions", "counterexamples", "notes"):
            val = raw.get(seq_key, ())
            if isinstance(val, (str, bytes)) or not isinstance(val, (list, tuple)):
                raise TypeError(f"EconSession field {seq_key!r} must be a list")
        return cls(
            session_id=raw["session_id"],
            title=raw["title"],
            question=raw["question"],
            topic=str(raw.get("topic", "microeconomics")),
            stage=str(raw.get("stage", "intake_novelty")),
            assumptions=tuple(str(item) for item in raw.get("assumptions", ())),
            counterexamples=tuple(str(item) for item in raw.get("counterexamples", ())),
            notes=tuple(str(item) for item in raw.get("notes", ())),
            target_path=raw.get("target_path"),
            target_sha256=raw.get("target_sha256"),
            created_at=str(raw.get("created_at") or _utc_now()),
            updated_at=str(raw.get("updated_at") or _utc_now()),
        )


class EconSessionStore:
    """Zero-credential local ``0o600`` session store for question intake and resumption."""

    requires_credentials: Final[bool] = False

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _ensure_root(self) -> None:
        if self.root.is_symlink():
            raise PermissionError(f"Refusing symlink session directory: {self.root}")
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _session_path(self, session_id: str) -> Path:
        if not _SESSION_ID_RE.fullmatch(session_id):
            raise ValueError(f"Invalid session_id {session_id!r}")
        return self.root / f"{session_id}.json"

    def bring_question(
        self,
        *,
        title: str,
        question: str,
        assumptions: tuple[str, ...] | list[str] = (),
        topic: str = "microeconomics",
        session_id: str | None = None,
    ) -> EconSession:
        """Create and persist a new research session with zero credentials."""
        sid = session_id or f"econ-{uuid4().hex[:10]}"
        session = EconSession(
            session_id=sid,
            title=title.strip(),
            question=question.strip(),
            topic=topic.strip() or "microeconomics",
            assumptions=tuple(a.strip() for a in assumptions if isinstance(a, str) and a.strip()),
        )
        self.save_session(session)
        return session

    def save_session(self, session: EconSession) -> Path:
        """Atomically persist a session JSON file with strict ``0o600`` permissions."""
        self._ensure_root()
        target = self._session_path(session.session_id)
        try:
            existing = target.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if stat.S_ISLNK(existing.st_mode):
                raise PermissionError(f"Refusing symlink session file: {target}")
            if not stat.S_ISREG(existing.st_mode):
                raise PermissionError(f"Refusing non-regular session file: {target}")
        tmp_path = self.root / f".{session.session_id}.{uuid4().hex[:8]}.tmp"
        payload = json.dumps(session.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
            os.chmod(target, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return target

    def resume_session(self, session_id: str) -> EconSession:
        """Load a previously saved session from disk, refusing symlinks."""
        if self.root.is_symlink():
            raise PermissionError(f"Refusing symlink session directory: {self.root}")
        target = self._session_path(session_id)
        try:
            data = _read_regular_session_json(target)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"Session {session_id!r} not found") from exc
        return EconSession.from_dict(data)

    def update_session(
        self,
        session_id: str,
        *,
        stage: str | None = None,
        note: str | None = None,
        counterexample: str | None = None,
        target_path: str | None = None,
        target_sha256: str | None = None,
    ) -> EconSession:
        """Advance stage, append notes/counterexamples, or record pinned target metadata."""
        current = self.resume_session(session_id)
        updated = replace(
            current,
            stage=stage if stage is not None else current.stage,
            notes=(*current.notes, note.strip()) if note and note.strip() else current.notes,
            counterexamples=(
                (*current.counterexamples, counterexample.strip())
                if counterexample and counterexample.strip()
                else current.counterexamples
            ),
            target_path=target_path if target_path is not None else current.target_path,
            target_sha256=target_sha256 if target_sha256 is not None else current.target_sha256,
            updated_at=_utc_now(),
        )
        self.save_session(updated)
        return updated

    def list_sessions(self) -> list[EconSession]:
        """List all saved regular JSON sessions in deterministic order."""
        if self.root.is_symlink():
            raise PermissionError(f"Refusing symlink session directory: {self.root}")
        if not self.root.exists():
            return []
        sessions: list[EconSession] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            sessions.append(EconSession.from_dict(_read_regular_session_json(path)))
        return sessions
