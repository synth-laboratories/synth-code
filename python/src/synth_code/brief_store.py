"""Content-addressed persistence bridge for ``InsightBrief`` (SYN-6551).

Matches ``synth_glyph.brief`` and ``synth_glyph.verify``
(``synth.glyph-insight-brief.v1``, ``SPEC-studio.md`` §10) 1:1 while remaining
import-safe when bundled ``synth-glyph==0.0.2`` and keeping zero static import
coupling to feature-gated ``memory`` / ``artifactory`` modules.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_glyph.privacy import PrivacyError, require_shareable

from . import visuals_registry as _vr
from .view_intent import ViewIntentRefused, validate_relative_path

__all__ = [
    "ALLOWED_EVIDENCE_TABLES", "HANDOFF_PACKET_BYTES_MAX", "HANDOFF_PACKET_SCHEMA",
    "INSIGHT_BRIEF_SCHEMA", "VERIFY_REPORT_SCHEMA", "Audience", "AuthorKind",
    "BriefErrorCode", "BriefStore", "BriefStoreError", "EvidenceKind",
    "MemoryBriefEnvelope", "ParsedBrief", "StoredBriefReceipt", "VerifyHookResult",
    "canonical_json_bytes", "compute_brief_proof_sha256", "to_artifactory_publication",
    "to_handoff_packet", "to_memory_research_entry", "validate_and_parse_brief",
]

_b = MappingProxyType({
    "min_claims": 1, "max_claims": 5, "max_sources": 64, "max_ev_refs": 32,
    "summary_max": 2_048, "title_max": 256, "sql_max": 8_192, "slug_max": 128,
    "path_max": 512, "unit_max": 64, "ver_max": 64, "axis_max": 32, "panel_max": 64,
    "replay_max": 512, "brief_bytes_max": 16_777_216, "handoff_max": 4_096,
    "links_max": 64, "shard_chars": 2, "short_chars": 12, "drive_len": 2,
    "file_mode": 0o600, "dir_mode": 0o700, "world_w": 0o002,
    "ascii_min": 32, "ascii_del": 127,
})

INSIGHT_BRIEF_SCHEMA = "synth.glyph-insight-brief.v1"
VERIFY_REPORT_SCHEMA = "synth.glyph-verify-report.v1"
HANDOFF_PACKET_SCHEMA = "synth.glyph-handoff-packet.v1"
HANDOFF_PACKET_BYTES_MAX: int = _b["handoff_max"]
_STORED_RECEIPT_SCHEMA = "synth.glyph-stored-brief-receipt.v1"

ALLOWED_EVIDENCE_TABLES: frozenset[str] = frozenset({
    "runs", "states", "attempts", "judgments", "measurements",
    "series_points", "milestones", "artifact_refs",
})
_VALID_VALUE_KINDS = frozenset({"measured", "unavailable", "count", "blob"})
_VALID_FINALITIES = frozenset({"sealed", "provisional", "amended"})
_VALID_CLAIM_FINALITIES = frozenset({"sealed", "provisional"})

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_MEMORY_ID_UNSAFE_RE = re.compile(r"[^a-z0-9_.-]+")

_AUTHOR_KEYS = frozenset({"kind", "identity"})
_COVERAGE_KEYS = frozenset({"planned", "ended", "judged", "unavailable"})
_SOURCE_KEYS = frozenset({
    "run_id", "source_sha256", "manifest_sha256", "stream_sha256", "engine_sha256",
    "fold_version", "restore_semantics", "model_requested", "model_returned",
    "coverage", "cost_usd_micros", "cost_basis",
})
_CURSOR_KEYS = frozenset({"trial", "attempt_id", "state_id", "step", "x_axis", "panel_id"})
_EVIDENCE_KEYS = frozenset({
    "ref_id", "run_id", "source_sha256", "kind", "table", "event_id", "query_sql",
    "query_result_sha256", "relative_path", "artifact_sha256", "column",
    "value_kind", "value", "units", "tolerance", "unavailable_reason", "finality",
})
_CLAIM_KEYS = frozenset({
    "claim_id", "summary", "query_sql", "query_result_sha256", "pinned_cursor",
    "evidence_refs", "audience", "leaks_ground_truth", "metric_name", "finality",
})
_BRIEF_KEYS = frozenset({
    "schema", "brief_id", "title", "created_at_ns", "author", "audience",
    "sources", "claims", "omitted_claims_count", "omitted_ground_truth_count",
    "replay_command", "proof_sha256",
})
_BRIEF_OPT_KEYS = frozenset({"proof_sha256", "omitted_claims_count", "omitted_ground_truth_count"})

class Audience(StrEnum):
    OPTIMIZER = "optimizer"
    HUMAN = "human"
    AUDIT = "audit"

class AuthorKind(StrEnum):
    AGENT = "agent"
    HUMAN = "human"

class EvidenceKind(StrEnum):
    SQL_QUERY = "sql_query"
    TABLE_ROW = "table_row"
    ARTIFACT_BLOB = "artifact_blob"

class BriefErrorCode(StrEnum):
    INVALID_JSON = "invalid_json"
    DUPLICATE_JSON_KEY = "duplicate_json_key"
    SCHEMA_INVALID = "schema_invalid"
    UNKNOWN_FIELDS = "unknown_fields"
    MISSING_FIELDS = "missing_fields"
    INVALID_SCHEMA = "invalid_schema"
    UNGROUNDED_CLAIM = "ungrounded_claim"
    PROOF_DIGEST_MISMATCH = "proof_digest_mismatch"
    MISSING_PROOF_SHA256 = "missing_proof_sha256"
    PRIVACY_REJECTED = "brief_privacy_rejected"
    AUDIENCE_LEAK = "audience_leak"
    BUDGET_EXCEEDED = "handoff_packet_exceeds_budget"
    SYMLINK_REJECTED = "brief_symlink_rejected"
    PATH_TRAVERSAL = "brief_path_traversal"
    WORLD_WRITABLE = "brief_world_writable"
    FOREIGN_OWNER_UID = "brief_foreign_owner_uid"
    NOT_REGULAR_FILE = "brief_not_regular_file"
    NOT_DIRECTORY = "brief_not_directory"
    TOO_LARGE = "brief_too_large"
    NOT_FOUND = "brief_not_found"
    CORRUPTED = "brief_corrupted"
    READ_ERROR = "brief_read_error"
    SEALED_RUN_DIR_WRITE = "sealed_run_dir_write_forbidden"
    EXTERNAL_VERIFY_FAILED = "external_verify_failed"
    CONFLICT = "brief_id_digest_conflict"

class BriefStoreError(ValueError):
    """Typed fail-closed error for ``InsightBrief`` validation and persistence."""

    def __init__(self, code: BriefErrorCode, detail: str = "") -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code.value}:{detail}" if detail else code.value)

def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Deterministic UTF-8 JSON matching ``synth_glyph.brief.canonical_json_bytes``."""
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError) as exc:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, str(exc)) from exc

