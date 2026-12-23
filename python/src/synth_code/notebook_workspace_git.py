"""Per-thread agent plan checklist and read-only project Git diff viewer (W15)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import notebook_workspace as workspace
from .credential_files import project_credential
from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_path_scrub import scrub_machine_paths
from .notebook_project import NotebookProject, ProjectSnapshot, _open_root, new_id
from .project_git import (
    GitCode,
    GitRead,
    GitRefused,
    GitReply,
    GitStage,
    ProjectRepository,
    opened,
)

__all__ = (
    "MAX_CHANGED_FILES", "MAX_OUTPUT_BYTES", "MAX_PLAN_STEPS",
    "MAX_STEP_TITLE_CHARS", "VALID_PLAN_STATUSES",
    "git_diff", "git_status", "plan_get", "plan_update",
)

MAX_PLAN_STEPS = LIMITS.notebook_workspace_git_max_plan_steps
MAX_STEP_TITLE_CHARS = LIMITS.notebook_workspace_git_max_step_title_chars
MAX_STEP_ID_CHARS = LIMITS.notebook_workspace_git_max_step_id_chars
MAX_CHANGED_FILES = LIMITS.notebook_workspace_git_max_changed_files
MAX_OUTPUT_BYTES = LIMITS.notebook_workspace_git_max_output_bytes
GIT_TIMEOUT_SECONDS = LIMITS.notebook_workspace_git_git_timeout_seconds
VALID_PLAN_STATUSES = ("pending", "in_progress", "done", "failed")
_STATUS_SET = frozenset(VALID_PLAN_STATUSES)

_PLAN_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS thread_plan (
 thread_id TEXT PRIMARY KEY REFERENCES thread(id),
 project_id TEXT NOT NULL, revision TEXT NOT NULL,
 project_revision TEXT NOT NULL, steps_json TEXT NOT NULL, updated_at REAL NOT NULL
);
"""
_GIT_NO_SYMLINK_ENTRIES = (
    "objects", "objects/info", "objects/pack", "refs", "HEAD", "packed-refs",
    "config", "config.worktree", "index", "gitdir", "commondir",
)
_MAX_GIT_CONFIG_BYTES = LIMITS.notebook_workspace_git_max_git_config_bytes
_MAX_GIT_POINTER_BYTES = LIMITS.notebook_workspace_git_max_git_pointer_bytes
_FORBIDDEN_CONFIG_SECTIONS = frozenset({
    "filter", "include", "includeif", "credential", "diff", "merge", "alias", "difftool", "mergetool",
})
_FORBIDDEN_CONFIG_KEYS = frozenset({
    "clean", "smudge", "process", "fsmonitor", "hookspath", "external", "textconv",
    "command", "sshcommand", "askpass", "editor", "pager", "gitproxy", "uploadpack",
    "receivepack", "driver", "tool", "cmd", "attributesfile", "program", "helper",
})
_FORBIDDEN_KEY_SUFFIXES = (
    "command", "cmd", "driver", "program", "askpass", "editor", "pager", "gitproxy", "textconv",
)
_CONFIG_SECTION_RE = re.compile(r'^([A-Za-z0-9-]+)(?:$|\s|\.|")')
_CONFIG_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.-]*$")
_COMMIT_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_CONFLICT_XY = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


def _err(code: str, detail: str) -> ValueError:
    from .notebook_threads import ThreadError
    return ThreadError(code, detail)


