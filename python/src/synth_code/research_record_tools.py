"""Typed JSON-in / JSON-out tool facade and CLI for the research record (`SYN-6638`, `SYN-6647`).

Enforces strict ``additionalProperties: false`` schemas, fail-closed unknown-field
rejection, secret redaction on every error detail, and stable typed error codes.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .memory.redact import redact
from .research_record import (
    DEFAULT_BRIEF_BYTES,
    DEFAULT_QUERY_BYTES,
    DEFAULT_QUERY_RESULTS,
    BuildProvenance,
    EntryKind,
    EvidenceStatus,
    RecordCitation,
    RecordErrorCode,
    ResearchRecordError,
    ResearchRecordStore,
    check_keys,
    format_advisor_brief,
    loads_strict_json,
    req_slug,
    req_str,
)
from .research_record_links import contradiction_tags
from .result_walkthrough import (
    WalkthroughInput,
    compile_walkthrough,
    file_walkthrough,
    read_walkthrough,
    render_walkthrough_markdown,
)
from .terminal_output import print_text

__all__ = ["RECORD_TOOL_SCHEMAS", "RecordToolName", "ToolContext", "ToolErrorCode", "dispatch_record_tool", "main"]

_b = MappingProxyType({"max_cli_args_bytes": 131_072})
_STR, _OPT_STR, _STR_ARR = {"type": "string"}, {"type": ["string", "null"]}, {"type": "array", "items": {"type": "string"}}


class RecordToolName(StrEnum):
    APPEND = "research_record_append"
    QUERY = "research_record_query"
    WITHDRAW = "research_record_withdraw"
    VERIFY_CITATIONS = "research_record_verify_citations"
    SUMMARY = "research_record_summary"
    WALKTHROUGH_COMPILE_AND_FILE = "result_walkthrough_compile_and_file"
    WALKTHROUGH_READ = "result_walkthrough_read"


class ToolErrorCode(StrEnum):
    UNKNOWN_TOOL = "tool_unknown"
    INVALID_ARGUMENTS = "tool_invalid_arguments"


@dataclass(frozen=True, slots=True)
class ToolContext:
    project_id: str
    session_id: str
    author_role: str = "advisor"
    build: BuildProvenance = field(default_factory=BuildProvenance)
    now: datetime | None = None
    artifact_root: Path | None = None

    def __post_init__(self) -> None:
        req_slug(self.project_id, "ctx.project_id")
        req_slug(self.session_id, "ctx.session_id")
        req_slug(self.author_role, "ctx.author_role")


def _obj_schema(props: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": props}
    if required:
        out["required"] = list(required)
    return out


_CITATION_SCHEMA = _obj_schema(
    {"run_id": _STR, "artifact_ref": _STR, "trial_id": _OPT_STR, "revision": _OPT_STR, "artifact_sha256": _OPT_STR, "excerpt_hash": _OPT_STR},
    ("run_id", "artifact_ref"),
)
_BUILD_SCHEMA = _obj_schema({"commit_sha": _OPT_STR, "wheel_sha256": _OPT_STR})
_STMT_SCHEMA = _obj_schema({"text": _STR, "citation_ref_ids": {**_STR_ARR, "minItems": 1}}, ("text", "citation_ref_ids"))
_STMT_ARR = {"type": "array", "items": _STMT_SCHEMA}

RECORD_TOOL_SCHEMAS: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    RecordToolName.APPEND.value: {
        "name": RecordToolName.APPEND.value,
        "description": "Append a cited substantive entry to the durable research record. contradicts names the entry IDs this entry disproves.",
        "input_schema": _obj_schema({
            "kind": {"type": "string", "enum": [k.value for k in EntryKind if k is not EntryKind.WITHDRAWAL]},
            "title": _STR, "claim": _STR, "citations": {"type": "array", "items": _CITATION_SCHEMA, "minItems": 1},
            "tags": _STR_ARR, "entities": _STR_ARR,
            "evidence_status": {"type": ["string", "null"], "enum": [*(s.value for s in EvidenceStatus), None]},
            "supersedes_entry_id": _OPT_STR, "contradicts": _STR_ARR, "idempotency_key": _OPT_STR, "build": _BUILD_SCHEMA,
        }, ("kind", "title", "claim", "citations")),
    },
    RecordToolName.QUERY.value: {
        "name": RecordToolName.QUERY.value,
        "description": "Deterministically query research record entries across sessions within a byte budget.",
        "input_schema": _obj_schema({
            "session_id": _OPT_STR, "exclude_session_id": _OPT_STR, "all_projects": {"type": "boolean"},
            "kinds": {"type": "array", "items": {"type": "string", "enum": [k.value for k in EntryKind]}},
            "tags": _STR_ARR, "entities": _STR_ARR, "run_ids": _STR_ARR, "text_query": _STR,
            "include_withdrawn": {"type": "boolean"}, "include_superseded": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1},
            "max_bytes": {"type": "integer", "minimum": 1}, "include_brief": {"type": "boolean"},
            "brief_max_bytes": {"type": "integer", "minimum": 1},
        }),
    },
    RecordToolName.WITHDRAW.value: {
        "name": RecordToolName.WITHDRAW.value,
        "description": "Append a non-destructive withdrawal tombstone referencing an existing entry.",
        "input_schema": _obj_schema({
            "entry_id": _STR, "reason": _STR, "citations": {"type": "array", "items": _CITATION_SCHEMA},
            "idempotency_key": _OPT_STR, "build": _BUILD_SCHEMA,
        }, ("entry_id", "reason")),
    },
    RecordToolName.VERIFY_CITATIONS.value: {
        "name": RecordToolName.VERIFY_CITATIONS.value,
        "description": "Verify cited entry IDs exist, match digests, remain active, match build provenance, and match pinned artifact hashes.",
        "input_schema": _obj_schema({
            "cited_entry_ids": _STR_ARR,
            "expected_digests": {"type": ["object", "null"], "additionalProperties": _STR},
            "current_build": _BUILD_SCHEMA,
        }, ("cited_entry_ids",)),
    },
    RecordToolName.SUMMARY.value: {
        "name": RecordToolName.SUMMARY.value,
        "description": "Summarize counts, sessions, and log digest for the research record.",
        "input_schema": _obj_schema({"all_projects": {"type": "boolean"}}),
    },
    RecordToolName.WALKTHROUGH_COMPILE_AND_FILE.value: {
        "name": RecordToolName.WALKTHROUGH_COMPILE_AND_FILE.value,
        "description": "Validate, compile, render, and idempotently file a finished-result walk-through.",
        "input_schema": _obj_schema({
            "walkthrough": _obj_schema({
                "run_id": _STR, "title": _STR, "run_summary": _STMT_SCHEMA,
                "metrics": {"type": "array", "minItems": 1, "items": {"type": "object"}}, "key_artifacts": {"type": "array", "minItems": 1, "items": {"type": "object"}},
                "anomalies_or_failures": _STMT_ARR, "anomalies_none_ref_ids": _STR_ARR,
                "ruled_out": _STMT_ARR, "open_questions": _STMT_ARR, "open_questions_none_ref_ids": _STR_ARR,
                "recommended_next_action": _STMT_SCHEMA,
                "evidence_status": {"type": "string", "enum": [s.value for s in EvidenceStatus]},
                "build": _BUILD_SCHEMA, "cost_usd_micros": {"type": ["integer", "null"], "minimum": 0},
                "socratic_check": {"type": ["object", "null"]}, "source_brief_id": _OPT_STR,
                "source_brief_proof_sha256": _OPT_STR, "tags": _STR_ARR, "entities": _STR_ARR,
            }, ("run_id", "title", "run_summary", "metrics", "key_artifacts", "anomalies_or_failures", "open_questions", "recommended_next_action")),
            "supersedes_entry_id": _OPT_STR, "idempotency_key": _OPT_STR, "include_markdown": {"type": "boolean"},
        }, ("walkthrough",)),
    },
    RecordToolName.WALKTHROUGH_READ.value: {
        "name": RecordToolName.WALKTHROUGH_READ.value,
        "description": "Reopen a persisted structured result walk-through by entry ID, digest, or document reference with SHA-256 verification.",
        "input_schema": _obj_schema({
            "entry_id": _OPT_STR, "walkthrough_digest_sha256": _OPT_STR, "document_ref": _OPT_STR,
            "all_projects": {"type": "boolean"}, "include_markdown": {"type": "boolean"},
        }),
    },
})

_KEYS = {name: frozenset(spec["input_schema"]["properties"]) for name, spec in RECORD_TOOL_SCHEMAS.items()}
_REQ = {name: frozenset(spec["input_schema"].get("required", ())) for name, spec in RECORD_TOOL_SCHEMAS.items()}


def _check_tool_args(tool: RecordToolName, args: Mapping[str, Any]) -> Mapping[str, Any]:
    return check_keys(args, _KEYS[tool.value], tool.value, optional=_KEYS[tool.value] - _REQ[tool.value])


def _req_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"expected_bool:{name}")
    return value


def _req_list(value: Any, name: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, f"expected_list:{name}")
    return value


def _resolve_build(raw: Any, default: BuildProvenance) -> BuildProvenance:
    return default if raw is None else BuildProvenance.from_payload(raw)


def _handle_append(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.APPEND, args)
    try:
        kind = EntryKind(m["kind"])
        ev = None if m.get("evidence_status") is None else EvidenceStatus(m["evidence_status"])
    except ValueError as exc:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, str(exc)) from exc
    cites = tuple(RecordCitation.from_payload(c) for c in _req_list(m["citations"], "citations"))
    tags = contradiction_tags(
        store, ctx.project_id, _req_list(m.get("tags", ()), "tags"), _req_list(m.get("contradicts", ()), "contradicts")
    )
    return store.append_entry(
        project_id=ctx.project_id, session_id=ctx.session_id, kind=kind, author_role=ctx.author_role,
        title=m["title"], claim=m["claim"], citations=cites, tags=tags,
        entities=_req_list(m.get("entities", ()), "entities"), build=_resolve_build(m.get("build"), ctx.build),
        evidence_status=ev, supersedes_entry_id=m.get("supersedes_entry_id"),
        idempotency_key=m.get("idempotency_key"), now=ctx.now,
    ).to_dict()


def _handle_query(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.QUERY, args)
    all_projects = _req_bool(m.get("all_projects", False), "all_projects")
    include_withdrawn = _req_bool(m.get("include_withdrawn", False), "include_withdrawn")
    include_superseded = _req_bool(m.get("include_superseded", False), "include_superseded")
    include_brief = _req_bool(m.get("include_brief", False), "include_brief")
    try:
        kinds = tuple(EntryKind(k) for k in _req_list(m.get("kinds", ()), "kinds"))
    except ValueError as exc:
        raise ResearchRecordError(RecordErrorCode.SCHEMA_INVALID, str(exc)) from exc
    result = store.query_record(
        project_id=None if all_projects else ctx.project_id, session_id=m.get("session_id"),
        exclude_session_id=m.get("exclude_session_id"), kinds=kinds,
        tags=_req_list(m.get("tags", ()), "tags"), entities=_req_list(m.get("entities", ()), "entities"),
        run_ids=_req_list(m.get("run_ids", ()), "run_ids"), text_query=m.get("text_query", ""),
        include_withdrawn=include_withdrawn, include_superseded=include_superseded,
        limit=m.get("limit", DEFAULT_QUERY_RESULTS), max_bytes=m.get("max_bytes", DEFAULT_QUERY_BYTES),
    )
    payload = result.to_dict()
    if include_brief:
        payload["advisor_brief"] = format_advisor_brief(
            result.matches, max_bytes=m.get("brief_max_bytes", DEFAULT_BRIEF_BYTES),
            withdrawn_count=result.withdrawn_count, superseded_count=result.superseded_count,
            record_revision=result.record_revision, log_sha256=result.log_sha256,
        )
    return payload


def _handle_withdraw(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.WITHDRAW, args)
    cites = tuple(RecordCitation.from_payload(c) for c in _req_list(m.get("citations", ()), "citations"))
    return store.withdraw_entry(
        m["entry_id"], m["reason"], ctx.session_id, author_role=ctx.author_role, citations=cites,
        build=_resolve_build(m.get("build"), ctx.build), idempotency_key=m.get("idempotency_key"), now=ctx.now,
    ).to_dict()


def _handle_verify(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.VERIFY_CITATIONS, args)
    expected = m.get("expected_digests")
    if expected is not None and not isinstance(expected, Mapping):
        raise ResearchRecordError(RecordErrorCode.INVALID_CITATION, "expected_digests_must_be_object")
    return store.verify_citations(
        _req_list(m["cited_entry_ids"], "cited_entry_ids"),
        expected_digests=expected, current_build=_resolve_build(m.get("current_build"), ctx.build),
        artifact_root=ctx.artifact_root,
    ).to_dict()


def _handle_summary(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.SUMMARY, args)
    return store.summarize(project_id=None if _req_bool(m.get("all_projects", False), "all_projects") else ctx.project_id).to_dict()


def _handle_walkthrough(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.WALKTHROUGH_COMPILE_AND_FILE, args)
    include_md = _req_bool(m.get("include_markdown", True), "include_markdown")
    raw_wt = m["walkthrough"]
    if isinstance(raw_wt, Mapping) and "build" not in raw_wt:
        raw_wt = {**raw_wt, "build": ctx.build.to_dict()}
    compiled = compile_walkthrough(WalkthroughInput.from_payload(raw_wt))
    receipt = file_walkthrough(
        store, compiled, ctx.session_id, ctx.project_id, ctx.author_role,
        supersedes_entry_id=m.get("supersedes_entry_id"), idempotency_key=m.get("idempotency_key"), now=ctx.now,
    )
    out: dict[str, Any] = {
        "walkthrough": compiled.to_dict(),
        "document_ref": receipt.entry.walkthrough_document_ref,
        "receipt": receipt.to_dict(),
    }
    if include_md:
        out["markdown"] = render_walkthrough_markdown(compiled)
    return out


def _handle_walkthrough_read(store: ResearchRecordStore, args: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    m = _check_tool_args(RecordToolName.WALKTHROUGH_READ, args)
    all_projects = _req_bool(m.get("all_projects", False), "all_projects")
    include_md = _req_bool(m.get("include_markdown", False), "include_markdown")
    loaded = read_walkthrough(
        store, entry_id=m.get("entry_id"), walkthrough_digest_sha256=m.get("walkthrough_digest_sha256"),
        document_ref=m.get("document_ref"), project_id=None if all_projects else ctx.project_id,
    )
    out = loaded.to_dict()
    if include_md:
        out["markdown"] = render_walkthrough_markdown(loaded.walkthrough)
    return out


_HANDLERS = MappingProxyType({
    RecordToolName.APPEND: _handle_append, RecordToolName.QUERY: _handle_query,
    RecordToolName.WITHDRAW: _handle_withdraw, RecordToolName.VERIFY_CITATIONS: _handle_verify,
    RecordToolName.SUMMARY: _handle_summary, RecordToolName.WALKTHROUGH_COMPILE_AND_FILE: _handle_walkthrough,
    RecordToolName.WALKTHROUGH_READ: _handle_walkthrough_read,
})


def _error_envelope(tool_name: str, code: str, detail: str) -> dict[str, Any]:
    safe_tool, _ = redact(tool_name)
    safe_detail, _ = redact(detail)
    return {"ok": False, "tool": safe_tool, "error": {"code": code, "detail": safe_detail}}


def dispatch_record_tool(store: ResearchRecordStore, tool_name: str, arguments: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Dispatch a research-record tool call with strict schema checks and redacted typed errors."""
    try:
        name = RecordToolName(tool_name)
    except ValueError:
        return _error_envelope("unknown", ToolErrorCode.UNKNOWN_TOOL.value, "unknown_tool")
    if not isinstance(arguments, Mapping):
        return _error_envelope(name.value, ToolErrorCode.INVALID_ARGUMENTS.value, "arguments_must_be_object")
    try:
        return {"ok": True, "tool": name.value, "result": _HANDLERS[name](store, arguments, ctx)}
    except ResearchRecordError as exc:
        return _error_envelope(name.value, exc.code.value, exc.detail)


