"""Local, source-only authoring continuity. See SUB-1962.

The host supplies a private profile directory, current thread authority and a
trusted cookbook entry. No method loads the plugin or accepts a conversation.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from ..plugin_sdk import (
    SchemaCatalog,
    SdkErrorCode,
    SdkValidationError,
    assert_no_private_sdk_imports,
    load_plugin_manifest,
)
from ..plugin_sdk.compat import COMPAT_REPORT_SCHEMA_VERSION, HostCompatibilityProfile
from ..plugin_sdk.contracts import parse_semver

__all__ = ("DraftBook", "Recipe", "Revision", "check_context")

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_SOURCE = re.compile(
    r"(?:tests/test_[a-z0-9_]+\.py|views/[a-z0-9_-]+\.toml|plugin\.toml|[a-zA-Z0-9_-]+\.py|SKILL\.md)"
)
_MAX_BYTES = 512 * 1024


def check_context() -> dict:
    """The compatibility inputs a current author sandbox must report."""
    host = HostCompatibilityProfile()
    return {
        "schema": COMPAT_REPORT_SCHEMA_VERSION,
        "host_versions": host.host_versions_map(),
        "fixture_revisions": dict(host.fixture_revisions),
    }


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Recipe:
    skill: str
    recipe: str
    version: str
    host: str
    sdk: int
    tool: str
    fixture_digest: str
    objective_id: str

    def __post_init__(self) -> None:
        for name in (
            self.skill,
            self.recipe,
            self.version,
            self.host,
            self.tool,
            self.objective_id,
        ):
            if not _NAME.fullmatch(name):
                raise ValueError("expected a catalog identifier")
        if not re.fullmatch("[0-9a-f]{64}", self.fixture_digest):
            raise ValueError("missing cookbook fixture identity")
        if type(self.sdk) is not int or self.sdk < 1:
            raise ValueError("invalid SDK identity")


@dataclass(frozen=True, slots=True)
class Revision:
    project: str
    revision: str
    base: str | None
    recipe: Recipe
    code_revision: str
    document_revision: str
    pending: tuple[str, ...]
    verified: tuple[str, ...]
    next_failure: str | None
    fork: bool


@contextmanager
def _write_tx(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


class DraftBook:
    """One selected project per host-bound thread. No enumeration or grant persistence."""

    def __init__(self, profile: Path, project: str, *, allowed: Callable[[str, str], bool]):
        self._allowed = allowed
        self._project = project
        self._check("read")
        if not _NAME.fullmatch(project):
            raise ValueError("invalid project")
        self._path = profile / "plugin-drafts.sqlite"

    def _check(self, action: str) -> None:
        if self._allowed(self._project, action) is not True:
            raise PermissionError("draft unavailable")

    def require_editor(self) -> None:
        self._check("read")
        self._check("write")

    def _connect(self) -> sqlite3.Connection:
        self._check("read")
        parent = self._path.parent.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_mode & 0o077
            or parent.st_uid != os.getuid()
        ):
            raise PermissionError("expected a private profile")
        if self._path.exists() or self._path.is_symlink():
            metadata = self._path.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1
                or metadata.st_uid != os.getuid()
            ):
                raise PermissionError("unsafe draft database")
        db = sqlite3.connect(self._path, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            db.close()
            raise
        return db

    def keep_check(
        self, revision: str, *, digest: str, compatible: bool, passed: list[str], failed: list[str],
        context: dict | None = None,
    ) -> dict:
        """Store bounded evidence only. Plugin diagnostics are untrusted and may contain data."""
        self.require_editor()
        self.read(revision)
        if not re.fullmatch("[0-9a-f]{64}", digest) or type(compatible) is not bool:
            raise ValueError("invalid author report")
        if not 1 <= len(passed) + len(failed) <= 128 or any(
            not _NAME.fullmatch(value) for value in (*passed, *failed)
        ):
            raise ValueError("invalid author checks")
        body = {
            "revision": revision,
            "package_digest": digest,
            "compatible": compatible,
            "verified": passed,
            "failed": failed,
        }
        if context is not None:
            if context != check_context():
                raise ValueError("sandbox report context changed")
            body["context"] = context
        self.require_editor()
        with closing(self._connect()) as db, _write_tx(db):
            db.execute("""CREATE TABLE IF NOT EXISTS author_checks(
                project TEXT NOT NULL, revision TEXT NOT NULL, evidence TEXT NOT NULL,
                PRIMARY KEY(project, revision))""")
            db.execute(
                """INSERT INTO author_checks VALUES (?,?,?)
                ON CONFLICT(project,revision) DO UPDATE SET evidence=excluded.evidence""",
                (self._project, revision, json.dumps(body)),
            )
        return body

    def last_check(self, revision: str) -> dict | None:
        self._check("read")
        with closing(self._connect()) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='author_checks'"
            ).fetchone():
                return None
            row = db.execute(
                "SELECT evidence FROM author_checks WHERE project=? AND revision=?",
                (self._project, revision),
            ).fetchone()
        self._check("read")
        if row is None:
            return None
        body = json.loads(row[0])
        if body["revision"] != revision:
            raise ValueError("check revision mismatch")
        return body

    def read(self, revision: str | None = None) -> tuple[Revision, dict[str, str]]:
        self._check("read")
        if not self._path.exists():
            raise LookupError("draft unavailable")
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT metadata, source, mutation, revision, fork FROM revisions WHERE project=? AND
                   ((? IS NULL AND fork=0) OR revision=?) ORDER BY rowid DESC LIMIT 1""",
                (self._project, revision, revision),
            ).fetchone()
        if row is None:
            raise LookupError("draft unavailable")
        metadata = json.loads(row[0])
        metadata["recipe"] = Recipe(**metadata["recipe"])
        for field in ("verified", "pending"):
            metadata[field] = tuple(metadata[field])
        record = Revision(**metadata)
        source = json.loads(row[1])
        expected = _digest(
            [
                self._project,
                row[2],
                record.base,
                asdict(record.recipe),
                record.code_revision,
                record.document_revision,
            ]
        )
        if (
            record.project != self._project
            or record.revision != expected
            or row[3] != expected
            or row[4] != record.fork
            or _revisions(source) != (record.code_revision, record.document_revision)
        ):
            raise ValueError("draft identity mismatch")
        self._check("read")
        return record, source

    def preview(
        self, revision: str, *, current: Recipe, fixture: bytes
    ) -> tuple[tuple[str, ...], str | None]:
        record, source = self.read(revision)
        _compatible(record.recipe, current)
        return _preview(source, current, fixture)

    def diff(self, before: str, after: str) -> str:
        _, old = self.read(before)
        _, new = self.read(after)
        return "".join(
            line
            for name in sorted(old.keys() | new.keys())
            for line in difflib.unified_diff(
                old.get(name, "").splitlines(True),
                new.get(name, "").splitlines(True),
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
            )
        )

    def save(
        self,
        *,
        mutation: str,
        base: str | None,
        current: Recipe,
        fixture: bytes,
        files: Mapping[str, str],
    ) -> Revision:
        """Save a full reviewed snapshot. A stale base creates an immutable fork."""
        self._check("write")
        if not _NAME.fullmatch(mutation):
            raise ValueError("invalid mutation")
        source = dict(files)
        old = {}
        if base is not None:
            previous, old = self.read(base)
            _compatible(previous.recipe, current)
        code, document = _revisions(source)
        verified, failed = _preview(source, current, fixture)
        pending = tuple(
            sorted(key for key in source.keys() | old.keys() if source.get(key) != old.get(key))
        )
        revision = _digest([self._project, mutation, base, asdict(current), code, document])
        self._check("write")
        with closing(self._connect()) as db, _write_tx(db):
            db.execute("""CREATE TABLE IF NOT EXISTS revisions(
                project TEXT, mutation TEXT, revision TEXT, fork INTEGER,
                metadata TEXT, source TEXT, PRIMARY KEY(project,mutation))""")
            existing = db.execute(
                "SELECT revision FROM revisions WHERE project=? AND mutation=?",
                (self._project, mutation),
            ).fetchone()
            if existing and existing[0] != revision:
                raise ValueError("mutation already used for another edit")
            if not existing:
                head = db.execute(
                    "SELECT revision FROM revisions WHERE project=? AND fork=0 ORDER BY rowid DESC LIMIT 1",
                    (self._project,),
                ).fetchone()
                fork = (head[0] if head else None) != base
                record = Revision(
                    self._project,
                    revision,
                    base,
                    current,
                    code,
                    document,
                    pending,
                    verified,
                    failed,
                    fork,
                )
                self._check("write")
                db.execute(
                    "INSERT INTO revisions VALUES(?,?,?,?,?,?)",
                    (
                        self._project,
                        mutation,
                        revision,
                        fork,
                        json.dumps(asdict(record)),
                        json.dumps(source),
                    ),
                )
        return self.read(revision)[0]