def _check_keys(obj: Any, expected: frozenset[str], name: str, *, optional: frozenset[str] = frozenset()) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"expected_object:{name}")
    keys = set(obj.keys())
    if unk := keys - expected:
        raise BriefStoreError(BriefErrorCode.UNKNOWN_FIELDS, f"{name}:{','.join(sorted(unk))}")
    if miss := (expected - optional) - keys:
        raise BriefStoreError(BriefErrorCode.MISSING_FIELDS, f"{name}:{','.join(sorted(miss))}")
    return obj

def _req_str(value: Any, name: str, *, allow_empty: bool = False, max_len: int) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"invalid_str:{name}")
    if len(value) > max_len or "\x1b" in value or "\x00" in value:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"unsafe_or_long_str:{name}")
    return value

def _opt_str(value: Any, name: str, *, max_len: int) -> str | None:
    return None if value is None else _req_str(value, name, max_len=max_len)

def _req_slug(value: Any, name: str) -> str:
    s = _req_str(value, name, max_len=_b["slug_max"])
    if not _SLUG_RE.fullmatch(s):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"invalid_slug:{name}")
    return s

def _req_sha256(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"invalid_sha256:{name}")
    return value

def _opt_sha256(value: Any, name: str) -> str | None:
    return None if value is None else _req_sha256(value, name)

def _req_nonneg_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"invalid_nonneg_int:{name}")
    return value

def _req_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"invalid_finite:{name}")
    out = float(value)
    return 0.0 if out == 0.0 else out

def _validate_rel_artifact_path(rel: str) -> str:
    try:
        return validate_relative_path(rel, "artifact_path")
    except ViewIntentRefused as exc:
        raise BriefStoreError(BriefErrorCode.PATH_TRAVERSAL, exc.detail) from exc

def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise BriefStoreError(BriefErrorCode.DUPLICATE_JSON_KEY, key)
        out[key] = val
    return out

def _normalize_source(raw: Any) -> dict[str, Any]:
    m = _check_keys(raw, _SOURCE_KEYS, "source")
    cov = _check_keys(m["coverage"], _COVERAGE_KEYS, "coverage")
    planned, ended, judged = _req_nonneg_int(cov["planned"], "planned"), _req_nonneg_int(cov["ended"], "ended"), _req_nonneg_int(cov["judged"], "judged")
    if judged > ended:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "coverage_judged_exceeds_ended")
    if not isinstance(cov["unavailable"], Mapping):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_coverage_unavailable")
    unav = {_req_str(k, "unav.k", max_len=_b["slug_max"]): _req_nonneg_int(v, "unav.v") for k, v in sorted(cov["unavailable"].items())}
    cost = m["cost_usd_micros"]
    if cost is not None:
        _req_nonneg_int(cost, "source.cost_usd_micros")
    return {
        "run_id": _req_slug(m["run_id"], "source.run_id"),
        "source_sha256": _req_sha256(m["source_sha256"], "source.source_sha256"),
        "manifest_sha256": _opt_sha256(m["manifest_sha256"], "source.manifest_sha256"),
        "stream_sha256": _opt_sha256(m["stream_sha256"], "source.stream_sha256"),
        "engine_sha256": _opt_sha256(m["engine_sha256"], "source.engine_sha256"),
        "fold_version": _req_str(m["fold_version"], "source.fold_version", max_len=_b["ver_max"]),
        "restore_semantics": _opt_str(m["restore_semantics"], "source.restore_semantics", max_len=_b["ver_max"]),
        "model_requested": _opt_str(m["model_requested"], "source.model_requested", max_len=_b["slug_max"]),
        "model_returned": _opt_str(m["model_returned"], "source.model_returned", max_len=_b["slug_max"]),
        "coverage": {"planned": planned, "ended": ended, "judged": judged, "unavailable": unav},
        "cost_usd_micros": cost,
        "cost_basis": _req_str(m["cost_basis"], "source.cost_basis", max_len=_b["ver_max"]),
    }