def _plan_counts(steps: list[dict[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(VALID_PLAN_STATUSES, 0)
    for step in steps:
        if (st := step.get("status")) in counts:
            counts[st] += 1
    return counts


def _plan_digest(thread_id: str, project_revision: str, steps: list[dict[str, Any]]) -> str:
    payload = {"thread_id": thread_id, "project_revision": project_revision,
               "steps": [{"id": s["id"], "title": s["title"], "status": s["status"]} for s in steps]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _format_plan(thread_id: str, snapshot: ProjectSnapshot, row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {
            "thread_id": thread_id, "exists": False, "revision": None,
            "project_revision": snapshot.revision, "current_project_revision": snapshot.revision,
            "stale": False, "steps": [], "updated_at": None, "counts": _plan_counts([]),
        }
    steps = json.loads(row["steps_json"])
    stored_rev = str(row["project_revision"])
    return {
        "thread_id": thread_id, "exists": True, "revision": str(row["revision"]),
        "project_revision": stored_rev, "current_project_revision": snapshot.revision,
        "stale": stored_rev != snapshot.revision, "steps": steps,
        "updated_at": float(row["updated_at"]), "counts": _plan_counts(steps),
    }


def plan_get(
    db: sqlite3.Connection, snapshot: ProjectSnapshot,
    get_thread: Callable[[Any], sqlite3.Row], params: dict[str, Any],
) -> dict[str, Any]:
    """Read a thread's persistent plan checklist passively (zero writes when absent)."""
    if set(params) - {"thread_id"}:
        raise _err("invalid_input", "unexpected plan_get parameters")
    thread = get_thread(params.get("thread_id"))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_plan'").fetchone() is None:
        return _format_plan(thread["id"], snapshot, None)
    row = db.execute("SELECT * FROM thread_plan WHERE thread_id=? AND project_id=?", (thread["id"], snapshot.project_id)).fetchone()
    return _format_plan(thread["id"], snapshot, row)


def _validate_steps(
    raw_steps: Any, previous_by_id: dict[str, dict[str, Any]], now: float
) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list):
        raise _err("invalid_input", "steps must be a list")
    if len(raw_steps) > MAX_PLAN_STEPS:
        raise _err("plan_limit", f"plan exceeds {MAX_PLAN_STEPS} steps")
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for raw in raw_steps:
        if not isinstance(raw, dict) or set(raw) - {"id", "title", "status", "updated_at"}:
            raise _err("invalid_input", "invalid plan step object")
        title = raw.get("title")
        if not isinstance(title, str) or not title.strip() or "\x00" in title or len(title) > MAX_STEP_TITLE_CHARS:
            raise _err("invalid_input", "step title")
        status = raw.get("status", "pending")
        if not isinstance(status, str) or status not in _STATUS_SET:
            raise _err("invalid_input", "step status")
        raw_id = raw.get("id")
        if raw_id is None:
            step_id = new_id()
        elif isinstance(raw_id, str) and raw_id.strip() and "\x00" not in raw_id and len(raw_id) <= MAX_STEP_ID_CHARS:
            step_id = raw_id.strip()
        else:
            raise _err("invalid_input", "step id")
        if step_id in seen_ids:
            raise _err("invalid_input", "duplicate step id")
        seen_ids.add(step_id)
        if "updated_at" in raw and raw["updated_at"] is not None:
            ts = raw["updated_at"]
            if isinstance(ts, bool) or not isinstance(ts, (int, float)):
                raise _err("invalid_input", "step updated_at")
        prior = previous_by_id.get(step_id)
        unchanged = prior is not None and prior.get("title") == title and prior.get("status") == status
        updated_at = float(prior["updated_at"]) if unchanged else now
        normalized.append({"id": step_id, "title": title, "status": status, "updated_at": updated_at})
    return normalized


def plan_update(
    db: sqlite3.Connection, snapshot: ProjectSnapshot,
    get_thread: Callable[[Any], sqlite3.Row], params: dict[str, Any],
) -> dict[str, Any]:
    """Validate and atomically persist a thread's ordered plan checklist."""
    if set(params) - {"thread_id", "steps", "expected_revision", "project_revision"}:
        raise _err("invalid_input", "unexpected plan_update parameters")
    thread = get_thread(params.get("thread_id"))
    if params.get("project_revision") is not None and params["project_revision"] != snapshot.revision:
        raise _err("stale_project_revision", "project revision changed")
    db.executescript(_PLAN_TABLE_SQL)
    existing = db.execute("SELECT * FROM thread_plan WHERE thread_id=? AND project_id=?", (thread["id"], snapshot.project_id)).fetchone()
    if "expected_revision" in params:
        expected = params["expected_revision"]
        if expected is not None and not isinstance(expected, str):
            raise _err("invalid_input", "expected_revision")
        if existing is not None:
            if expected != existing["revision"]:
                raise _err("stale_plan_revision", "plan changed")
        elif expected not in (None, "", snapshot.revision):
            raise _err("stale_plan_revision", "plan revision mismatch")
    prior_steps = json.loads(existing["steps_json"]) if existing is not None else []
    previous_by_id = {str(s["id"]): s for s in prior_steps if isinstance(s, dict) and "id" in s}
    now = round(time.time(), 3)
    steps = _validate_steps(params.get("steps"), previous_by_id, now)
    revision = _plan_digest(thread["id"], snapshot.revision, steps)
    steps_json = json.dumps(steps, sort_keys=True, separators=(",", ":"), allow_nan=False)
    db.execute(
        """INSERT INTO thread_plan(thread_id,project_id,revision,project_revision,steps_json,updated_at)
           VALUES(?,?,?,?,?,?) ON CONFLICT(thread_id) DO UPDATE SET
             revision=excluded.revision, project_revision=excluded.project_revision,
             steps_json=excluded.steps_json, updated_at=excluded.updated_at""",
        (thread["id"], snapshot.project_id, revision, snapshot.revision, steps_json, now),
    )
    saved = db.execute("SELECT * FROM thread_plan WHERE thread_id=? AND project_id=?", (thread["id"], snapshot.project_id)).fetchone()
    return _format_plan(thread["id"], snapshot, saved)


def _resolve_workspace_root(project: NotebookProject | workspace.CodeFolder, owner: Path) -> Path:
    if not owner.is_absolute() or owner.resolve() != owner:
        raise _err("unsafe_owner", "absolute private directory required")
    owner_exists = os.path.lexists(owner)
    if owner_exists:
        try:
            info = owner.lstat()
        except OSError as exc:
            raise _err("unsafe_owner", "owner directory unavailable") from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise _err("unsafe_owner", "owner directory permissions")
    try:
        source = project if isinstance(project, workspace.CodeFolder) or not owner_exists else workspace.source_project(project, owner)
        repo_root = source.root.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise _err("unsafe_project", "project root unavailable") from exc
    if owner == repo_root or owner.is_relative_to(repo_root) or repo_root.is_relative_to(owner):
        raise _err("unsafe_owner", "owner state overlaps project")
    return repo_root


def _validate_rel_path(repo_root: Path, raw_path: Any) -> str:
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 1024:
        raise _err("invalid_path", "relative path required")
    if any(ch in raw_path for ch in ("\x00", "\r", "\n", "\\")):
        raise _err("invalid_path", "disallowed path character")
    if raw_path.startswith(("/", "~")):
        raise _err("invalid_path", "absolute path refused")
    parts = raw_path.split("/")
    if any(not part or part in (".", "..") or part.lower() == ".git" for part in parts):
        raise _err("invalid_path", "unsafe path segment")
    cursor = repo_root
    for part in parts[:-1]:
        cursor = cursor / part
        if os.path.lexists(cursor) and (cursor.is_symlink() or not cursor.is_dir()):
            raise _err("invalid_path", "symlinked directory refused")
    if not Path(os.path.normpath(str(repo_root.joinpath(*parts)))).is_relative_to(repo_root):
        raise _err("invalid_path", "path escapes project root")
    return "/".join(parts)


def _read_confined_file(parent_dir: Path, name: str, *, max_bytes: int, detail: str) -> str:
    try:
        dir_fd = os.open(parent_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _err("unsafe_git_repository", detail) from exc
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as exc:
            raise _err("unsafe_git_repository", detail) from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > max_bytes:
                raise _err("unsafe_git_repository", detail)
            raw = bytearray()
            while chunk := os.read(fd, max_bytes + 1 - len(raw)):
                raw.extend(chunk)
                if len(raw) > max_bytes:
                    raise _err("unsafe_git_repository", detail)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise _err("unsafe_git_repository", detail) from exc


def _scan_unquoted(line: str, targets: str, *, start: int = 0) -> int:
    in_quote, escaped = False, False
    for idx in range(start, len(line)):
        ch = line[idx]
        if escaped:
            escaped = False
        elif ch == "\\" and in_quote:
            escaped = True
        elif ch == '"':
            in_quote = not in_quote
        elif not in_quote and ch in targets:
            return idx
    if in_quote:
        raise _err("unsafe_git_repository", "unterminated quote in git config")
    return -1


def _audit_git_config_file(git_dir: Path, name: str = "config") -> None:
    text = _read_confined_file(git_dir, name, max_bytes=_MAX_GIT_CONFIG_BYTES, detail=f"invalid git {name}")
    if "\x00" in text or "\r" in (normalized := text.replace("\r\n", "\n")):
        raise _err("unsafe_git_repository", "control byte in git config")
    logical, pending = [], ""
    for raw in normalized.split("\n"):
        combined = pending + raw
        if (len(combined) - len(combined.rstrip("\\"))) % 2 == 1:
            pending = combined[:-1]
        else:
            logical.append(combined)
            pending = ""
    if pending:
        logical.append(pending)
    for raw_line in logical:
        cut = _scan_unquoted(raw_line, "#;")
        line = (raw_line[:cut] if cut >= 0 else raw_line).strip()
        while line.startswith("["):
            end_idx = _scan_unquoted(line, "]", start=1)
            if end_idx < 0:
                raise _err("unsafe_git_repository", "malformed git config section header")
            match = _CONFIG_SECTION_RE.match(line[1:end_idx].strip())
            if not match:
                raise _err("unsafe_git_repository", "malformed git config section")
            if (section := match.group(1).lower()) in _FORBIDDEN_CONFIG_SECTIONS:
                raise _err("unsafe_git_repository", f"forbidden git config section: {section}")
            line = line[end_idx + 1 :].strip()
        if not line:
            continue
        key = line.split("=", 1)[0].strip()
        if not _CONFIG_KEY_RE.fullmatch(key):
            raise _err("unsafe_git_repository", "malformed git config key")
        key_lower = key.lower()
        if (
            key_lower in _FORBIDDEN_CONFIG_KEYS
            or any(seg in _FORBIDDEN_CONFIG_KEYS for seg in key_lower.split("."))
            or key_lower.endswith(_FORBIDDEN_KEY_SUFFIXES)
        ):
            raise _err("unsafe_git_repository", f"forbidden git config key: {key_lower}")


def _resolve_existing_dir(base: Path, raw_target: str, detail: str) -> Path:
    if not raw_target or "\x00" in raw_target:
        raise _err("unsafe_git_repository", detail)
    candidate = Path(raw_target) if Path(raw_target).is_absolute() else base / raw_target
    if candidate.is_symlink():
        raise _err("unsafe_git_repository", detail)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise _err("unsafe_git_repository", detail) from exc
    if not resolved.is_dir():
        raise _err("unsafe_git_repository", detail)
    return resolved


def _check_git_dir_safety(git_dir: Path, owner: Path, *, require_config: bool = True) -> None:
    if os.path.lexists(git_dir / "objects" / "info" / "alternates"):
        raise _err("unsafe_git_repository", "git alternates refused")
    if git_dir.is_relative_to(owner) or owner.is_relative_to(git_dir):
        raise _err("unsafe_git_repository", "git directory overlaps owner")
    for rel in _GIT_NO_SYMLINK_ENTRIES:
        if os.path.lexists(candidate := git_dir / rel) and candidate.is_symlink():
            raise _err("unsafe_git_repository", "symlink inside .git refused")
    if require_config or os.path.lexists(git_dir / "config"):
        _audit_git_config_file(git_dir, "config")
    if os.path.lexists(git_dir / "config.worktree"):
        _audit_git_config_file(git_dir, "config.worktree")


def _check_git_repo(repo_root: Path, owner: Path) -> bool:
    """Whether there is a repository here; raises when its own files are not safe to use."""
    git_entry = repo_root / ".git"
    if not os.path.lexists(git_entry):
        return False
    info = git_entry.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise _err("unsafe_git_repository", "symlinked .git refused")
    if stat.S_ISDIR(info.st_mode):
        if os.path.lexists(git_entry / "commondir"):
            raise _err("unsafe_git_repository", "unexpected commondir in .git directory")
        git_dir = git_entry.resolve(strict=True)
        _check_git_dir_safety(git_dir, owner, require_config=True)
    elif stat.S_ISREG(info.st_mode):
        text = _read_confined_file(repo_root, ".git", max_bytes=_MAX_GIT_POINTER_BYTES, detail="invalid .git pointer").strip()
        if not text.startswith("gitdir:"):
            raise _err("unsafe_git_repository", "invalid .git pointer syntax")
        git_dir = _resolve_existing_dir(repo_root, text[7:].strip(), "unverified worktree gitdir")
        back_text = _read_confined_file(
            git_dir, "gitdir", max_bytes=_MAX_GIT_POINTER_BYTES, detail="invalid worktree back-pointer"
        ).strip()
        if not back_text or "\x00" in back_text:
            raise _err("unsafe_git_repository", "invalid worktree back-pointer")
        back_candidate = Path(back_text) if Path(back_text).is_absolute() else git_dir / back_text
        try:
            back_resolved = back_candidate.resolve(strict=True)
        except OSError as exc:
            raise _err("unsafe_git_repository", "invalid worktree back-pointer") from exc
        if back_resolved != git_entry.resolve(strict=True):
            raise _err("unsafe_git_repository", "worktree back-pointer mismatch")
        has_commondir = os.path.lexists(git_dir / "commondir")
        if has_commondir:
            common_raw = _read_confined_file(
                git_dir, "commondir", max_bytes=_MAX_GIT_POINTER_BYTES, detail="invalid worktree commondir"
            ).strip()
            common_dir = _resolve_existing_dir(git_dir, common_raw, "invalid worktree commondir")
            _check_git_dir_safety(common_dir, owner, require_config=True)
        _check_git_dir_safety(git_dir, owner, require_config=not has_commondir)
    else:
        raise _err("unsafe_git_repository", "unsupported .git entry")
    return os.path.lexists(git_dir / "HEAD")


@contextmanager
def _open_git_repo(repo_root: Path, owner: Path) -> Iterator[ProjectRepository | None]:
    """The project's repository, or None when ``repo_root`` is not a work tree of its own."""
    if not _check_git_repo(repo_root, owner):
        yield None
        return
    try:
        with opened(repo_root) as repository:
            yield repository
    except GitRefused as refused:
        if refused.code is GitCode.TIMED_OUT:
            raise _err("git_timeout", refused.cause) from refused
        if refused.stage is GitStage.RUN:
            raise _err("git_unavailable", refused.cause) from refused
        raise _err("unsafe_git_repository", refused.cause) from refused


def _read_git(
    repository: ProjectRepository, command: GitRead, *arguments: str, max_bytes: int = MAX_OUTPUT_BYTES
) -> GitReply:
    return repository.read(command, *arguments, seconds=GIT_TIMEOUT_SECONDS, bytes_max=max_bytes)


def _classify_xy(xy: str) -> tuple[str, str, bool, bool]:
    x, y = xy[0], xy[1]
    if xy == "??":
        return "untracked", "+", False, True
    if xy in _CONFLICT_XY:
        return "conflict", "±", True, True
    if "D" in xy and "A" not in xy and "R" not in xy:
        return "deleted", "-", x == "D", y == "D"
    if "R" in xy:
        return "renamed", "±", x == "R", y == "R"
    if "C" in xy:
        return "copied", "+", x == "C", y == "C"
    if x == "A" or y == "A":
        return "added", "+", x == "A", y not in (" ", "?")
    return "modified", "±", x not in (" ", "?"), y not in (" ", "?")


def _parse_porcelain_z(
    repo_root: Path, raw: bytes, raw_truncated: bool
) -> tuple[list[dict[str, Any]], bool]:
    tokens = raw.split(b"\x00")
    if raw_truncated and tokens:
        tokens = tokens[:-1]
    files: list[dict[str, Any]] = []
    truncated, idx = raw_truncated, 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry:
            continue
        text = entry.decode("utf-8", errors="replace")
        if len(text) < 4 or text[2] != " ":
            continue
        xy, raw_path, old_path = text[:2], text[3:], None
        if ("R" in xy or "C" in xy) and idx < len(tokens):
            raw_old = tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            try:
                old_path = _validate_rel_path(repo_root, raw_old)
            except ValueError:
                old_path = None
        try:
            clean_path = _validate_rel_path(repo_root, raw_path)
        except ValueError:
            continue
        if len(files) >= MAX_CHANGED_FILES:
            truncated = True
            break
        status_kind, symbol, staged, unstaged = _classify_xy(xy)
        item: dict[str, Any] = {
            "path": clean_path, "status": status_kind, "symbol": symbol,
            "xy": xy, "staged": staged, "unstaged": unstaged,
        }
        if old_path is not None:
            item["old_path"] = old_path
        files.append(item)
    return files, truncated


def _head_and_branch(
    repository: ProjectRepository, repo_root: Path, owner: Path
) -> tuple[str | None, str | None]:
    head_reply = _read_git(repository, GitRead.HEAD_COMMIT, max_bytes=128)
    head_str = head_reply.output.decode("utf-8", errors="replace").strip() if head_reply.status == 0 else ""
    head = head_str if _COMMIT_OID_RE.fullmatch(head_str) else None
    branch_reply = _read_git(repository, GitRead.BRANCH, max_bytes=256)
    branch: str | None = None
    if branch_reply.status == 0 and branch_reply.output.strip():
        branch = cut_text(scrub_machine_paths(
            branch_reply.output.decode("utf-8", errors="replace").strip(), project_root=repo_root, private_roots=(owner,)
        ), LIMITS.notebook_branch_name_chars)
    elif head is not None:
        branch = head[:10]
    return head, branch


def git_status(
    project: NotebookProject | workspace.CodeFolder, owner: Path, params: dict[str, Any]
) -> dict[str, Any]:
    """Read-only git working-tree summary confined strictly to project.root."""
    if params:
        raise _err("invalid_input", "unexpected git_status parameters")
    repo_root = _resolve_workspace_root(project, owner)
    with _open_git_repo(repo_root, owner) as repository:
        if repository is None:
            return {
                "is_git_repo": False, "branch": None, "head": None, "files": [],
                "truncated": False, "counts": {"added": 0, "modified": 0, "deleted": 0, "total": 0},
            }
        head, branch = _head_and_branch(repository, repo_root, owner)
        reply = _read_git(repository, GitRead.STATUS, "--", ".")
        if reply.status != 0 and not reply.truncated:
            raise _err("git_unavailable", f"git status exited {reply.status}")
        files, truncated = _parse_porcelain_z(repo_root, reply.output, reply.truncated)
        return {
            "is_git_repo": True, "branch": branch, "head": head, "files": files, "truncated": truncated,
            "counts": {
                "added": sum(1 for f in files if f["symbol"] == "+"),
                "modified": sum(1 for f in files if f["symbol"] == "±"),
                "deleted": sum(1 for f in files if f["symbol"] == "-"),
                "total": len(files),
            },
        }


def _open_untracked_confined(repo_root: Path, rel_path: str) -> int | None:
    parts = rel_path.split("/")
    with _open_root(repo_root) as root_fd:
        cur_fd = root_fd
        owned_fds: list[int] = []
        try:
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                except FileNotFoundError:
                    return None
                except OSError as exc:
                    raise _err("invalid_path", "untracked parent unavailable") from exc
                owned_fds.append(nxt)
                cur_fd = nxt
            try:
                return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=cur_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise _err("invalid_path", "untracked target unavailable") from exc
        finally:
            for opened in reversed(owned_fds):
                os.close(opened)


def _untracked_diff(repo_root: Path, rel_path: str, owner: Path) -> tuple[str, bool, bool]:
    fd = _open_untracked_confined(repo_root, rel_path)
    if fd is None:
        return "", False, False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return f"Non-regular file {rel_path}\n", False, True
        raw = os.read(fd, MAX_OUTPUT_BYTES + 1)
    finally:
        os.close(fd)
    truncated = len(raw) > MAX_OUTPUT_BYTES
    if truncated:
        raw = raw[:MAX_OUTPUT_BYTES]
    if b"\x00" in raw:
        return f"Binary file {rel_path}\n", truncated, True
    src_lines = raw.decode("utf-8", errors="replace").splitlines()
    if truncated and src_lines:
        src_lines = src_lines[:-1]
    hunk = f"@@ -0,0 +1,{len(src_lines)} @@" if src_lines else "@@ -0,0 +0,0 @@"
    body = [f"diff --git a/{rel_path} b/{rel_path}", "new file mode 100644", "--- /dev/null", f"+++ b/{rel_path}", hunk]
    used = sum(len(line.encode()) + 1 for line in body)
    for line in src_lines:
        entry = "+" + line
        if used + (size := len(entry.encode()) + 1) > MAX_OUTPUT_BYTES:
            truncated = True
            break
        body.append(entry)
        used += size
    return scrub_machine_paths("\n".join(body) + "\n", project_root=repo_root, private_roots=(owner,)), truncated, False


def _diff_stats(diff_text: str) -> tuple[int, int, str, str]:
    lines = diff_text.splitlines()
    additions = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++ "))
    deletions = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("--- "))
    if not diff_text.strip():
        return 0, 0, "clean", ""
    if "--- /dev/null" in lines:
        return additions, deletions, "added", "+"
    if "+++ /dev/null" in lines:
        return additions, deletions, "deleted", "-"
    return additions, deletions, "modified", "±"


def git_diff(
    project: NotebookProject | workspace.CodeFolder, owner: Path, params: dict[str, Any]
) -> dict[str, Any]:
    """Read-only bounded unified diff for a single validated relative path."""
    if set(params) - {"path", "staged"}:
        raise _err("invalid_input", "unexpected git_diff parameters")
    staged = params.get("staged", False)
    if type(staged) is not bool:
        raise _err("invalid_input", "staged")
    repo_root = _resolve_workspace_root(project, owner)
    rel_path = _validate_rel_path(repo_root, params.get("path"))
    if project_credential(repo_root, rel_path) is not None:
        raise _err("invalid_path", "a notebook never shows a credential file")
    with _open_git_repo(repo_root, owner) as repository:
        if repository is None:
            return {
                "is_git_repo": False, "path": rel_path, "status": "none", "symbol": "",
                "diff": "", "lines": [], "truncated": False, "binary": False, "additions": 0, "deletions": 0,
            }
        head, _ = _head_and_branch(repository, repo_root, owner)
        tracked = _read_git(repository, GitRead.IS_TRACKED, "--", rel_path, max_bytes=4096)
        if tracked.status != 0 and not staged:
            diff_text, truncated, binary = _untracked_diff(repo_root, rel_path, owner)
            additions, deletions, status_kind, symbol = _diff_stats(diff_text)
            return {
                "is_git_repo": True, "path": rel_path,
                "status": "untracked" if binary or status_kind == "added" else status_kind,
                "symbol": "+" if binary else symbol, "diff": diff_text, "lines": diff_text.splitlines(),
                "truncated": truncated, "binary": binary, "additions": additions, "deletions": deletions,
            }
        if head is None:
            against = ("--cached",)
        else:
            against = ("--cached", "HEAD") if staged else ("HEAD",)
        reply = _read_git(repository, GitRead.DIFF, *against, "--", rel_path)
        raw, truncated = reply.output, reply.truncated
        if reply.status != 0 and not truncated:
            raise _err("git_unavailable", f"git diff exited {reply.status}")
        binary = b"\x00" in raw or b"\nBinary files " in raw or raw.startswith(b"Binary files ") or b"\nGIT binary patch" in raw
        if b"\x00" in raw:
            text = f"Binary file {rel_path}\n"
        else:
            text = raw.decode("utf-8", errors="replace")
            if truncated and len(lines_trim := text.splitlines()) > 1:
                text = "\n".join(lines_trim[:-1]) + "\n"
        scrubbed = scrub_machine_paths(text, project_root=repo_root, private_roots=(owner,))
        additions, deletions, status_kind, symbol = _diff_stats(scrubbed)
        return {
            "is_git_repo": True, "path": rel_path, "status": status_kind, "symbol": symbol,
            "diff": scrubbed, "lines": scrubbed.splitlines(), "truncated": truncated,
            "binary": binary, "additions": additions, "deletions": deletions,
        }
