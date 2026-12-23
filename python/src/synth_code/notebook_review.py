"""Owner-reviewed notebook and native-source edits (SUB-875)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from .credential_files import project_credential
from .limits import LIMITS
from .notebook_agent_names import with_agent_name
from .notebook_lock import let_go
from .notebook_project import Block, NotebookProject, Page, ProjectError, new_id
from .notebook_promotion import promotion_metadata
from .notebook_review_threeway import (
    record_group_accept_hunks,
    resolve_hunks,
    three_way,
    undo_accepted,
    validate_hunk_states,
)
from .notebook_views_document import capture_edit
from .notebook_widgets_schema import capture_widget_edit
from .notebook_writeup_wording import write_up_problems

__all__ = ["ReviewError", "ReviewErrorCode", "ReviewStore", "handle"]

_MAX_TEXT_BYTES = LIMITS.notebook_review_max_text_bytes
_MAX_RECORD_BYTES = LIMITS.notebook_review_max_record_bytes
_MAX_GROUPS = LIMITS.notebook_review_max_groups
_MAX_EDITS = LIMITS.notebook_review_max_edits
_MAX_RECORDS = LIMITS.notebook_review_max_records
_MAX_CITATIONS = LIMITS.notebook_review_max_citations
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
_STRUCTURED = {"view": capture_edit, "widget": capture_widget_edit}
_SUFFIXES = {
    ".tex", ".bib", ".lean", ".py", ".json", ".toml", ".md", ".txt", ".csv", ".swift",
    ".m", ".h", ".c", ".cpp", ".hpp", ".rs", ".go", ".java", ".kt", ".ts", ".tsx",
    ".js", ".jsx", ".mjs", ".css", ".html", ".rb", ".lua", ".jl", ".yaml", ".yml",
    ".sh", ".sql", ".r", ".zig", ".sty", ".cls",
}
_GRANT_CHECKER = Callable[[NotebookProject, Path, str, str, str, str], None]


class ReviewErrorCode(StrEnum):
    INVALID = "invalid_review"
    MISSING = "missing_review_target"
    CONFLICT = "review_target_changed"
    REFUSED = "review_grant_refused"
    RECOVERY = "review_recovery_required"
    STORAGE = "review_storage_error"
    LIMIT = "review_limit_exceeded"
    UNDO_CONCURRENT_EDIT = "review_undo_concurrent_edit_refused"
    REWRITE = "review_rewrite_refused"


class ReviewError(ValueError):
    def __init__(self, code: ReviewErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class ReviewStore:
    """Private decisions and write-ahead recovery journal outside the project."""

    def __init__(self, project: NotebookProject, owner: Path) -> None:
        self.project = project
        self.owner = Path(owner).absolute()
        root = project.root.resolve()
        if self.owner == root or self.owner.is_relative_to(root) or root.is_relative_to(self.owner):
            raise ReviewError(ReviewErrorCode.INVALID, "owner directory overlaps project")

    def propose(
        self,
        *,
        author: str,
        groups: Sequence[Mapping[str, Any]],
        agent_id: str | None = None,
        grant_id: str | None = None,
        grant_checker: _GRANT_CHECKER | None = None,
    ) -> dict[str, Any]:
        """Snapshot proposed edits. No notebook or source writes occur."""
        author = _text(author, "author", maximum=256)
        if not author.strip():
            raise ReviewError(ReviewErrorCode.INVALID, "author is required")
        if (grant_id is None) != (agent_id is None):
            raise ReviewError(ReviewErrorCode.REFUSED, "agent and grant are required together")
        if agent_id is not None:
            _text(agent_id, "agent", maximum=256)
            _identifier(grant_id)
        project = self.project.read()
        proposal = {
            "schema": "synth.notebook-review.v1",
            "id": new_id(),
            "project_id": project.project_id,
            "base_revision": project.revision,
            "author": author,
            "agent_id": agent_id,
            "grant_id": grant_id,
            "groups": [],
        }
        seen_groups: set[str] = set()
        seen_targets: set[tuple[str, str]] = set()
        for item in _sequence(groups, _MAX_GROUPS, "groups"):
            item = _mapping(item, {"id", "edits"}, {"citations", "affected_claims"})
            name = _identifier(item["id"])
            if name in seen_groups:
                raise ReviewError(ReviewErrorCode.INVALID, "duplicate dependent group")
            seen_groups.add(name)
            citations = _labels(item.get("citations", []), "citations")
            claims = _labels(item.get("affected_claims", []), "affected claims")
            edits = []
            for edit in _sequence(item["edits"], _MAX_EDITS, "edits"):
                edit = _mapping(edit, {"kind", "target", "after"}, {"source", "expected_text"})
                kind = _text(edit["kind"], "kind", maximum=16)
                target = _text(edit["target"], "target", maximum=1024)
                self._check(proposal, target, grant_checker, made=False)
                prepared = self._capture(project.pages, kind, target, edit, author, citations, agent_id is not None)
                identity = (kind, target)
                if identity in seen_targets:
                    raise ReviewError(ReviewErrorCode.INVALID, "overlapping review targets")
                seen_targets.add(identity)
                edits.append(prepared)
                if len(seen_targets) > _MAX_EDITS:
                    raise ReviewError(ReviewErrorCode.LIMIT, "proposal edit count")
            proposal["groups"].append({
                "id": name, "citations": citations, "affected_claims": claims, "edits": edits,
                "state": "pending", "attempted": [], "history": ["proposed"], "accepted_revision": None,
            })
        with self._locked() as directory:
            self._save(directory, proposal)
        return proposal

    def get(self, proposal_id: str) -> dict[str, Any]:
        with self._locked() as directory:
            return self._get(directory, proposal_id)

    @staticmethod
    def _records(directory: int) -> Iterator[dict[str, Any]]:
        with os.scandir(directory) as files:
            for count, entry in enumerate(files, start=1):
                if count > _MAX_RECORDS:
                    raise ReviewError(ReviewErrorCode.LIMIT, "owner review count")
                if entry.name.startswith("review-") and entry.name.endswith(".json"):
                    yield _load(directory, entry.name)

    def list(self) -> list[dict[str, Any]]:
        project_id = self.project.read().project_id
        with self._locked() as directory:
            proposals = [row for row in self._records(directory) if row["project_id"] == project_id]
        return sorted(proposals, key=lambda row: row["id"])

    def pending(self, *, all_projects: bool) -> tuple[list[dict], dict[str, int]]:
        """One item per proposal. Keep other projects' authors, changes and sources private."""
        project_id = self.project.read().project_id
        summaries = []
        counts: dict[str, int] = {}
        with self._locked() as directory:
            for row in self._records(directory):
                target = row["project_id"]
                if target != project_id and not all_projects:
                    continue
                groups = [g for g in row["groups"] if g["state"] in {"pending", "applying", "undoing"}]
                if not groups:
                    continue
                counts[target] = counts.get(target, 0) + len(groups)
                if target != project_id or len(summaries) >= 128:
                    continue
                first = groups[0]["edits"][0]
                summaries.append({
                    "proposal_id": row["id"], "author": row["author"], "agent_id": row["agent_id"],
                    "base_revision": row["base_revision"], "kind": first["kind"],
                    "target": first["target"], "pending_count": len(groups),
                    "interrupted": any(group["state"] != "pending" for group in groups),
                })
        return sorted(summaries, key=lambda row: row["proposal_id"]), counts

    def compare(self, proposal_id: str, group_id: str) -> dict[str, Any]:
        """Inspect the exact proposed, original, and current target states without applying."""
        with self._locked() as directory:
            proposal = self._get(directory, proposal_id)
            group = _group(proposal, group_id)
            comparisons = []
            for edit in group["edits"]:
                result = dict(edit)
                try:
                    result["current"] = self._state(edit)
                    result["matches_before"] = result["current"] == edit["before"]
                    result["matches_after"] = result["current"] == edit["after"]
                except ReviewError as exc:
                    result["current_unavailable"] = exc.code
                comparisons.append(result)
            return {"proposal_id": proposal_id, "group_id": group_id, "comparisons": comparisons}

    def three_way(self, proposal_id: str, group_id: str | None = None) -> dict[str, Any]:
        return three_way(self, proposal_id, group_id=group_id)

    def resolve_hunks(
        self,
        proposal_id: str,
        group_id: str,
        decisions: Sequence[Mapping[str, Any]],
        *,
        grant_checker: _GRANT_CHECKER | None = None,
    ) -> dict[str, Any]:
        return resolve_hunks(self, proposal_id, group_id, decisions, grant_checker=grant_checker)

    def undo_accepted(
        self, proposal_id: str, group_id: str, hunk_indexes: Sequence[int] | None = None
    ) -> dict[str, Any]:
        return undo_accepted(self, proposal_id, group_id, hunk_indexes=hunk_indexes)

    def accept(
        self, proposal_id: str, group_id: str, *, grant_checker: _GRANT_CHECKER | None = None
    ) -> dict[str, Any]:
        with self._locked() as directory:
            proposal = self._get(directory, proposal_id)
            group = _group(proposal, group_id)
            if group["state"] == "accepted":
                return proposal
            self._require_state(group, "pending")
            for edit in group["edits"]:
                self._check(proposal, edit["target"], grant_checker)
            self._transaction(directory, proposal, group, forward=True, grant_checker=grant_checker)
            return proposal

    def reject(self, proposal_id: str, group_id: str) -> dict[str, Any]:
        with self._locked() as directory:
            proposal = self._get(directory, proposal_id)
            group = _group(proposal, group_id)
            if group["state"] == "rejected":
                return proposal
            self._require_state(group, "pending")
            _state(group, "rejected")
            self._save(directory, proposal)
            return proposal

    def undo(self, proposal_id: str, group_id: str) -> dict[str, Any]:
        with self._locked() as directory:
            proposal = self._get(directory, proposal_id)
            group = _group(proposal, group_id)
            if group["state"] == "undone":
                return proposal
            self._require_state(group, "accepted")
            self._transaction(directory, proposal, group, forward=False, grant_checker=None)
            return proposal

    def recover(self, proposal_id: str, group_id: str) -> dict[str, Any]:
        """Explicitly roll back a partially applied or undone group."""
        with self._locked() as directory:
            proposal = self._get(directory, proposal_id)
            group = _group(proposal, group_id)
            if group["state"] not in {"applying", "undoing"}:
                return proposal
            self._rollback(directory, proposal, group)
            return proposal

    def _capture(
        self, pages: tuple[Page, ...], kind: str, target: str,
        edit: Mapping[str, Any], author: str, citations: list[str], by_agent: bool,
    ) -> dict[str, Any]:
        after = _text(edit["after"], "after")
        if kind != "file" and len(after) > 65536:
            raise ReviewError(ReviewErrorCode.LIMIT, "block text length")
        if kind == "file":
            before = _native_read(self.project.root, target)
            revised = {"text": after, "mode": before["mode"]}
        elif kind == "block":
            page, block = _find_block(pages, target)
            if problems := write_up_problems(block, after):
                raise ReviewError(ReviewErrorCode.REWRITE, ", ".join(problems))
            before = {"page": page.id, "block": _block(block)}
            revised = {"page": page.id, "block": _block(replace(block, text=after))}
        elif kind == "promote":
            _find_page(pages, target)
            source = _text(edit.get("source"), "exact promotion source", maximum=4096)
            if not source or not citations:
                raise ReviewError(ReviewErrorCode.INVALID, "promotion requires exact source and citations")
            try:
                metadata = promotion_metadata(self.project, self.owner, author=author, source=source,
                                          citations=citations, by_agent=by_agent)
            except (ValueError, OSError) as exc:
                raise ReviewError(ReviewErrorCode.INVALID, f"promotion source unavailable: {exc}") from exc
            if len(metadata) > 65536:
                raise ReviewError(ReviewErrorCode.LIMIT, "promotion metadata length")
            block = Block(new_id(), after, (), metadata)
            before, revised = {"page": target, "block": None}, {"page": target, "block": _block(block)}
        elif kind in _STRUCTURED:
            page_id, old, new = _STRUCTURED[kind](pages, target, after)
            before = {"page": page_id, "block": None if old is None else _block(old)}
            revised = {"page": page_id, "block": _block(new)}
        else:
            raise ReviewError(ReviewErrorCode.INVALID, "unknown edit kind")
        if "expected_text" in edit:
            actual = before["text"] if kind == "file" else before["block"]["text"] if kind == "block" else None
            if actual is None or actual != edit["expected_text"]:
                raise ReviewError(ReviewErrorCode.CONFLICT, "proposal input changed")
        if before == revised:
            raise ReviewError(ReviewErrorCode.INVALID, "unchanged edit")
        return {
            "kind": kind, "target": target, "before": before, "after": revised,
            "before_sha256": _digest(before), "after_sha256": _digest(revised),
        }

    def _check(
        self, proposal: Mapping[str, Any], target: str, checker: _GRANT_CHECKER | None, *, made: bool = True
    ) -> None:
        """MADE is a proposal that waits for the owner. One that is being made needs the agent's time to run still."""
        if proposal["agent_id"] is None:
            return
        if checker is None:
            from .notebook_access import check_grant, check_proposal

            checker = check_proposal if made else check_grant
        try:
            checker(self.project, self.owner, proposal["agent_id"], proposal["grant_id"], "propose", target)
        except (ValueError, OSError) as exc:
            raise ReviewError(ReviewErrorCode.REFUSED, "agent grant no longer authorizes proposal") from exc

    def _transaction(
        self,
        directory: int,
        proposal: dict[str, Any],
        group: dict[str, Any],
        *,
        forward: bool,
        grant_checker: _GRANT_CHECKER | None,
    ) -> None:
        source, destination = ("before", "after") if forward else ("after", "before")
        edits = group["edits"]
        self._verify(edits, source)
        group["attempted"] = []
        _state(group, "applying" if forward else "undoing")
        self._save(directory, proposal)
        try:
            # Native files are applied before a single CAS of the notebook manifest.
            for index, edit in enumerate(edits):
                if edit["kind"] != "file":
                    continue
                if forward:
                    self._check(proposal, edit["target"], grant_checker)
                group["attempted"].append(index)
                self._save(directory, proposal)
                self._change(edit, source, destination)
            block_indexes = [index for index, edit in enumerate(edits) if edit["kind"] != "file"]
            if block_indexes:
                if forward:
                    for index in block_indexes:
                        self._check(proposal, edits[index]["target"], grant_checker)
                group["attempted"].extend(block_indexes)
                self._save(directory, proposal)
                self._change_blocks([edits[index] for index in block_indexes], source, destination)
            self._verify(edits, destination)
            if forward:
                for edit in edits:
                    self._check(proposal, edit["target"], grant_checker)
            revision_key = "accepted_revision" if forward else "undone_revision"
            group[revision_key] = self.project.read().revision
            group["attempted"] = []
            _state(group, "accepted" if forward else "undone")
            if forward:
                record_group_accept_hunks(proposal, group)
            elif isinstance(group.get("hunk_states"), dict):
                rev = group["undone_revision"]
                for key, entry in group["hunk_states"].items():
                    if entry.get("state") == "accepted":
                        group["hunk_states"][key] = {**entry, "state": "undone", "undone_revision": rev}
            self._save(directory, proposal)
        except (ReviewError, ProjectError, OSError) as exc:
            # Reload the last durable journal after an uncertain storage failure.
            durable = self._get(directory, proposal["id"])
            durable_group = _group(durable, group["id"])
            if durable_group["state"] in {"applying", "undoing"}:
                self._rollback(directory, durable, durable_group)
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError(ReviewErrorCode.STORAGE, "review application interrupted") from exc

    def _rollback(self, directory: int, proposal: dict[str, Any], group: dict[str, Any]) -> None:
        forward = group["state"] == "applying"
        source, destination = ("after", "before") if forward else ("before", "after")
        conflicts: list[str] = []
        for index in reversed(group["attempted"]):
            edit = group["edits"][index]
            try:
                current = self._state(edit)
                if current == edit[source]:
                    self._change(edit, source, destination)
                elif current != edit[destination]:
                    conflicts.append(edit["target"])
            except (ReviewError, ProjectError, OSError):
                conflicts.append(edit["target"])
        if conflicts:
            group["recovery_conflicts"] = conflicts
            self._save(directory, proposal)
            raise ReviewError(ReviewErrorCode.RECOVERY, "external changes require comparison")
        group.pop("recovery_conflicts", None)
        group["attempted"] = []
        group["history"].append("rolled_back")
        _state(group, "pending" if forward else "accepted")
        self._save(directory, proposal)

    def _verify(self, edits: Sequence[Mapping[str, Any]], side: str) -> None:
        for edit in edits:
            if self._state(edit) != edit[side]:
                raise ReviewError(ReviewErrorCode.CONFLICT, f"changed target {edit['target']}")

    def _state(self, edit: Mapping[str, Any]) -> dict[str, Any]:
        if edit["kind"] == "file":
            return _native_read(self.project.root, edit["target"])
        return _block_state(self.project.read().pages, edit)

    def _change(self, edit: Mapping[str, Any], source: str, destination: str) -> None:
        if edit["kind"] == "file":
            _native_write(self.project.root, edit["target"], edit[source], edit[destination])
        else:
            self._change_blocks([edit], source, destination)

    def _change_blocks(
        self, edits: Sequence[Mapping[str, Any]], source: str, destination: str
    ) -> None:
        current = self.project.read()
        pages = current.pages
        for edit in edits:
            if _block_state(pages, edit) != edit[source]:
                raise ReviewError(ReviewErrorCode.CONFLICT, f"changed block {edit['target']}")
            pages = _replace_block(pages, edit, destination)
        try:
            self.project.save(current.revision, title=current.title, pages=pages)
        except ProjectError as exc:
            raise ReviewError(
                ReviewErrorCode.CONFLICT, "notebook changed during application"
            ) from exc

    @staticmethod
    def _require_state(group: Mapping[str, Any], state: str) -> None:
        if group["state"] != state:
            raise ReviewError(ReviewErrorCode.CONFLICT, f"group is {group['state']}")

    @contextmanager
    def _locked(self) -> Iterator[int]:
        try:
            with _directory(self.owner) as directory:
                metadata = os.fstat(directory)
                if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
                    raise ReviewError(ReviewErrorCode.REFUSED, "owner directory must be private 0700")
                lock = os.open(
                    "notebook-review.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600, dir_fd=directory,
                )
                try:
                    info = os.fstat(lock)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                        raise ReviewError(ReviewErrorCode.REFUSED, "invalid review lock")
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise ReviewError(ReviewErrorCode.CONFLICT, "review writer busy") from exc
                    yield directory
                finally:
                    let_go(lock)
        except OSError as exc:
            raise ReviewError(ReviewErrorCode.STORAGE, "owner review storage") from exc

    def _get(self, directory: int, proposal_id: str) -> dict[str, Any]:
        record = _load(directory, _record_name(proposal_id))
        if record["id"] != proposal_id or record["project_id"] != self.project.read().project_id:
            raise ReviewError(ReviewErrorCode.REFUSED, "proposal belongs to another project")
        return record

    @staticmethod
    def _save(directory: int, proposal: Mapping[str, Any]) -> None:
        # The desktop polls this private lock's timestamp, never the project's files.
        # Signal while the lock is held so a reader retries if it races this write.
        os.utime("notebook-review.lock", dir_fd=directory, follow_symlinks=False)
        _write(directory, _record_name(proposal["id"]), _encode(proposal), mode=0o600)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Trusted owner command surface. Agent proposal callers use explicit grants."""
    store = ReviewStore(project, owner)
    if action == "propose":
        _mapping(params, {"author", "groups"}, {"agent_id", "grant_id"})
        return store.propose(
            author=params["author"], groups=params["groups"],
            agent_id=params.get("agent_id"), grant_id=params.get("grant_id"),
        )
    if action == "list":
        _mapping(params, set())
        return {"proposals": with_agent_name(project, owner, store.list())}
    if action == "get":
        _mapping(params, {"proposal_id"})
        return with_agent_name(project, owner, [store.get(params["proposal_id"])])[0]
    if action == "three_way":
        _mapping(params, {"proposal_id"}, {"group_id"})
        return store.three_way(params["proposal_id"], params.get("group_id"))
    if action == "resolve_hunks":
        _mapping(params, {"proposal_id", "group_id", "decisions"})
        return store.resolve_hunks(params["proposal_id"], params["group_id"], params["decisions"])
    if action == "undo_accepted":
        _mapping(params, {"proposal_id", "group_id"}, {"hunk_indexes"})
        return store.undo_accepted(params["proposal_id"], params["group_id"], params.get("hunk_indexes"))
    _mapping(params, {"proposal_id", "group_id"})
    group_routes = {
        "compare": store.compare, "accept": store.accept,
        "reject": store.reject, "undo": store.undo, "recover": store.recover,
    }
    if operation := group_routes.get(action):
        return operation(params["proposal_id"], params["group_id"])
    raise ReviewError(ReviewErrorCode.INVALID, "unknown review action")


def _group(proposal: Mapping[str, Any], group_id: str) -> dict[str, Any]:
    for group in proposal["groups"]:
        if group["id"] == group_id:
            return group
    raise ReviewError(ReviewErrorCode.MISSING, "review group")


def _state(group: dict[str, Any], state: str) -> None:
    group["state"] = state
    group["history"].append(state)


def _find_page(pages: Sequence[Page], page_id: str) -> Page:
    for page in pages:
        if page.id == page_id:
            return page
    raise ReviewError(ReviewErrorCode.MISSING, "review page")


def _find_block(pages: Sequence[Page], block_id: str) -> tuple[Page, Block]:
    for page in pages:
        for block in page.blocks:
            if block.id == block_id:
                return page, block
    raise ReviewError(ReviewErrorCode.MISSING, "review block")


def _block(block: Block) -> dict[str, Any]:
    result = asdict(block)
    result["references"] = list(block.references)
    return result


def _block_state(pages: Sequence[Page], edit: Mapping[str, Any]) -> dict[str, Any]:
    if edit["before"]["block"] is None:
        page = _find_page(pages, edit["after"]["page"])
        identifier = edit["after"]["block"]["id"]
        for candidate_page in pages:
            for block in candidate_page.blocks:
                if block.id == identifier:
                    return {"page": candidate_page.id, "block": _block(block)}
        return {"page": page.id, "block": None}
    page, block = _find_block(pages, edit["target"])
    return {"page": page.id, "block": _block(block)}


def _replace_block(pages: tuple[Page, ...], edit: Mapping[str, Any], side: str) -> tuple[Page, ...]:
    state = edit[side]
    target = state["page"]
    block_data = state["block"]
    block_id = edit["after"]["block"]["id"]
    updated = None
    if block_data is not None:
        updated = Block(
            block_data["id"],
            block_data["text"],
            tuple(block_data["references"]),
            block_data["metadata"],
        )
    result = []
    for page in pages:
        if page.id != target:
            result.append(page)
            continue
        blocks = []
        found = False
        for block in page.blocks:
            if block.id == block_id:
                found = True
                if updated is not None:
                    blocks.append(updated)
            else:
                blocks.append(block)
        if not found and updated is not None:
            blocks.append(updated)
        result.append(replace(page, blocks=tuple(blocks)))
    return tuple(result)


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ReviewError(ReviewErrorCode.INVALID, "invalid review identifier")
    return value


def _record_name(proposal_id: str) -> str:
    return f"review-{_identifier(proposal_id)}.json"


def _mapping(value: Any, required: set[str], optional: set[str] | None = None) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ReviewError(ReviewErrorCode.INVALID, "expected review object")
    allowed = required if optional is None else required | optional
    if not required <= set(value) <= allowed:
        raise ReviewError(ReviewErrorCode.INVALID, "invalid review fields")
    return value


def _sequence(value: Any, maximum: int, label: str) -> Sequence[Any]:
    if not isinstance(value, (list, tuple)) or not 1 <= len(value) <= maximum:
        raise ReviewError(ReviewErrorCode.INVALID, f"invalid {label}")
    return value


def _labels(value: Any, label: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_CITATIONS:
        raise ReviewError(ReviewErrorCode.INVALID, label)
    return [_text(item, label, maximum=4096) for item in value]


def _text(value: Any, label: str, *, maximum: int = _MAX_TEXT_BYTES) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ReviewError(ReviewErrorCode.INVALID, label)
    try:
        if len(value.encode()) > maximum:
            raise ReviewError(ReviewErrorCode.LIMIT, label)
    except UnicodeEncodeError as exc:
        raise ReviewError(ReviewErrorCode.INVALID, label) from exc
    return value


def _encode(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(_encode(value)).hexdigest()


def _load(directory: int, name: str) -> dict[str, Any]:
    raw, _ = _read(directory, name, maximum=_MAX_RECORD_BYTES)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ReviewError(ReviewErrorCode.INVALID, "invalid decision record") from exc
    if not isinstance(data, dict) or data.get("schema") != "synth.notebook-review.v1":
        raise ReviewError(ReviewErrorCode.INVALID, "unsupported decision record")
    _mapping(
        data,
        {"schema", "id", "project_id", "base_revision", "author", "agent_id", "grant_id", "groups"},
    )
    _identifier(data["id"])
    _identifier(data["project_id"])
    for group in _sequence(data["groups"], _MAX_GROUPS, "groups"):
        _mapping(
            group,
            {"id", "citations", "affected_claims", "edits", "state", "attempted", "history", "accepted_revision"},
            {"recovery_conflicts", "undone_revision", "hunk_states"},
        )
        _identifier(group["id"])
        if group["state"] not in {
            "pending", "applying", "accepted", "partially_accepted", "undoing", "undone", "rejected",
        }:
            raise ReviewError(ReviewErrorCode.INVALID, "unknown decision state")
        edits = _sequence(group["edits"], _MAX_EDITS, "edits")
        attempted = group["attempted"]
        if (
            not isinstance(attempted, list)
            or len(attempted) > len(edits)
            or any(type(i) is not int or i < 0 or i >= len(edits) for i in attempted)
            or len(set(attempted)) != len(attempted)
            or (attempted and group["state"] not in {"applying", "undoing"})
        ):
            raise ReviewError(ReviewErrorCode.INVALID, "invalid recovery journal")
        for edit in edits:
            _mapping(edit, {"kind", "target", "before", "after", "before_sha256", "after_sha256"})
            if edit["kind"] not in {"file", "block", "promote", *_STRUCTURED}:
                raise ReviewError(ReviewErrorCode.INVALID, "invalid edit kind")
            for side in ("before", "after"):
                if not isinstance(edit[side], dict) or edit[f"{side}_sha256"] != _digest(edit[side]):
                    raise ReviewError(ReviewErrorCode.INVALID, "decision content digest mismatch")
        if "hunk_states" in group:
            validate_hunk_states(group["hunk_states"], len(edits))
    return data


@contextmanager
def _directory(root: Path, extra: tuple[str, ...] = ()) -> Iterator[int]:
    if not root.is_absolute() or ".." in root.parts:
        raise ReviewError(ReviewErrorCode.INVALID, "expected absolute directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root.anchor, flags)
    try:
        for name in (*root.parts[1:], *extra):
            child = os.open(name, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _native_parts(root: Path, relative: str) -> tuple[str, ...]:
    parts = tuple(relative.split("/"))
    if (
        any(not part or part.startswith(".") or "\\" in part or ":" in part for part in parts)
        or Path(parts[-1]).suffix.lower() not in _SUFFIXES
    ):
        raise ReviewError(ReviewErrorCode.REFUSED, "unsupported native project path")
    if project_credential(root, relative) is not None:
        raise ReviewError(ReviewErrorCode.REFUSED, "a review never reads or writes a credential file")
    return parts


def _native_read(root: Path, relative: str) -> dict[str, Any]:
    parts = _native_parts(root, relative)
    try:
        with _directory(root, parts[:-1]) as directory:
            data, mode = _read(directory, parts[-1], maximum=_MAX_TEXT_BYTES)
    except OSError as exc:
        raise ReviewError(ReviewErrorCode.REFUSED, "native target unavailable") from exc
    try:
        text = data.decode()
    except UnicodeDecodeError as exc:
        raise ReviewError(ReviewErrorCode.INVALID, "native target must be UTF-8 text") from exc
    return {"text": _text(text, "native target"), "mode": mode}


def _native_write(
    root: Path, relative: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> None:
    parts = _native_parts(root, relative)
    try:
        with _directory(root, parts[:-1]) as directory:
            expected = (before["text"].encode(), before["mode"])
            _write(
                directory, parts[-1], after["text"].encode(), mode=after["mode"], expected=expected
            )
    except OSError as exc:
        raise ReviewError(ReviewErrorCode.STORAGE, "native target write failed") from exc


def _read(directory: int, name: str, *, maximum: int) -> tuple[bytes, int]:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError as exc:
        raise ReviewError(ReviewErrorCode.MISSING, "review target unavailable") from exc
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ReviewError(ReviewErrorCode.REFUSED, "target must be regular and unlinked")
        if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o7000:
            raise ReviewError(ReviewErrorCode.REFUSED, "target ownership or mode")
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ReviewError(ReviewErrorCode.LIMIT, "review target too large")
    return data, stat.S_IMODE(metadata.st_mode)


def _write(
    directory: int,
    name: str,
    data: bytes,
    *,
    mode: int,
    expected: tuple[bytes, int] | None = None,
) -> None:
    if len(data) > _MAX_RECORD_BYTES:
        raise ReviewError(ReviewErrorCode.LIMIT, "decision record too large")
    temporary = f".review-write-{new_id()}"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    renamed = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if expected is not None and _read(directory, name, maximum=_MAX_TEXT_BYTES) != expected:
            raise ReviewError(ReviewErrorCode.CONFLICT, "native target changed during write")
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        renamed = True
        os.fsync(directory)
    finally:
        if not renamed:
            os.unlink(temporary, dir_fd=directory)
