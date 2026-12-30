"""Owner-selected notebook copies. No thread, job, grant or external service actions."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sqlite3
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .notebook_project import (
    Block,
    NotebookProject,
    Page,
    ProjectError,
    ProjectSnapshot,
    _canonical_json_bytes,
    _decode,
    _draft,
    _loads_strict_json,
)
from .research_transfer_file import (
    _LISTS,
    FACTS,
    SCHEMA,
    SCHEMA_V2,
    TransferError,
    check_completion,
    completion_evidence,
    digest,
    identifier,
    read_selection,
)

__all__ = ("Destination", "TransferError", "main")

_FIELDS = (
    ("owner", "Source owner"),
    ("source_ref", "Original transcript"),
    ("revision", "Source revision"),
    ("state", "Source state"),
    ("holds", "Hold"),
    ("permissions", "Historical permission"),
    ("worktree", "Worktree"),
    ("groups", "Group"),
    ("pins", "Pin"),
    ("assumptions", "Assumption"),
    ("notes", "Private note"),
    ("result", "Reported result"),
    ("negative_results", "Negative result"),
    ("contrary_evidence", "Contrary evidence"),
    ("decisions", "Decision"),
    ("next_decision", "Next decision"),
    ("trigger_ref", "Trigger reference"),
    ("receipt_ref", "Result receipt"),
)


def _json(value: Any) -> str:
    return _canonical_json_bytes(value).decode()


def _key(kind: str, identity: str) -> str:
    return "copy-" + kind + "-" + digest([kind, identity])


def _workflow_page(row: dict, captured: str, binding: str) -> Page:
    key = _key("workflow", row["thread"])
    question_id = key + "-question"
    metadata = {
        "question": {
            "status": "open",
            "assumptions": row["assumptions"],
            "author": row["owner"],
            "created_at": captured,
            "promoted_at": captured,
            "subquestions": [row["next_decision"]],
            "possible_answers": [],
            "contrary_evidence": row["contrary_evidence"],
            "change_conditions": [],
            "attachments": [],
        },
        "research_transfer": {
            "schema": SCHEMA_V2 if "limitations" in row else SCHEMA,
            "thread": row["thread"],
            "binding": binding,
            "timestamp_scope": "transfer_capture",
            "source_transcript_retained": True,
            "row_sha256": digest(row),
            "visibility": "private",
            "custody": "source_retained",
            "write_transfer": False,
        },
    }
    blocks = [Block(question_id, row["question"], metadata=_json(metadata))]

    def append(field: str, label: str, value: str, original: Any) -> None:
        data = {
            "parent_id": question_id,
            "research_transfer_field": {"name": field, "value": original, "visibility": "private"},
        }
        blocks.append(Block(f"{key}-{len(blocks)}", label + " · " + value, metadata=_json(data)))

    for field, label in _FIELDS:
        values = row[field]
        for item in values if isinstance(values, list) else [values]:
            if item is not None:
                append(field, label, item, item)
    for limitation in row.get("limitations", ()):
        append("limitations", "Limitation", limitation, limitation)
    for evidence in row["evidence"]:
        append(
            "evidence",
            "Reported evidence",
            f"{evidence['relation']} · {evidence['reference']} · {evidence['locator']} · {evidence['reason']}",
            evidence,
        )
    for job in row["jobs"]:
        append("jobs", "Job reference", f"(({_key('job', job)}-record))", job)
    return Page(key, row["investigation"], tuple(blocks))


def _job_page(job: dict, binding: str) -> Page:
    key = _key("job", job["id"])
    data = {
        "research_transfer": {
            "schema": SCHEMA,
            "binding": binding,
            "job": job,
            "record_only": True,
            "row_sha256": digest(job),
        }
    }
    record = Block(key + "-record", f"{job['id']} · {job['state']} · {job['owner']}", metadata=_json(data))
    values = [
        Block(f"{key}-{name}", f"{name.capitalize()} reference · {job[name]}")
        for name in ("request", "budget", "result")
        if job[name] is not None
    ]
    return Page(key, "Job reference · " + job["id"], (record, *values))


def _gaps(row: dict) -> list[str]:
    gaps = []
    if row["state"] in {"running", "queued"} and not row["jobs"]:
        gaps.append("job_reference_missing")
    if row["state"] == "scheduled" and not row["trigger_ref"]:
        gaps.append("trigger_reference_missing")
    if row["state"] in {"finished", "failed"} and not row["receipt_ref"]:
        gaps.append("result_receipt_missing")
    if row["state"] in {"paused", "blocked"} and not row["holds"]:
        gaps.append("hold_reason_missing")
    return gaps


@dataclass(frozen=True, slots=True)
class _Plan:
    before: ProjectSnapshot
    after: ProjectSnapshot
    report: dict[str, Any]

    def complete(self) -> bool:
        return not self.report["conflicts"] and self.before == self.after


@dataclass(frozen=True, slots=True)
class Destination:
    """A dedicated private notebook, bound to caller-supplied opaque references."""

    root: Path
    account_ref: str
    project_id: str

    def __post_init__(self) -> None:
        identifier(self.account_ref)
        identifier(self.project_id)
        if not self.root.is_absolute() or self.root.resolve() != self.root:
            raise TransferError("invalid_destination")

    @property
    def _title(self) -> str:
        # The container identity stays stable across workflow versions and reviewed additions.
        return "Private research copies · " + digest([SCHEMA, self.account_ref, self.project_id])

    def initialize(self) -> dict:
        project = NotebookProject.create(self.root, self._title, new_directory=True)
        return {"status": "initialized", "notebook_id": project.read().project_id, "write_transfer": False}

    def _open(self) -> NotebookProject:
        for path in (self.root, self.root / ".synth-notebook"):
            info = path.lstat()
            if (
                path.resolve() != path
                or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise TransferError("unsafe_destination")
        project = NotebookProject.open(self.root)
        snapshot = project.read()
        if snapshot.title != self._title:
            raise TransferError("destination_binding_mismatch")
        for page in snapshot.pages:
            if not page.id.startswith(("copy-workflow-", "copy-job-")):
                continue
            meta = json.loads(page.blocks[0].metadata or "{}") if page.blocks else {}
            record = meta.get("research_transfer")
            if not isinstance(record, dict) or record.get("binding") != digest(self._title):
                raise TransferError("destination_binding_mismatch")
        return project

    def _plan(self, source: Path, before: ProjectSnapshot) -> _Plan:
        if source.is_relative_to(self.root) or before.title != self._title:
            raise TransferError("invalid_transfer_boundary")
        doc, source_digest = read_selection(source, self.account_ref, self.project_id)
        existing = {p.id: p for p in before.pages}
        additions = []
        conflicts = []
        summaries = []
        requested = set()

        def include(page: Page) -> str:
            requested.add(page.id)
            if page.id not in existing:
                additions.append(page)
                return "new"
            if existing[page.id] == page:
                return "unchanged"
            conflicts.append(page.id)
            return "conflict"

        jobs = {job["id"]: job for job in doc["jobs"]}
        for job in jobs.values():
            include(_job_page(job, digest(self._title)))
        for row in doc["workflows"]:
            captured = doc["captured_at"]
            old = existing.get(_key("workflow", row["thread"]))
            if old is not None:
                meta = json.loads(old.blocks[0].metadata)
                if isinstance(meta.get("question"), dict):
                    captured = meta["question"].get("created_at", captured)
            page = _workflow_page(row, captured, digest(self._title))
            summaries.append(
                {
                    "page_id": page.id,
                    "thread_sha256": digest(row["thread"]),
                    "record_sha256": digest(row),
                    "state": row["state"],
                    "disposition": include(page),
                    "gaps": _gaps(row),
                    "holds": len(row["holds"]),
                    "pins": len(row["pins"]),
                    "groups": len(row["groups"]),
                    "job_refs": [digest(jobs[item]) for item in row["jobs"]],
                    "reference": {field: digest(row[field]) for field in FACTS},
                    **({"limitations_sha256": digest(row["limitations"]), "citations_sha256": digest(row["evidence"])}
                       if doc["schema"] == SCHEMA_V2 else {}),
                }
            )
        raw, payload = _draft(before.revision, before.project_id, before.title, (*before.pages, *additions))
        if len(raw) > LIMITS.notebook_project_max_bytes:
            raise TransferError("portfolio_too_large")
        after = _decode(_canonical_json_bytes(payload))
        if after.pages != (*before.pages, *additions):
            raise TransferError("lossy_notebook_copy")
        report = {
            "schema": ("synth.research-transfer-review.v2" if doc["schema"] == SCHEMA_V2
                       else "synth.research-transfer-review.v1"),
            "source_sha256": source_digest,
            "source_location_sha256": digest(str(source)),
            "destination_sha256": digest(str(self.root)),
            "binding_sha256": digest(self._title),
            "notebook_id": before.project_id,
            "base_revision": before.revision,
            "candidate_revision": after.revision,
            "workflow_count": len(summaries),
            "unique_jobs": len(jobs),
            "state_counts": dict(Counter(row["state"] for row in doc["workflows"])),
            "new_pages": len(additions),
            "conflicts": conflicts,
            "workflows": summaries,
            "other_pages_retained": len(existing.keys() - requested),
            "write_transfer": False,
            "jobs_started": 0,
            "agents_started": 0,
            "grants_created": 0,
            "subscription_verified": False,
            "source_custody": "retained_by_declaration",
        }
        self._seal(report, before, after, "portfolio-")
        return _Plan(before, after, report)

    def _seal(self, report: dict, before: ProjectSnapshot, after: ProjectSnapshot, prefix: str) -> None:
        # Reimporting identical bytes after undo needs a fresh approval and grant.
        # Follow only this selection's durable receipts, never enumerate unrelated history.
        if not report["conflicts"] and before != after:
            project = NotebookProject(self.root)
            for _ in range(64):
                previous = prefix + digest(report)
                undo = project.change("undo-" + previous)
                if undo is None:
                    raise TransferError("rollback_conflict")
                if not undo.made:
                    break
                if undo.before != after.revision or undo.revision != before.revision:
                    raise TransferError("rollback_conflict")
                report["prior_rollback"] = previous
            else:
                raise TransferError("rollback_history_limit")
        report["approval_digest"] = None if report["conflicts"] else digest(report)

    def recover(self, thread: str) -> dict:
        """Reconstruct one private source record from notebook blocks without opening the original file."""
        snapshot = self._open().read()
        pages = {page.id: page for page in snapshot.pages}
        return self._recover_record(snapshot, pages, thread)

    def _recover_record(self, snapshot: ProjectSnapshot, pages: dict[str, Page], thread: str) -> dict:
        """Check one record in an already opened private copy at one revision."""
        try:
            page = pages[_key("workflow", identifier(thread))]
            root = page.blocks[0]
            meta = json.loads(root.metadata)
            record = meta["research_transfer"]
            row = {
                "thread": thread,
                "investigation": page.title,
                "source_transcript_retained": True,
                "question": root.text,
                "trigger_ref": None,
                "receipt_ref": None,
                **{key: [] for key in (*_LISTS, "jobs", "evidence")},
            }
            if record["schema"] == SCHEMA_V2:
                row["limitations"] = []
            for block in page.blocks[1:]:
                item = json.loads(block.metadata)["research_transfer_field"]
                name, value = item["name"], item["value"]
                if name in _LISTS or name in ("jobs", "evidence", "limitations"):
                    row[name].append(value)
                else:
                    row[name] = value
            if (
                record["row_sha256"] != digest(row)
                or _workflow_page(row, meta["question"]["created_at"], digest(self._title)) != page
            ):
                raise TransferError("local_copy_diverged")
            jobs = []
            for job_id in row["jobs"]:
                job_page = pages[_key("job", job_id)]
                job = json.loads(job_page.blocks[0].metadata)["research_transfer"]["job"]
                if job_page != _job_page(job, digest(self._title)):
                    raise TransferError("job_reference_diverged")
                jobs.append(job)
            return {"workflow": row, "jobs": jobs, "notebook_revision": snapshot.revision, "write_transfer": False}
        except (KeyError, TypeError, IndexError, json.JSONDecodeError):
            raise TransferError("private_copy_unavailable") from None

    @staticmethod
    def reviewed_workflow(before: ProjectSnapshot, after: ProjectSnapshot, key: str) -> bool:
        """Selection is restricted to pages added or changed by this validated receipt."""
        old = next((page for page in before.pages if page.id == key), None)
        return any(page.id == key and page != old for page in after.pages)

    @staticmethod
    def _linked(snapshot: ProjectSnapshot, job_id: str) -> set[str]:
        pages = set()
        for page in snapshot.pages:
            if not page.id.startswith("copy-workflow-"):
                continue
            for block in page.blocks[1:]:
                metadata = json.loads(block.metadata or "{}")
                item = metadata.get("research_transfer_field") if isinstance(metadata, dict) else None
                if isinstance(item, dict) and item.get("name") == "jobs" and item.get("value") == job_id:
                    pages.add(page.id)
                    break
        return pages

    def _completion_rows(self, before: ProjectSnapshot, after: ProjectSnapshot) -> tuple[str, list[dict]]:
        """Verify a single transition again when opening a receipt for rollback or a new grant."""
        old = {page.id: page for page in before.pages}
        new = {page.id: page for page in after.pages}
        if before.title != self._title or before.title != after.title or list(old) != list(new):
            raise TransferError("invalid_completion")
        changed = {key for key in old if old[key] != new[key]}
        jobs = [key for key in changed if key.startswith("copy-job-")]
        if len(jobs) != 1:
            raise TransferError("one_job_required")
        try:
            job = json.loads(old[jobs[0]].blocks[0].metadata)["research_transfer"]["job"]
            job_id = job["id"]
            linked = self._linked(before, job_id)
            if not linked or jobs[0] != _key("job", job_id) or changed != linked | set(jobs):
                raise TransferError("incomplete_job_selection")
            updates = []
            for key in sorted(linked):
                thread = json.loads(old[key].blocks[0].metadata)["research_transfer"]["thread"]
                prior = self._recover_record(before, old, thread)
                updated = self._recover_record(after, new, thread)
                if len(prior["jobs"]) != 1 or len(updated["jobs"]) != 1:
                    raise TransferError("one_job_required")
                row, successor = prior["workflow"], updated["workflow"]
                check_completion(row, successor, job, updated["jobs"][0])
                updates.append(
                    {
                        "page_id": key,
                        "thread_sha256": digest(thread),
                        "from_state": row["state"],
                        "from_sha256": digest(row),
                        "to_sha256": digest(successor),
                        "citations_sha256": digest(successor["evidence"]),
                        **({"limitations_sha256": digest(successor["limitations"])} if "limitations" in successor else {}),
                    }
                )
            return job_id, updates
        except (TypeError, KeyError, IndexError, json.JSONDecodeError):
            raise TransferError("invalid_completion") from None

    def _finish_plan(
        self,
        project: NotebookProject,
        before: ProjectSnapshot,
        source: Path,
        prior_change: str,
        receipt: Path,
        request: Path | None,
    ) -> _Plan:
        if any(p.is_relative_to(self.root) for p in (source, receipt, request) if p is not None):
            raise TransferError("invalid_transfer_boundary")
        if not re.fullmatch(r"portfolio-[a-f0-9]{64}", prior_change) or self.rolled_back(project, prior_change):
            raise TransferError("active_pending_copy_required")
        original, pending = self.copy_revisions(project, prior_change)
        doc, source_hash = read_selection(source, self.account_ref, self.project_id)
        if len(doc["jobs"]) != 1:
            raise TransferError("one_job_required")
        job = doc["jobs"][0]
        job_key = _key("job", job["id"])
        linked = self._linked(pending, job["id"])
        targets = {_key("workflow", row["thread"]) for row in doc["workflows"]}
        if targets != linked or self._linked(before, job["id"]) != linked:
            raise TransferError("incomplete_job_selection")
        approved = {p.id: p for p in pending.pages[len(original.pages) :]}
        current = {p.id: p for p in before.pages}
        if any(k not in approved or current.get(k) != approved[k] for k in targets | {job_key}):
            raise TransferError("pending_copy_changed")
        binding = digest(self._title)
        current[job_key] = _job_page(job, binding)
        for row in doc["workflows"]:
            key = _key("workflow", row["thread"])
            capture = json.loads(approved[key].blocks[0].metadata)["question"]["created_at"]
            if datetime.fromisoformat(doc["captured_at"]) < datetime.fromisoformat(capture):
                raise TransferError("completion_before_pending_copy")
            current[key] = _workflow_page(row, capture, binding)
        pages = tuple(current.values())
        raw, payload = _draft(before.revision, before.project_id, before.title, pages)
        after = _decode(_canonical_json_bytes(payload))
        if len(raw) > LIMITS.notebook_project_max_bytes or after.pages != pages:
            raise TransferError("lossy_notebook_copy")
        job_id, updates = self._completion_rows(before, after)
        old_job = json.loads(approved[job_key].blocks[0].metadata)["research_transfer"]["job"]
        report = {
            "schema": ("synth.research-job-completion.v2" if doc["schema"] == SCHEMA_V2
                       else "synth.research-job-completion.v1"),
            "prior_change_id": prior_change,
            "prior_revision": pending.revision,
            "source_sha256": source_hash,
            "source_location_sha256": digest(str(source)),
            "destination_sha256": digest(str(self.root)),
            "binding_sha256": binding,
            "notebook_id": before.project_id,
            "base_revision": before.revision,
            "candidate_revision": after.revision,
            "job_id_sha256": digest(job_id),
            "request_ref_sha256": digest(job["request"]),
            "budget_ref_sha256": digest(job["budget"]),
            "pending_job_sha256": digest(old_job),
            "finished_job_sha256": digest(job),
            "from_state": old_job["state"],
            "to_state": job["state"],
            "evidence": completion_evidence(job, receipt, request),
            "workflows": updates,
            "workflow_count": len(updates),
            "unique_jobs": 1,
            "new_pages": 0,
            "conflicts": [],
            "write_transfer": False,
            "jobs_started": 0,
            "agents_started": 0,
            "grants_created": 0,
        }
        self._seal(report, before, after, "finished-")
        return _Plan(before, after, report)

    def finish(
        self,
        source: Path,
        prior_change: str,
        receipt: Path,
        *,
        request: Path | None = None,
        approval_digest: str | None = None,
    ) -> dict:
        """Preview, or explicitly approve, one external job completion. Never launch or follow it."""
        project = self._open()
        if approval_digest is None:
            plan = self._finish_plan(project, project.read(), source, prior_change, receipt, request)
            return {**plan.report, "status": "completion_preview"}
        change_id, before = self._base(project, "finished-", approval_digest)
        plan = self._finish_plan(project, before, source, prior_change, receipt, request)
        return self._commit(project, change_id, plan, source, receipt, request)

    def preview(self, source: Path) -> dict:
        return {**self._plan(source, self._open().read()).report, "status": "preview"}

    def verify(self, source: Path) -> dict:
        plan = self._plan(source, self._open().read())
        if not plan.complete():
            raise TransferError("portfolio_not_identical")
        return {**plan.report, "status": "verified_copy"}

    @staticmethod
    def _base(project: NotebookProject, prefix: str, approval_digest: str) -> tuple[str, ProjectSnapshot]:
        if not isinstance(approval_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", approval_digest):
            raise TransferError("approval_required")
        change_id = prefix + approval_digest
        change = project.change(change_id)
        current = project.read()
        if change and change.made:
            if change.revision != current.revision or not change.before:
                raise TransferError("destination_changed_after_copy")
            before = project.revision(change.before)
        else:
            before = current
        return change_id, before

    def copy(self, source: Path, approval_digest: str) -> dict:
        project = self._open()
        change_id, before = self._base(project, "portfolio-", approval_digest)
        return self._commit(project, change_id, self._plan(source, before), source)

    def _commit(
        self,
        project: NotebookProject,
        change_id: str,
        plan: _Plan,
        source: Path,
        receipt: Path | None = None,
        request: Path | None = None,
    ) -> dict:
        before = plan.before
        change = project.change(change_id)
        current = project.read()
        approval_digest = change_id.partition("-")[2]
        if plan.report["conflicts"]:
            raise TransferError("portfolio_conflict")
        if not hmac.compare_digest(plan.report["approval_digest"], approval_digest):
            raise TransferError("stale_review")
        if plan.complete():
            return {**plan.report, "status": "unchanged"}
        if change and change.made and current != plan.after:
            raise TransferError("destination_changed_after_copy")
        if change is None:
            raise TransferError("pending_copy_conflict")
        if not change.made and change_id not in project.draft_ids():
            project.stage_draft(before.revision, title=before.title, pages=plan.after.pages, change_id=change_id)
        replaced = False
        if not change.made or change_id in project.draft_ids():
            draft = project.read_draft(change_id)
            if draft.base_revision != before.revision or draft.candidate != plan.after:
                raise TransferError("draft_changed")
            selected, source_hash = read_selection(source, self.account_ref, self.project_id)
            if source_hash != plan.report["source_sha256"]:
                raise TransferError("source_changed")
            if (
                receipt is not None
                and completion_evidence(selected["jobs"][0], receipt, request) != plan.report["evidence"]
            ):
                raise TransferError("source_changed")
            replaced = project.commit_draft_result(change_id).replaced
        if self._open().read() != plan.after:
            raise TransferError("copy_readback_failed")
        return {**plan.report, "status": "copied" if replaced else "replayed", "change_id": change_id}

    def copy_revisions(self, project: NotebookProject, change_id: str) -> tuple[ProjectSnapshot, ProjectSnapshot]:
        """Only validated copies and their explicit job completions supply a rollback pair."""
        if not re.fullmatch(r"(?:portfolio|finished)-[a-f0-9]{64}", change_id) or change_id in project.draft_ids():
            raise TransferError("completed_copy_required")
        receipt = project.change(change_id)
        if not receipt or not receipt.made or not receipt.before or not receipt.revision:
            raise TransferError("completed_copy_required")
        before = project.revision(receipt.before)
        after = project.revision(receipt.revision)
        if change_id.startswith("finished-"):
            self._completion_rows(before, after)
            return before, after
        added = after.pages[len(before.pages) :]
        if (
            not added
            or after.pages[: len(before.pages)] != before.pages
            or before.title != self._title
            or after.title != before.title
            or any(not p.id.startswith(("copy-workflow-", "copy-job-")) for p in added)
        ):
            raise TransferError("not_an_append_only_copy")
        return before, after

    @staticmethod
    def rolled_back(project: NotebookProject, change_id: str) -> bool:
        undo = project.change("undo-" + change_id)
        return undo is None or undo.made

    def rollback(self, change_id: str, approval_digest: str | None = None) -> dict:
        """Restore only the exact pre-copy snapshot. Retain immutable revision history."""
        project = self._open()
        before, after = self.copy_revisions(project, change_id)
        undo_id = "undo-" + change_id
        undo = project.change(undo_id)
        current = project.read()
        if undo is None or (undo.made and (undo.before != after.revision or undo.revision != before.revision)):
            raise TransferError("rollback_conflict")
        if current != (before if undo.made else after):
            raise TransferError("destination_changed_after_copy")
        report = {
            "schema": "synth.research-transfer-rollback.v1",
            "change_id": change_id,
            "notebook_id": after.project_id,
            "destination_sha256": digest(str(self.root)),
            "from_revision": after.revision,
            "to_revision": before.revision,
            "removed_pages": len(after.pages) - len(before.pages),
            "history_retained": True,
            "write_transfer": False,
        }
        if change_id.startswith("finished-"):
            report["restored_pages"] = sum(a != b for a, b in zip(before.pages, after.pages, strict=True))
        report["approval_digest"] = digest(report)
        if approval_digest is None:
            return {**report, "status": "rollback_preview"}
        if not re.fullmatch(r"[a-f0-9]{64}", approval_digest) or not hmac.compare_digest(
            approval_digest, report["approval_digest"]
        ):
            raise TransferError("stale_rollback_review")
        if not undo.made and undo_id not in project.draft_ids():
            project.stage_draft(after.revision, title=before.title, pages=before.pages, change_id=undo_id)
        draft = project.read_draft(undo_id)
        if draft.base_revision != after.revision or draft.candidate != before:
            raise TransferError("rollback_draft_changed")
        committed = project.commit_draft_result(undo_id)
        if self._open().read() != before:
            raise TransferError("rollback_readback_failed")
        return {**report, "status": "rolled_back" if committed.replaced else "already_rolled_back"}


def _reader_command(destination: Destination, preview: bool) -> dict:
    """Trusted host input goes through stdin so grant identities stay out of argv."""
    from .notebook_mcp import bound_notebook_tools
    from .notebook_transfer_reader import TransferReader, preview_reader

    raw = sys.stdin.buffer.read(8193)
    if len(raw) > 8192:
        raise TransferError("reader_binding_too_large")
    request = _loads_strict_json(raw.decode())
    keys = {"owner", "change_id", "recipient_thread", "source_thread", "agent_id"}
    if isinstance(request, dict) and "keep_id" in request:
        keys.add("keep_id")
    if not preview:
        keys.update(("grant_id", "selection_digest"))
    if not isinstance(request, dict) or set(request) != keys or not all(isinstance(v, str) for v in request.values()):
        raise TransferError("reader_binding_invalid")
    owner = Path(request["owner"])
    if preview:
        return preview_reader(
            destination,
            owner,
            request["change_id"],
            request["source_thread"],
            request["recipient_thread"],
            request["agent_id"],
            request.get("keep_id"),
        )
    binding = TransferReader(
        destination.root,
        owner,
        request["grant_id"],
        request["agent_id"],
        request["recipient_thread"],
        request["change_id"],
        request["selection_digest"],
        destination.account_ref,
        destination.project_id,
        request["source_thread"],
        request.get("keep_id"),
    )
    (tool,) = bound_notebook_tools(binding)
    if not tool.read_only or tool.name != "notebook_transferred_investigation":
        raise TransferError("unexpected_reader_capabilities")
    return tool.call()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Copy selected private workflow records into an isolated notebook")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in (
        "init",
        "preview",
        "copy",
        "verify",
        "rollback-preview",
        "rollback",
        "reader-preview",
        "read",
        "finish-preview",
        "finish",
    ):
        leaf = sub.add_parser(command)
        leaf.add_argument("--destination", type=Path, required=True)
        leaf.add_argument("--account-ref", required=True)
        leaf.add_argument("--project-id", required=True)
        if command.startswith("finish"):
            leaf.add_argument("--change-id", required=True, help="Original pending copy receipt")
            leaf.add_argument("--receipt", type=Path, required=True, help="Private finished job receipt JSON")
            leaf.add_argument("--request", type=Path, help="Retained request JSON for a native local receipt")
            leaf.add_argument("--file", type=Path, required=True)
        elif command.startswith("rollback"):
            leaf.add_argument("--change-id", required=True)
        elif command in ("copy", "preview", "verify"):
            leaf.add_argument("--file", type=Path, required=True)
        if command in ("copy", "rollback", "finish"):
            leaf.add_argument("--approval-digest", required=True)
    args = parser.parse_args(argv)
    try:
        destination = Destination(args.destination, args.account_ref, args.project_id)
        if args.command == "init":
            result = destination.initialize()
        elif args.command in ("reader-preview", "read"):
            try:
                result = _reader_command(destination, args.command == "reader-preview")
            except (ValueError, TypeError, OSError, KeyError, RuntimeError, sqlite3.Error):
                raise TransferError("reader_unavailable") from None
        elif args.command.startswith("rollback"):
            result = destination.rollback(args.change_id, getattr(args, "approval_digest", None))
        elif args.command.startswith("finish"):
            result = destination.finish(
                args.file,
                args.change_id,
                args.receipt,
                request=args.request,
                approval_digest=getattr(args, "approval_digest", None),
            )
        elif args.command == "copy":
            result = destination.copy(args.file, args.approval_digest)
        elif args.command == "verify":
            result = destination.verify(args.file)
        else:
            result = destination.preview(args.file)
    except (TransferError, ProjectError, OSError, RuntimeError, sqlite3.Error) as exc:
        error = str(exc) if isinstance(exc, TransferError) else "notebook_unavailable_or_changed"
        print(json.dumps({"error": error}), file=sys.stderr)
        return 1
    print(_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