def _normalize_evidence(raw: Any) -> dict[str, Any]:
    m = _check_keys(raw, _EVIDENCE_KEYS, "evidence_ref")
    try:
        kind = EvidenceKind(m["kind"])
    except ValueError as exc:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_evidence_kind") from exc
    vk = m["value_kind"]
    if not isinstance(vk, str) or vk not in _VALID_VALUE_KINDS:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_value_kind")
    if _req_finite(m["tolerance"], "evidence.tolerance") < 0.0:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "negative_tolerance")
    fin = m["finality"]
    if fin is not None and (not isinstance(fin, str) or fin not in _VALID_FINALITIES):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_evidence_finality")
    val, unav_reason = m["value"], m["unavailable_reason"]
    if vk == "measured":
        _req_finite(val, "evidence.value")
        if unav_reason is not None:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "measured_has_unavailable_reason")
    elif vk == "count":
        _req_nonneg_int(val, "evidence.value")
    elif vk == "unavailable":
        if val is not None:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "unavailable_has_value")
        _req_str(unav_reason, "evidence.unavailable_reason", max_len=_b["slug_max"])
    elif val is not None:
        _req_nonneg_int(val, "evidence.blob_bytes")
    if kind is EvidenceKind.SQL_QUERY:
        _req_str(m["query_sql"], "evidence.query_sql", max_len=_b["sql_max"])
        _req_sha256(m["query_result_sha256"], "evidence.query_result_sha256")
    elif kind is EvidenceKind.TABLE_ROW:
        tbl = _req_str(m["table"], "evidence.table", max_len=_b["ver_max"])
        if tbl not in ALLOWED_EVIDENCE_TABLES:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"disallowed_table:{tbl}")
        _req_str(m["event_id"], "evidence.event_id", max_len=_b["slug_max"])
    else:
        _validate_rel_artifact_path(_req_str(m["relative_path"], "evidence.relative_path", max_len=_b["path_max"]))
        _req_sha256(m["artifact_sha256"], "evidence.artifact_sha256")
    return {
        **{k: m[k] for k in _EVIDENCE_KEYS},
        "ref_id": _req_slug(m["ref_id"], "evidence.ref_id"),
        "run_id": _req_slug(m["run_id"], "evidence.run_id"),
        "source_sha256": _req_sha256(m["source_sha256"], "evidence.source_sha256"),
        "kind": kind.value,
        "column": _opt_str(m["column"], "evidence.column", max_len=_b["ver_max"]),
        "units": _req_str(m["units"], "evidence.units", allow_empty=True, max_len=_b["unit_max"]),
    }

def _normalize_claim(raw: Any, sources_by_run: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    m = _check_keys(raw, _CLAIM_KEYS, "claim")
    cid = _req_slug(m["claim_id"], "claim.claim_id")
    raw_refs = m["evidence_refs"]
    if not isinstance(raw_refs, list) or not raw_refs:
        raise BriefStoreError(BriefErrorCode.UNGROUNDED_CLAIM, f"{cid}:missing_evidence_refs")
    if len(raw_refs) > _b["max_ev_refs"]:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"too_many_evidence_refs:{cid}")
    refs, seen = [], set()
    for item in raw_refs:
        ev = _normalize_evidence(item)
        if ev["ref_id"] in seen:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"duplicate_ref:{ev['ref_id']}")
        seen.add(ev["ref_id"])
        src = sources_by_run.get(ev["run_id"])
        if src is None or not hmac.compare_digest(ev["source_sha256"], src["source_sha256"]):
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"source_ref_mismatch:{ev['ref_id']}")
        refs.append(ev)
    cur = _check_keys(m["pinned_cursor"], _CURSOR_KEYS, "pinned_cursor", optional=_CURSOR_KEYS)
    if (step := cur.get("step")) is not None:
        _req_nonneg_int(step, "cursor.step")
    try:
        aud = Audience(m["audience"])
    except ValueError as exc:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_claim_audience") from exc
    if type(m["leaks_ground_truth"]) is not bool:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_leaks_ground_truth")
    if not isinstance(m["finality"], str) or m["finality"] not in _VALID_CLAIM_FINALITIES:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_claim_finality")
    return {
        "claim_id": cid,
        "summary": _req_str(m["summary"], "claim.summary", max_len=_b["summary_max"]),
        "query_sql": _req_str(m["query_sql"], "claim.query_sql", max_len=_b["sql_max"]),
        "query_result_sha256": _req_sha256(m["query_result_sha256"], "claim.query_result_sha256"),
        "pinned_cursor": {
            "trial": _opt_str(cur.get("trial"), "cursor.trial", max_len=_b["slug_max"]),
            "attempt_id": _opt_str(cur.get("attempt_id"), "cursor.attempt_id", max_len=_b["slug_max"]),
            "state_id": _opt_str(cur.get("state_id"), "cursor.state_id", max_len=_b["slug_max"]),
            "step": step,
            "x_axis": _opt_str(cur.get("x_axis"), "cursor.x_axis", max_len=_b["axis_max"]),
            "panel_id": _opt_str(cur.get("panel_id"), "cursor.panel_id", max_len=_b["panel_max"]),
        },
        "evidence_refs": refs, "audience": aud.value, "leaks_ground_truth": m["leaks_ground_truth"],
        "metric_name": _opt_str(m["metric_name"], "claim.metric_name", max_len=_b["slug_max"]),
        "finality": m["finality"],
    }

