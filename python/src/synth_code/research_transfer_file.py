"""Validate an explicitly selected, private, inert research portfolio. See SUB-1953."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from .credential_files import USUAL_HOMES, credential_file
from .limits_python import LIMITS as PY_LIMITS
from .notebook_bridge_security import contains_host_home_path
from .notebook_project import _canonical_json_bytes, _loads_strict_json
from .redact import spans

__all__ = ("FACTS", "SCHEMA", "SCHEMA_V2", "TransferError", "digest", "identifier", "read_selection")

# V1 remains byte-compatible for existing selections and grants. Only V2 records limitations.
SCHEMA = "synth.research-transfer.v1"
SCHEMA_V2 = "synth.research-transfer.v2"
_MAX_SOURCE = PY_LIMITS.research_transfer_bytes
_MAX_WORKFLOWS = PY_LIMITS.research_transfer_workflows
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")
_HASH = re.compile(r"[a-f0-9]{64}")
_STATES = {"waiting", "running", "scheduled", "blocked", "paused", "queued", "finished", "failed", "idle", "cancelled"}
_LISTS = {
    "pins",
    "groups",
    "permissions",
    "holds",
    "assumptions",
    "notes",
    "contrary_evidence",
    "decisions",
    "negative_results",
}
_STRINGS = {"owner", "investigation", "question", "result", "next_decision", "worktree", "source_ref", "revision"}
_WORKFLOW = (
    _LISTS
    | _STRINGS
    | {"thread", "state", "jobs", "source_transcript_retained", "evidence", "trigger_ref", "receipt_ref"}
)
FACTS = tuple(
    sorted((_LISTS | {"question", "revision", "result", "jobs", "next_decision", "worktree"}) - {"negative_results"})
)


class TransferError(ValueError):
    """Safe public error codes never contain supplied notes or locations."""


def digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _text(value: Any, maximum: int = 4096) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or "\0" in value
        or any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    ):
        raise TransferError("invalid_transfer_text")
    if spans(value) or contains_host_home_path(value, env={}):
        raise TransferError("private_locator_or_credential")
    return value


def identifier(value: Any) -> str:
    if not _ID.fullmatch(_text(value, 128)):
        raise TransferError("invalid_reference")
    return value


def _fields(value: Any, required: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != required:
        raise TransferError("invalid_transfer_fields")
    return value


def _array(value: Any, maximum: int = 128) -> list:
    if not isinstance(value, list) or len(value) > maximum:
        raise TransferError("invalid_transfer_array")
    return value


def _optional_ref(value: Any) -> None:
    if value is not None:
        _text(value, 512)


def _state(value: Any) -> None:
    if not isinstance(value, str) or value not in _STATES:
        raise TransferError("unknown_source_state")


def _job(row: dict) -> None:
    _fields(row, {"id", "owner", "request", "budget", "result", "state"})
    identifier(row["id"])
    _state(row["state"])
    for key in ("owner", "request", "budget"):
        _text(row[key], 512)
    _optional_ref(row["result"])


def _evidence(row: dict, *, schema: str) -> None:
    _fields(row, {"reference", "revision", "locator", "sha256", "relation", "reason", "author"})
    for value in row.values():
        _text(value, 1024)
    if not _HASH.fullmatch(row["sha256"]) or row["relation"] not in {
        "supporting",
        "contrary",
        "inconclusive",
        "failed",
        "withdrawn" if schema == SCHEMA else "neutral",
    }:
        raise TransferError("invalid_evidence_reference")


def _workflow(row: dict, *, schema: str | None = None) -> None:
    if schema is None:
        # Recovered records already passed the stored page schema and digest comparison.
        schema = SCHEMA_V2 if "limitations" in row else SCHEMA
    _fields(row, _WORKFLOW | {"limitations"} if schema == SCHEMA_V2 else _WORKFLOW)
    if schema == SCHEMA_V2:
        if not _array(row["limitations"]) or not _array(row["evidence"]):
            raise TransferError("cited_limitations_required")
        for limitation in row["limitations"]:
            _text(limitation)
    thread = _text(row["thread"], 36)
    if str(UUID(thread)) != thread or row["source_transcript_retained"] is not True:
        raise TransferError("source_custody_unconfirmed")
    _state(row["state"])
    for field in _STRINGS:
        _text(row[field], 512 if field == "investigation" else 4096)
    if row["worktree"].startswith(("/", "~")) or "\\" in row["worktree"] or ".." in row["worktree"].split("/"):
        raise TransferError("worktree_requires_logical_reference")
    for field in _LISTS:
        for value in _array(row[field]):
            _text(value)
    for field in ("trigger_ref", "receipt_ref"):
        _optional_ref(row[field])
    jobs = [identifier(key) for key in _array(row["jobs"])]
    if len(set(jobs)) != len(jobs):
        raise TransferError("duplicate_job_reference")
    for evidence in _array(row["evidence"]):
        _evidence(evidence, schema=schema)


def _validate(doc: dict, account_ref: str, project_id: str) -> None:
    _fields(doc, {"schema", "account_ref", "project_id", "captured_at", "workflows", "jobs"})
    if (
        doc["schema"] not in (SCHEMA, SCHEMA_V2)
        or doc["account_ref"] != identifier(account_ref)
        or doc["project_id"] != identifier(project_id)
    ):
        raise TransferError("transfer_binding_mismatch")
    captured = _text(doc["captured_at"], 64)
    if not captured.endswith("Z") or datetime.fromisoformat(captured).tzinfo is None:
        raise TransferError("expected_utc_capture")
    jobs = set()
    for job in _array(doc["jobs"], _MAX_WORKFLOWS):
        _job(job)
        if job["id"] in jobs:
            raise TransferError("duplicate_job_identity")
        jobs.add(job["id"])
    threads = set()
    used = set()
    for row in _array(doc["workflows"], _MAX_WORKFLOWS):
        _workflow(row, schema=doc["schema"])
        if row["thread"] in threads:
            raise TransferError("duplicate_workflow")
        threads.add(row["thread"])
        used.update(row["jobs"])
    if not threads or used != jobs:
        raise TransferError("incomplete_transfer_selection")


def _read(path: Path) -> bytes:
    if (
        not path.is_absolute()
        or path.suffix != ".json"
        or credential_file(str(path), USUAL_HOMES)
        or path.name.casefold() in {"auth.json", "credentials.json", "secrets.json"}
        or path.resolve(strict=True) != path
    ):
        raise TransferError("select_private_json_file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise TransferError("select_private_json_file")
        raw = stream.read(_MAX_SOURCE + 1)
        after = os.fstat(stream.fileno())
        if len(raw) > _MAX_SOURCE or len(raw) != info.st_size or info.st_ctime_ns != after.st_ctime_ns:
            raise TransferError("source_too_large_or_changing")
    return raw


def read_selection(path: Path, account_ref: str, project_id: str) -> tuple[dict, str]:
    """No discovery, attachment resolution, provider session or credential access."""
    try:
        raw = _read(path)
        doc = _loads_strict_json(raw.decode("utf-8"))
        _validate(doc, account_ref, project_id)
        _canonical_json_bytes(doc).decode("utf-8")
    except TransferError:
        raise
    except (ValueError, TypeError, RecursionError, OSError, OverflowError, RuntimeError):
        raise TransferError("invalid_or_unavailable_source") from None
    return doc, hashlib.sha256(raw).hexdigest()


def _matches_local_job(request: dict, result: dict, job: dict) -> bool:
    """Check a retained local request and success receipt without resolving their paths or arguments."""
    return (
        set(request) == {"schema", "runner", "operation", "workspace", "run", "timeout_seconds", "arguments"}
        and request["schema"] == "synth-code.research-job.v1"
        and type(request["timeout_seconds"]) is int
        and request["timeout_seconds"] > 0
        and isinstance(request["arguments"], list)
        and bool(request["arguments"])
        and all(isinstance(arg, str) for arg in request["arguments"])
        and all(isinstance(request[k], str) and request[k] for k in ("operation", "workspace", "run"))
        and request.get("runner") == "local"
        and digest(request) == job["request"]
        and digest([request["run"], request["workspace"], request["operation"]]) == job["id"]
        and digest({"runner": request["runner"], "timeout_seconds": request["timeout_seconds"]}) == job["budget"]
        and set(result)
        == {"backend", "job", "exit_code", "state", "cleanup", "output", "settled_at_ns", "harbor_result"}
        and result["harbor_result"] is None
        and type(result["settled_at_ns"]) is int
        and result["settled_at_ns"] > 0
        and isinstance(result["output"], dict)
        and isinstance(result["output"].get("sha256"), str)
        and _HASH.fullmatch(result["output"]["sha256"]) is not None
        and type(result["output"].get("bytes")) is int
        and result["output"]["bytes"] >= 0
        and type(result["output"].get("truncated")) is bool
        and result["job"] == job["id"]
        and result["backend"]["job_id"] == job["id"]
        and result.get("state") == "succeeded"
        and type(result.get("exit_code")) is int
        and result["exit_code"] == 0
        and result.get("cleanup") == "child_reaped"
    )


def completion_evidence(job: dict, receipt: Path, request: Path | None) -> dict:
    """Only explicitly selected private files. External receipts name the exact job, request and budget."""
    try:
        raw = _read(receipt)
        result = _loads_strict_json(raw.decode())
        request_bytes = _read(request) if request is not None else None
        if not isinstance(result, dict) or hashlib.sha256(raw).hexdigest() != job["result"]:
            raise TransferError("result_receipt_mismatch")
        if request_bytes is None:
            matches = result == {key: job[key] for key in ("id", "request", "budget", "owner", "state")}
        else:
            submitted = _loads_strict_json(request_bytes.decode())
            matches = isinstance(submitted, dict) and _matches_local_job(submitted, result, job)
        if not matches:
            raise TransferError("completion_evidence_mismatch")
    except TransferError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OSError, OverflowError, RuntimeError):
        raise TransferError("invalid_completion_evidence") from None
    return {
        "receipt_location_sha256": digest(str(receipt)),
        "result_sha256": job["result"],
        "request_location_sha256": digest(str(request)) if request is not None else None,
        "request_file_sha256": hashlib.sha256(request_bytes).hexdigest() if request_bytes is not None else None,
    }


def check_completion(old: dict, new: dict, pending: dict, finished: dict) -> None:
    """A completion can change the outcome, never the question, ownership or earlier unrelated evidence."""
    _job(pending)
    _job(finished)
    _workflow(old)
    _workflow(new)
    if (
        pending["state"] not in {"queued", "running", "waiting"}
        or pending["result"] is not None
        or finished != {**pending, "state": "finished", "result": finished["result"]}
        or not _HASH.fullmatch(finished["result"] or "")
    ):
        raise TransferError("job_not_matching_pending")
    mutable = {"state", "revision", "result", "evidence", "receipt_ref"}
    if (
        old.keys() != new.keys()
        or old["state"] not in {"queued", "running", "waiting"}
        or old["receipt_ref"] is not None
        or old["jobs"] != [pending["id"]]
        or new["state"] != "finished"
        or new["receipt_ref"] != finished["result"]
        or new["revision"] == old["revision"]
        or any(new[key] != old[key] for key in old.keys() - mutable)
    ):
        raise TransferError("workflow_not_matching_pending")

    # Retain every unrelated citation, in order. A pending request marker can become its terminal receipt.
    prior = old["evidence"]
    current = new["evidence"]
    upgraded = [item for item in current if item["sha256"] == finished["result"]]
    relations = {"supporting", "contrary", "inconclusive"}
    if "limitations" in old:
        relations.add("failed")
    if len(upgraded) != 1 or upgraded[0]["relation"] not in relations:
        raise TransferError("completion_citation_required")
    retained = [item for item in current if item != upgraded[0]]
    outstanding = [
        item for item in prior if item["sha256"] == pending["request"] and item["relation"] == "inconclusive"
    ]
    if retained != prior and (len(outstanding) != 1 or retained != [item for item in prior if item != outstanding[0]]):
        raise TransferError("unrelated_citation_changed")