def _parse_cli_args(raw: str | None) -> Any:
    if raw is None:
        return {}
    text = sys.stdin.read(_b["max_cli_args_bytes"] + 1) if raw == "-" else raw
    req_str(text, "args_json", max_len=_b["max_cli_args_bytes"], allow_newlines=True)
    return loads_strict_json(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m synth_code.research_record_tools")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("schemas", help="Print JSON schemas for all research-record tools.")
    call_p = sub.add_parser("call", help="Dispatch one research-record tool call.")
    for flag in ("--store", "--tool", "--project", "--session"):
        call_p.add_argument(flag, required=True)
    call_p.add_argument("--role", default="advisor")
    call_p.add_argument("--commit-sha", default=None)
    call_p.add_argument("--wheel-sha256", default=None)
    call_p.add_argument("--workspace", default=None)
    call_p.add_argument("--args-json", default=None)
    brief_p = sub.add_parser("brief", help="Render a deterministic Advisor prompt brief.")
    brief_p.add_argument("--store", required=True)
    brief_p.add_argument("--project", default=None)
    brief_p.add_argument("--tag", action="append", default=[])
    brief_p.add_argument("--run-id", action="append", default=[])
    brief_p.add_argument("--query", default="")
    brief_p.add_argument("--limit", type=int, default=DEFAULT_QUERY_RESULTS)
    brief_p.add_argument("--max-bytes", type=int, default=DEFAULT_BRIEF_BYTES)
    ns = parser.parse_args(argv)
    if ns.command == "schemas":
        print(json.dumps({k: dict(v) for k, v in RECORD_TOOL_SCHEMAS.items()}, indent=2, sort_keys=True))
        return 0
    store = ResearchRecordStore(Path(ns.store))
    if ns.command == "brief":
        try:
            qr = store.query_record(project_id=ns.project, tags=ns.tag, run_ids=ns.run_id, text_query=ns.query, limit=ns.limit)
            print_text(format_advisor_brief(
                qr.matches, max_bytes=ns.max_bytes, withdrawn_count=qr.withdrawn_count,
                superseded_count=qr.superseded_count, record_revision=qr.record_revision, log_sha256=qr.log_sha256,
            ), end="")
        except ResearchRecordError as exc:
            print(json.dumps(_error_envelope("brief", exc.code.value, exc.detail), sort_keys=True))
            return 1
        return 0
    try:
        artifact_root = Path(ns.workspace) if ns.workspace is not None else Path.cwd()
        ctx = ToolContext(ns.project, ns.session, ns.role, BuildProvenance(ns.commit_sha, ns.wheel_sha256), artifact_root=artifact_root)
        payload = _parse_cli_args(ns.args_json)
    except ResearchRecordError as exc:
        print(json.dumps(_error_envelope(ns.tool, exc.code.value, exc.detail), sort_keys=True))
        return 1
    reply = dispatch_record_tool(store, ns.tool, payload, ctx)
    print(json.dumps(reply, sort_keys=True))
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