def compute_brief_proof_sha256(unsigned_payload: Mapping[str, Any]) -> str:
    """Compute exact lowercase SHA-256 matching ``InsightBrief.compute_proof_sha256``."""
    body = {k: v for k, v in unsigned_payload.items() if k != "proof_sha256"}
    if not body.get("omitted_claims_count", 0) and not body.get("omitted_ground_truth_count", 0):
        body.pop("omitted_claims_count", None)
        body.pop("omitted_ground_truth_count", None)
    return hashlib.sha256(canonical_json_bytes(body)).hexdigest()

@dataclass(frozen=True, slots=True)
class ParsedBrief:
    brief_id: str
    title: str
    created_at_ns: int
    author_kind: AuthorKind
    author_identity: str
    audience: Audience
    sources: tuple[Mapping[str, Any], ...]
    claims: tuple[Mapping[str, Any], ...]
    omitted_claims_count: int
    omitted_ground_truth_count: int
    replay_command: str
    proof_sha256: str
    content_sha256: str
    canonical_bytes: bytes
    payload: Mapping[str, Any]

@dataclass(frozen=True, slots=True)
class VerifyHookResult:
    ok: bool
    mismatches: tuple[str, ...] = ()

VerifyHook = Callable[[ParsedBrief, bytes], VerifyHookResult | Mapping[str, Any] | Any]

def _decode_brief_input(raw: bytes | str | Mapping[str, Any]) -> Any:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, bytes):
        if len(raw) > _b["brief_bytes_max"]:
            raise BriefStoreError(BriefErrorCode.TOO_LARGE, str(len(raw)))
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BriefStoreError(BriefErrorCode.INVALID_JSON, "invalid_utf8") from exc
    elif isinstance(raw, str):
        if len(raw.encode()) > _b["brief_bytes_max"]:
            raise BriefStoreError(BriefErrorCode.TOO_LARGE, "exceeds_max_bytes")
        text = raw
    else:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "unsupported_brief_input")
    try:
        return json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise BriefStoreError(BriefErrorCode.INVALID_JSON, str(exc)) from exc

def validate_and_parse_brief(
    raw: bytes | str | Mapping[str, Any], *, require_proof_sha256: bool = True,
    expected_audience: Audience | None = None, check_privacy: bool = True,
) -> ParsedBrief:
    """Strictly parse, digest-verify, audience-check, and privacy-gate an ``InsightBrief``."""
    m = _check_keys(_decode_brief_input(raw), _BRIEF_KEYS, "insight_brief", optional=_BRIEF_OPT_KEYS)
    if m["schema"] != INSIGHT_BRIEF_SCHEMA:
        raise BriefStoreError(BriefErrorCode.INVALID_SCHEMA, repr(m["schema"]))
    brief_id = _req_slug(m["brief_id"], "brief_id")
    title = _req_str(m["title"], "title", max_len=_b["title_max"])
    created_at_ns = _req_nonneg_int(m["created_at_ns"], "created_at_ns")
    auth = _check_keys(m["author"], _AUTHOR_KEYS, "author")
    try:
        author_kind, audience = AuthorKind(auth["kind"]), Audience(m["audience"])
    except ValueError as exc:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, str(exc)) from exc
    author_id = _req_str(auth["identity"], "author.identity", max_len=_b["slug_max"])
    raw_sources, raw_claims = m["sources"], m["claims"]
    if not isinstance(raw_sources, list) or not isinstance(raw_claims, list):
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "sources_or_claims_not_list")
    if len(raw_sources) < 1 or len(raw_sources) > _b["max_sources"]:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_sources_count")
    sources, by_run = [], {}
    for item in raw_sources:
        src = _normalize_source(item)
        if src["run_id"] in by_run:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"duplicate_run:{src['run_id']}")
        by_run[src["run_id"]] = src
        sources.append(src)
    if len(raw_claims) < _b["min_claims"] or len(raw_claims) > _b["max_claims"]:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "invalid_claims_count")
    claims, seen_claims = [], set()
    for item in raw_claims:
        cl = _normalize_claim(item, by_run)
        if cl["claim_id"] in seen_claims:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, f"duplicate_claim:{cl['claim_id']}")
        seen_claims.add(cl["claim_id"])
        claims.append(cl)
    omit = _req_nonneg_int(m.get("omitted_claims_count", 0), "omitted_claims_count")
    omit_gt = _req_nonneg_int(m.get("omitted_ground_truth_count", 0), "omitted_ground_truth_count")
    if omit_gt > omit:
        raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "omitted_ground_truth_exceeds_omitted")
    replay = _req_str(m["replay_command"], "replay_command", max_len=_b["replay_max"])
    unsigned: dict[str, Any] = {
        "schema": INSIGHT_BRIEF_SCHEMA, "brief_id": brief_id, "title": title,
        "created_at_ns": created_at_ns, "author": {"kind": author_kind.value, "identity": author_id},
        "audience": audience.value, "sources": sources, "claims": claims, "replay_command": replay,
    }
    if omit or omit_gt:
        unsigned["omitted_claims_count"], unsigned["omitted_ground_truth_count"] = omit, omit_gt
    computed = compute_brief_proof_sha256(unsigned)
    supplied = m.get("proof_sha256")
    if supplied is None:
        if require_proof_sha256:
            raise BriefStoreError(BriefErrorCode.MISSING_PROOF_SHA256, brief_id)
    elif not hmac.compare_digest(_req_sha256(supplied, "proof_sha256"), computed):
        raise BriefStoreError(BriefErrorCode.PROOF_DIGEST_MISMATCH, brief_id)
    if expected_audience is Audience.OPTIMIZER:
        for cl in claims:
            if cl["leaks_ground_truth"] or cl["audience"] != Audience.OPTIMIZER.value:
                raise BriefStoreError(BriefErrorCode.AUDIENCE_LEAK, cl["claim_id"])
    elif expected_audience is Audience.HUMAN:
        for cl in claims:
            if cl["audience"] == Audience.AUDIT.value:
                raise BriefStoreError(BriefErrorCode.AUDIENCE_LEAK, cl["claim_id"])
    signed = {**unsigned, "proof_sha256": computed}
    canonical = canonical_json_bytes(signed)
    if len(canonical) > _b["brief_bytes_max"]:
        raise BriefStoreError(BriefErrorCode.TOO_LARGE, str(len(canonical)))
    if check_privacy:
        try:
            require_shareable(canonical, format="json")
        except PrivacyError as exc:
            raise BriefStoreError(BriefErrorCode.PRIVACY_REJECTED, str(exc.reason)) from exc
    return ParsedBrief(
        brief_id, title, created_at_ns, author_kind, author_id, audience, tuple(sources),
        tuple(claims), omit, omit_gt, replay, computed, hashlib.sha256(canonical).hexdigest(),
        canonical, signed,
    )