def _compatible(pinned: Recipe, current: Recipe) -> None:
    changes = [
        f"{name} {value} -> {getattr(current, name)}"
        for name, value in asdict(pinned).items()
        if value != getattr(current, name)
    ]
    if changes:
        raise ValueError("preview requires review of " + ", ".join(changes))


def _revisions(source: dict[str, str]) -> tuple[str, str]:
    if not 1 <= len(source) <= 64 or "plugin.toml" not in source:
        raise ValueError("missing or oversized source")
    if any(not _SOURCE.fullmatch(name) or type(text) is not str for name, text in source.items()):
        raise ValueError("expected cookbook source only")
    if sum(len(text.encode()) for text in source.values()) > _MAX_BYTES:
        raise ValueError("source too large")
    return _digest({k: v for k, v in source.items() if k != "SKILL.md"}), _digest(
        source.get("SKILL.md")
    )


def _preview(
    source: dict[str, str], recipe: Recipe, fixture: bytes
) -> tuple[tuple[str, ...], str | None]:
    if len(fixture) > _MAX_BYTES or hashlib.sha256(fixture).hexdigest() != recipe.fixture_digest:
        raise ValueError("fixture changed")
    verified = []
    with tempfile.TemporaryDirectory(prefix="plugin-draft-") as directory:
        root = Path(directory)
        for name, text in source.items():
            path = root / name
            path.parent.mkdir(exist_ok=True)
            with path.open("x", encoding="utf-8") as stream:
                stream.write(text)
        try:
            manifest = load_plugin_manifest(root)
            if manifest.sdk_api != recipe.sdk or manifest.id != recipe.recipe:
                raise ValueError("incompatible recipe or SDK")
            if parse_semver(manifest.min_host_version) > parse_semver(recipe.host):
                raise ValueError(
                    f"preview needs host {manifest.min_host_version}, got {recipe.host}"
                )
            verified.append("manifest")
            assert_no_private_sdk_imports(root, plugin_id=manifest.id)
            verified.append("public_imports")
            if manifest.entrypoint and manifest.entrypoint.split(":")[0] not in source:
                return tuple(verified), "missing_entrypoint"
            tool = next((t for t in manifest.tools if t.id == recipe.tool), None)
            if tool is None:
                return tuple(verified), "missing_tool"
            SchemaCatalog(manifest.id, manifest.schemas).validate_object(
                tool.input_schema_ref,
                "fixture",
                json.loads(fixture),
                error_code=SdkErrorCode.INPUT_INVALID,
            )
            verified.append("fixture_schema")
        except SdkValidationError as error:
            return tuple(verified), error.code.value
    return tuple(verified), None