def _run_verify_hook(hook: VerifyHook, brief: ParsedBrief) -> None:
    try:
        outcome = hook(brief, brief.canonical_bytes)
    except Exception as exc:
        raise BriefStoreError(BriefErrorCode.EXTERNAL_VERIFY_FAILED, type(exc).__name__) from exc
    if isinstance(outcome, VerifyHookResult):
        ok, mismatches = outcome.ok, outcome.mismatches
    elif isinstance(outcome, Mapping) and type(outcome.get("ok")) is bool:
        raw_mm = outcome.get("mismatches", ())
        ok, mismatches = outcome["ok"], tuple(str(x) for x in raw_mm) if isinstance(raw_mm, (list, tuple)) else ()
    elif hasattr(outcome, "ok") and type(outcome.ok) is bool:
        ok, mismatches = outcome.ok, tuple(str(x) for x in getattr(outcome, "mismatches", ()))
    else:
        raise BriefStoreError(BriefErrorCode.EXTERNAL_VERIFY_FAILED, "malformed_hook_result")
    if not ok:
        raise BriefStoreError(BriefErrorCode.EXTERNAL_VERIFY_FAILED, ",".join(mismatches) if mismatches else "hook_rejected")

_REG_TO_BRIEF: Mapping[_vr.RegistryErrorCode, BriefErrorCode] = {
    _vr.RegistryErrorCode.CONFIG_MISSING: BriefErrorCode.NOT_FOUND,
    _vr.RegistryErrorCode.CONFIG_SYMLINK: BriefErrorCode.SYMLINK_REJECTED,
    _vr.RegistryErrorCode.CONFIG_TRAVERSAL: BriefErrorCode.PATH_TRAVERSAL,
    _vr.RegistryErrorCode.CONFIG_WORLD_WRITABLE: BriefErrorCode.WORLD_WRITABLE,
    _vr.RegistryErrorCode.CONFIG_FOREIGN_UID: BriefErrorCode.FOREIGN_OWNER_UID,
    _vr.RegistryErrorCode.CONFIG_NOT_REGULAR: BriefErrorCode.NOT_REGULAR_FILE,
    _vr.RegistryErrorCode.CONFIG_NOT_DIR: BriefErrorCode.NOT_DIRECTORY,
    _vr.RegistryErrorCode.CONFIG_TOO_LARGE: BriefErrorCode.TOO_LARGE,
    _vr.RegistryErrorCode.CONFIG_READ_ERROR: BriefErrorCode.READ_ERROR,
}

def _check_stat(st: os.stat_result, label: str, *, expect_dir: bool) -> None:
    try:
        _vr._check_stat_security(st, label, expect_dir=expect_dir)
    except _vr.RegistryError as exc:
        raise BriefStoreError(_REG_TO_BRIEF.get(exc.code, BriefErrorCode.READ_ERROR), label) from exc

def _open_sub_dir_nofollow(parent_fd: int, seg: str, *, create: bool) -> int:
    try:
        fd = _vr._open_dir_nofollow(parent_fd, seg, seg)
        if fd is None:
            if not create:
                raise BriefStoreError(BriefErrorCode.NOT_FOUND, seg)
            os.mkdir(seg, mode=_b["dir_mode"], dir_fd=parent_fd)
            fd = _vr._open_dir_nofollow(parent_fd, seg, seg)
            if fd is None:
                raise BriefStoreError(BriefErrorCode.READ_ERROR, seg)
        return fd
    except _vr.RegistryError as exc:
        raise BriefStoreError(_REG_TO_BRIEF.get(exc.code, BriefErrorCode.READ_ERROR), seg) from exc

def _atomic_write_dir_fd(dir_fd: int, filename: str, data: bytes) -> None:
    _vr._atomic_write_dir_fd(dir_fd, filename, data, mode=_b["file_mode"])

def _read_file_dir_fd(dir_fd: int, filename: str, *, max_bytes: int) -> bytes:
    try:
        return _vr._read_fd_file_nofollow(dir_fd, filename, filename, max_bytes=max_bytes)
    except _vr.RegistryError as exc:
        raise BriefStoreError(_REG_TO_BRIEF.get(exc.code, BriefErrorCode.READ_ERROR), filename) from exc

@dataclass(frozen=True, slots=True)
class StoredBriefReceipt:
    brief_id: str
    title: str
    audience: Audience
    proof_sha256: str
    content_sha256: str
    bytes_total: int
    blob_relative_path: str
    stored_at_ns: int
    investigation: str | None = None
    pressure_record_ids: tuple[str, ...] = ()
    tanha_standard_refs: tuple[str, ...] = ()
    deduplicated: bool = False
    schema: str = _STORED_RECEIPT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("deduplicated", None)
        return {**d, "audience": self.audience.value, "pressure_record_ids": list(self.pressure_record_ids), "tanha_standard_refs": list(self.tanha_standard_refs)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, deduplicated: bool = False) -> StoredBriefReceipt:
        if raw.get("schema") != _STORED_RECEIPT_SCHEMA:
            raise BriefStoreError(BriefErrorCode.CORRUPTED, "receipt_schema")
        return cls(
            _req_slug(raw["brief_id"], "brief_id"),
            _req_str(raw["title"], "title", max_len=_b["title_max"]),
            Audience(raw["audience"]), _req_sha256(raw["proof_sha256"], "proof_sha256"),
            _req_sha256(raw["content_sha256"], "content_sha256"),
            _req_nonneg_int(raw["bytes_total"], "bytes_total"),
            _validate_rel_artifact_path(str(raw["blob_relative_path"])),
            _req_nonneg_int(raw["stored_at_ns"], "stored_at_ns"),
            _opt_str(raw.get("investigation"), "investigation", max_len=_b["slug_max"]),
            tuple(raw.get("pressure_record_ids", ())), tuple(raw.get("tanha_standard_refs", ())), deduplicated,
        )

def _assert_store_outside_sealed(root_dir: Path, sealed_run_dirs: Sequence[Path]) -> None:
    real_root = Path(os.path.realpath(root_dir))
    for sealed in sealed_run_dirs:
        rs = Path(os.path.realpath(sealed))
        if real_root == rs or real_root.is_relative_to(rs):
            raise BriefStoreError(BriefErrorCode.SEALED_RUN_DIR_WRITE, root_dir.name)

@contextmanager
def _dir_chain(root_fd: int, *segs: str, create: bool) -> Iterator[int]:
    opened: list[int] = []
    cur = root_fd
    try:
        for seg in segs:
            nxt = _open_sub_dir_nofollow(cur, seg, create=create)
            opened.append(nxt)
            cur = nxt
        yield cur
    finally:
        for fd in reversed(opened):
            os.close(fd)

class BriefStore:
    """Content-addressed, atomic, ``O_NOFOLLOW`` store for verified ``InsightBrief``s."""

    def __init__(self, root_dir: Path, *, sealed_run_dirs: Sequence[Path] = ()) -> None:
        self.root_dir = Path(root_dir)
        self._sealed_run_dirs = tuple(Path(p) for p in sealed_run_dirs)
        _assert_store_outside_sealed(self.root_dir, self._sealed_run_dirs)

    @contextmanager
    def _root_fd(self, *, create: bool) -> Iterator[int]:
        _assert_store_outside_sealed(self.root_dir, self._sealed_run_dirs)
        if create and not self.root_dir.exists() and not self.root_dir.is_symlink():
            self.root_dir.mkdir(parents=True, mode=_b["dir_mode"], exist_ok=True)
        try:
            st_l = os.lstat(self.root_dir)
        except FileNotFoundError as exc:
            raise BriefStoreError(BriefErrorCode.NOT_FOUND, self.root_dir.name) from exc
        if stat.S_ISLNK(st_l.st_mode):
            raise BriefStoreError(BriefErrorCode.SYMLINK_REJECTED, self.root_dir.name)
        fd = os.open(self.root_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            _check_stat(os.fstat(fd), self.root_dir.name, expect_dir=True)
            yield fd
        finally:
            os.close(fd)

    def put(
        self, raw: bytes | str | Mapping[str, Any], *, investigation: str | None = None,
        pressure_record_ids: Sequence[str] = (), tanha_standard_refs: Sequence[str] = (),
        verify_hook: VerifyHook | None = None, expected_audience: Audience | None = None,
        require_proof_sha256: bool = True, now_ns: int | None = None,
    ) -> StoredBriefReceipt:
        brief = validate_and_parse_brief(raw, require_proof_sha256=require_proof_sha256, expected_audience=expected_audience, check_privacy=True)
        if verify_hook is not None:
            _run_verify_hook(verify_hook, brief)
        if investigation is not None:
            _req_slug(investigation, "investigation")
        if len(pressure_record_ids) > _b["links_max"] or len(tanha_standard_refs) > _b["links_max"]:
            raise BriefStoreError(BriefErrorCode.SCHEMA_INVALID, "too_many_linked_refs")
        p_refs = tuple(_req_slug(r, "pressure_record_id") for r in pressure_record_ids)
        t_refs = tuple(_req_str(r, "tanha_standard_ref", max_len=_b["path_max"]) for r in tanha_standard_refs)
        ts = time.time_ns() if now_ns is None else _req_nonneg_int(now_ns, "now_ns")
        shard_len = _b["shard_chars"]
        shard, blob_name = brief.proof_sha256[:shard_len], f"{brief.proof_sha256}.json"
        blob_rel = f"blobs/{shard}/{blob_name}"
        with self._root_fd(create=True) as root_fd:
            with _dir_chain(root_fd, "blobs", shard, create=True) as shard_fd:
                dedup = False
                try:
                    existing = _read_file_dir_fd(shard_fd, blob_name, max_bytes=_b["brief_bytes_max"])
                except BriefStoreError as exc:
                    if exc.code is not BriefErrorCode.NOT_FOUND:
                        raise
                    _atomic_write_dir_fd(shard_fd, blob_name, brief.canonical_bytes)
                else:
                    if not hmac.compare_digest(existing, brief.canonical_bytes):
                        raise BriefStoreError(BriefErrorCode.CORRUPTED, blob_rel)
                    dedup = True
            with _dir_chain(root_fd, "index", create=True) as idx_fd:
                idx_name = f"{brief.brief_id}.json"
                try:
                    prior_raw = _read_file_dir_fd(idx_fd, idx_name, max_bytes=_b["brief_bytes_max"])
                except BriefStoreError as exc:
                    if exc.code is not BriefErrorCode.NOT_FOUND:
                        raise
                else:
                    prior = StoredBriefReceipt.from_dict(json.loads(prior_raw.decode("utf-8")))
                    if not hmac.compare_digest(prior.proof_sha256, brief.proof_sha256):
                        raise BriefStoreError(BriefErrorCode.CONFLICT, brief.brief_id)
                    return StoredBriefReceipt.from_dict(prior.to_dict(), deduplicated=True)
                receipt = StoredBriefReceipt(
                    brief.brief_id, brief.title, brief.audience, brief.proof_sha256,
                    brief.content_sha256, len(brief.canonical_bytes), blob_rel, ts,
                    investigation, p_refs, t_refs, dedup,
                )
                _atomic_write_dir_fd(idx_fd, idx_name, canonical_json_bytes(receipt.to_dict()))
                return receipt

    def get_by_proof(self, proof_sha256: str) -> ParsedBrief:
        _req_sha256(proof_sha256, "proof_sha256")
        shard_len = _b["shard_chars"]
        with self._root_fd(create=False) as root_fd, _dir_chain(root_fd, "blobs", proof_sha256[:shard_len], create=False) as shard_fd:
            raw = _read_file_dir_fd(shard_fd, f"{proof_sha256}.json", max_bytes=_b["brief_bytes_max"])
        brief = validate_and_parse_brief(raw, require_proof_sha256=True, check_privacy=True)
        if not hmac.compare_digest(brief.proof_sha256, proof_sha256):
            raise BriefStoreError(BriefErrorCode.CORRUPTED, proof_sha256)
        return brief

    def get_by_id(self, brief_id: str) -> tuple[StoredBriefReceipt, ParsedBrief]:
        _req_slug(brief_id, "brief_id")
        with self._root_fd(create=False) as root_fd, _dir_chain(root_fd, "index", create=False) as idx_fd:
            raw = _read_file_dir_fd(idx_fd, f"{brief_id}.json", max_bytes=_b["brief_bytes_max"])
        try:
            receipt = StoredBriefReceipt.from_dict(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, ValueError) as exc:
            raise BriefStoreError(BriefErrorCode.CORRUPTED, brief_id) from exc
        brief = self.get_by_proof(receipt.proof_sha256)
        if not hmac.compare_digest(brief.content_sha256, receipt.content_sha256):
            raise BriefStoreError(BriefErrorCode.CORRUPTED, brief_id)
        return receipt, brief

    def list_receipts(self) -> tuple[StoredBriefReceipt, ...]:
        try:
            with self._root_fd(create=False) as root_fd, _dir_chain(root_fd, "index", create=False) as idx_fd:
                out = [
                    StoredBriefReceipt.from_dict(json.loads(_read_file_dir_fd(idx_fd, name, max_bytes=_b["brief_bytes_max"]).decode("utf-8")))
                    for name in sorted(os.listdir(idx_fd)) if name.endswith(".json")
                ]
        except BriefStoreError as exc:
            if exc.code is BriefErrorCode.NOT_FOUND:
                return ()
            raise
        out.sort(key=lambda r: (r.stored_at_ns, r.brief_id))
        return tuple(out)

@dataclass(frozen=True, slots=True)
class MemoryBriefEnvelope:
    store: str
    folder: str
    entry_id: str
    kind: str
    title: str
    tags: tuple[str, ...]
    body: str
    markdown: str
    log_section: str
    links: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

def _memory_entry_id(brief_id: str) -> str:
    cleaned = _MEMORY_ID_UNSAFE_RE.sub("-", brief_id.lower()).strip(".-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    return f"brief-{cleaned or 'entry'}"

def to_memory_research_entry(
    receipt: StoredBriefReceipt, brief: ParsedBrief, *, investigation: str,
    pressure_record_ids: Sequence[str] = (), tanha_standard_refs: Sequence[str] = (),
) -> MemoryBriefEnvelope:
    """Map a stored ``InsightBrief`` to a Memory v0.1 ``research`` entry + log section."""
    _req_slug(investigation, "investigation")
    p_ids = tuple(pressure_record_ids) if pressure_record_ids else receipt.pressure_record_ids
    t_refs = tuple(tanha_standard_refs) if tanha_standard_refs else receipt.tanha_standard_refs
    entry_id, single_title = _memory_entry_id(brief.brief_id), brief.title.replace("\n", " ").strip()
    tags = ("insight-brief", f"audience-{brief.audience.value}")
    lines = [
        f"- Schema: `{INSIGHT_BRIEF_SCHEMA}`", f"- Brief ID: `{brief.brief_id}`",
        f"- Proof SHA-256: `{brief.proof_sha256}`", f"- Content SHA-256: `{brief.content_sha256}`",
        f"- Stored Blob: `{receipt.blob_relative_path}`", f"- Replay: `{brief.replay_command}`",
        "", "## Sources", "",
    ]
    for src in brief.sources:
        cov = src["coverage"]
        cost_label = "unavailable" if src["cost_usd_micros"] is None else f"{src['cost_usd_micros']} usd_micros"
        lines.append(f"- `{src['run_id']}`: judged {cov['judged']}/{cov['ended']}/{cov['planned']}, cost={cost_label} ({src['cost_basis']}), source_sha256=`{src['source_sha256']}`")
    lines.extend(["", "## Claims", ""])
    lines.extend(f"- `{cl['claim_id']}` ({cl['finality']}): {cl['summary']} [query_result_sha256=`{cl['query_result_sha256']}`]" for cl in brief.claims)
    if p_ids:
        lines.extend(["", "## Pressure Links", "", *(f"- `{pid}`" for pid in p_ids)])
    if t_refs:
        lines.extend(["", "## Tanha Standards", "", *(f"- `{ref}`" for ref in t_refs)])
    body = "\n".join(lines)
    markdown = "\n".join(["---", f"id: {entry_id}", "kind: insight-brief", f"title: {single_title}", f"tags: [{', '.join(tags)}]", "---", body, ""])
    short = _b["short_chars"]
    log_section = f"Recorded InsightBrief `{brief.brief_id}` ({single_title}) — proof `{brief.proof_sha256[:short]}`, claims={len(brief.claims)}, sources={len(brief.sources)}, entry=`research/{investigation}/{entry_id}.md`."
    return MemoryBriefEnvelope("research", investigation, entry_id, "insight-brief", single_title, tags, body, markdown, log_section, {"pressure": p_ids, "tanha": t_refs})

def to_artifactory_publication(receipt: StoredBriefReceipt, brief: ParsedBrief, *, notebook: str, artifact: str, revision: str, cursor: int, parent: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build an Artifactory ``artifacts.publication`` envelope matching ``PublicationRecord``."""
    for nm, val in (("notebook", notebook), ("artifact", artifact), ("revision", revision)):
        _req_str(val, nm, max_len=_b["slug_max"])
    _req_nonneg_int(cursor, "cursor")
    norm_parent: dict[str, Any] | None = None
    if parent is not None:
        p = _check_keys(parent, frozenset({"seq", "revision", "sha256"}), "parent")
        norm_parent = {"seq": _req_nonneg_int(p["seq"], "parent.seq"), "revision": _req_str(p["revision"], "parent.revision", max_len=_b["slug_max"]), "sha256": _req_sha256(p["sha256"], "parent.sha256")}
    rec = {"notebook": notebook, "artifact": artifact, "revision": revision, "sha256": receipt.content_sha256, "cursor": cursor, "parent": norm_parent}
    return {"kind": "artifacts.publication", "brief_id": brief.brief_id, "proof_sha256": receipt.proof_sha256, "blob_relative_path": receipt.blob_relative_path, "record": rec, "summary_json": json.dumps(rec, sort_keys=True)}

def to_handoff_packet(brief: ParsedBrief, *, audience: Audience | None = None, max_bytes: int = HANDOFF_PACKET_BYTES_MAX) -> bytes:
    """Compile a minimal-token ``<= 4 KiB`` Handoff Packet matching ``brief_render.py``."""
    if type(max_bytes) is not int or max_bytes < 1 or max_bytes > HANDOFF_PACKET_BYTES_MAX:
        raise BriefStoreError(BriefErrorCode.BUDGET_EXCEEDED, repr(max_bytes))
    target, short = brief.audience if audience is None else audience, _b["short_chars"]
    visible = [cl for cl in brief.claims if target is Audience.AUDIT or (target is Audience.HUMAN and cl["audience"] in (Audience.OPTIMIZER.value, Audience.HUMAN.value)) or (target is Audience.OPTIMIZER and not cl["leaks_ground_truth"] and cl["audience"] == Audience.OPTIMIZER.value)]
    raw = canonical_json_bytes({
        "schema": HANDOFF_PACKET_SCHEMA, "brief_id": brief.brief_id, "title": brief.title,
        "audience": target.value, "proof_sha256": brief.proof_sha256,
        "omitted_claims": brief.omitted_claims_count + (len(brief.claims) - len(visible)),
        "sources": [{"run_id": s["run_id"], "sha12": s["source_sha256"][:short], "restore": s["restore_semantics"], "cov": [s["coverage"]["judged"], s["coverage"]["ended"], s["coverage"]["planned"]], "unav": dict(sorted(s["coverage"]["unavailable"].items())), "cost_usd_micros": s["cost_usd_micros"], "cost_basis": s["cost_basis"]} for s in brief.sources],
        "claims": [{"id": c["claim_id"], "finality": c["finality"], "summary": c["summary"], "qsha12": c["query_result_sha256"][:short], "cursor": {k: v for k, v in c["pinned_cursor"].items() if v is not None}, "refs": [{"id": r["ref_id"], "run": r["run_id"], "kind": r["value_kind"], "val": r["value"], "u": r["units"]} for r in c["evidence_refs"]]} for c in visible],
        "replay": brief.replay_command,
    })
    if len(raw) > max_bytes:
        raise BriefStoreError(BriefErrorCode.BUDGET_EXCEEDED, f"{len(raw)}>{max_bytes}")
    try:
        return require_shareable(raw, format="json")
    except PrivacyError as exc:
        raise BriefStoreError(BriefErrorCode.PRIVACY_REJECTED, str(exc.reason)) from exc
