"""Offline-safe Studio RPC dispatcher for Notebook -> Index & Swarms bridges.

Exposes strictly local, fail-closed preview, citation-pin, durable-receipt, and
reattach RPCs under the ``bridges`` Studio domain. Remote dispatch and ambient
network traffic are intentionally excluded from this gateway.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from . import notebook_index_bridge as index_bridge
from . import notebook_swarms_bridge as swarms_bridge
from .notebook_bridge_security import (
    VALID_INVESTIGATION_STATUSES as _VALID_STATUSES,
)
from .notebook_bridge_security import contains_host_home_path
from .notebook_index_custody import PinReader
from .notebook_index_parts import read_part
from .notebook_index_pins import view_pin, view_pins
from .notebook_project import NotebookProject
from .notebook_workspace import CodeFolder

__all__ = ("BRIDGES_ACTIONS", "BridgesRpcError", "handle")

BRIDGES_ACTIONS: frozenset[str] = frozenset(
    {
        "index_query_preview",
        "index_pin",
        "index_citations",
        "swarms_brief_preview",
        "swarms_attach",
        "swarms_reattach",
        "swarms_list",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


class BridgesRpcError(ValueError):
    """Typed refusal for malformed or unsupported ``bridges/*`` RPC calls."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _check_keys(params: Mapping[str, Any], allowed: frozenset[str]) -> None:
    if not isinstance(params, Mapping) or set(params) - allowed:
        raise BridgesRpcError("invalid_params")


def _require_bool(value: Any, *, field: str) -> bool:
    if type(value) is not bool:
        raise BridgesRpcError(f"invalid_{field}")
    return value


def _require_int(value: Any, *, field: str) -> int:
    if type(value) is not int:
        raise BridgesRpcError(f"invalid_{field}")
    return value


def _require_optional_str(value: Any, *, allow_empty: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BridgesRpcError("invalid_params")
    cleaned = value.strip()
    if not cleaned and not allow_empty:
        raise BridgesRpcError("invalid_params")
    return cleaned or None


def _receipt_refusal(detail: str) -> swarms_bridge.SwarmsBridgeError:
    return swarms_bridge.SwarmsBridgeError(
        swarms_bridge.SwarmsBridgeRefusalCode.RECEIPT_INVALID, detail
    )


def _coerce_brief_mapping(raw: Any) -> swarms_bridge.InvestigationBrief:
    """Validate and reconstruct an ``InvestigationBrief`` passed via JSON RPC."""
    if not isinstance(raw, Mapping):
        raise _receipt_refusal("brief must be an object")
    if raw.get("schema") != swarms_bridge.INVESTIGATION_BRIEF_SCHEMA:
        raise _receipt_refusal("brief schema mismatch")
    if raw.get("authority_class") != swarms_bridge.AUTHORITY_CLASS_CUSTOMER_COMMISSION:
        raise _receipt_refusal("brief authority_class mismatch")
    brief_id = str(raw.get("brief_id") or "").strip()
    brief_digest = str(raw.get("brief_digest_sha256") or "").strip()
    project_id = str(raw.get("project_id") or "").strip()
    project_revision = str(raw.get("project_revision") or "").strip()
    question_block_id = str(raw.get("question_block_id") or "").strip()
    question_text = str(raw.get("question_text") or "").strip()
    question_digest = str(raw.get("question_digest_sha256") or "").strip()
    created_at = str(raw.get("created_at") or "").strip()
    if (
        not _SAFE_ID_RE.fullmatch(brief_id)
        or not _SHA256_RE.fullmatch(brief_digest)
        or not project_id
        or not project_revision
        or not question_block_id
        or not _SHA256_RE.fullmatch(question_digest)
        or not created_at
    ):
        raise _receipt_refusal("brief missing required provenance fields")
    swarms_bridge._reject_host_home_path("brief.question_block_id", question_block_id)
    swarms_bridge._reject_host_home_path("brief.question_text", question_text)
    try:
        audience = swarms_bridge.InvestigationAudience(
            str(raw.get("output_audience") or "").strip().lower()
        )
    except ValueError as exc:
        raise _receipt_refusal("brief output_audience invalid") from exc
    try:
        budget_str = swarms_bridge._normalize_budget_usd(raw.get("budget_cap_usd"))
    except swarms_bridge.SwarmsBridgeError as exc:
        raise _receipt_refusal("brief budget_cap_usd invalid") from exc

    raw_stop = raw.get("stop_criteria")
    if not isinstance(raw_stop, Mapping):
        raise _receipt_refusal("brief stop_criteria missing")
    if raw.get("reuse_prohibited") is False:
        raise _receipt_refusal("brief reuse_prohibited must be true")
    max_wall = raw_stop.get("max_wall_seconds", swarms_bridge.DEFAULT_MAX_WALL_SECONDS)
    max_branches = raw_stop.get("max_branches", swarms_bridge.DEFAULT_MAX_BRANCHES)
    stop_conclusive = raw_stop.get("stop_on_conclusive_evidence", True)
    if (
        type(max_wall) is not int
        or not (60 <= max_wall <= 86400)
        or type(max_branches) is not int
        or not (1 <= max_branches <= 16)
        or type(stop_conclusive) is not bool
    ):
        raise _receipt_refusal("brief stop_criteria invalid")
    criteria = swarms_bridge.StopCriteria(
        max_budget_usd=budget_str,
        max_wall_seconds=max_wall,
        max_branches=max_branches,
        stop_on_conclusive_evidence=stop_conclusive,
    )

    raw_attachments = raw.get("attachments", ())
    if not isinstance(raw_attachments, list):
        raise _receipt_refusal("brief attachments must be a list")
    if len(raw_attachments) > swarms_bridge.MAX_ATTACHMENTS:
        raise _receipt_refusal(f"brief attachments exceed maximum ({swarms_bridge.MAX_ATTACHMENTS})")
    attachments: list[swarms_bridge.ApprovedAttachment] = []
    seen_rel: set[str] = set()
    for item in raw_attachments:
        if not isinstance(item, Mapping):
            raise _receipt_refusal("brief attachment entry must be an object")
        rel = str(item.get("relative_path") or "").strip()
        sha = str(item.get("sha256") or "").strip()
        length = item.get("byte_length")
        if (
            not rel
            or "\\" in rel
            or "\x00" in rel
            or contains_host_home_path(rel)
            or not _SHA256_RE.fullmatch(sha)
            or type(length) is not int
            or not (0 <= length <= swarms_bridge.MAX_ATTACHMENT_BYTES)
        ):
            raise _receipt_refusal("brief attachment metadata invalid")
        posix = PurePosixPath(rel)
        parts = posix.parts
        if (
            posix.is_absolute()
            or not parts
            or any(part in {".", "..", ""} for part in parts)
            or parts[0] in swarms_bridge._RESERVED_TOP_DIRS
        ):
            raise _receipt_refusal(f"brief attachment path refused: {rel!r}")
        normalized_rel = posix.as_posix()
        if normalized_rel != rel or normalized_rel in seen_rel:
            raise _receipt_refusal("brief attachment path non-canonical or duplicate")
        seen_rel.add(normalized_rel)
        attachments.append(
            swarms_bridge.ApprovedAttachment(
                relative_path=normalized_rel, sha256=sha, byte_length=length
            )
        )

    attachments.sort(key=lambda entry: entry.relative_path)
    if question_text and hashlib.sha256(question_text.encode("utf-8")).hexdigest() != question_digest:
        raise _receipt_refusal("brief question_digest_sha256 mismatch")
    canonical_core = json.dumps(
        {
            "schema": swarms_bridge.INVESTIGATION_BRIEF_SCHEMA,
            "authority_class": swarms_bridge.AUTHORITY_CLASS_CUSTOMER_COMMISSION,
            "output_audience": audience.value,
            "reuse_prohibited": True,
            "project_id": project_id,
            "project_revision": project_revision,
            "question_block_id": question_block_id,
            "question_digest_sha256": question_digest,
            "budget_cap_usd": budget_str,
            "stop_criteria": criteria.to_dict(),
            "attachments": [att.to_dict() for att in attachments],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    expected_digest = hashlib.sha256(canonical_core).hexdigest()
    if expected_digest != brief_digest or brief_id != f"brf-{expected_digest[:24]}":
        raise _receipt_refusal("brief_digest_sha256 verification failed")

    return swarms_bridge.InvestigationBrief(
        schema=swarms_bridge.INVESTIGATION_BRIEF_SCHEMA,
        brief_id=brief_id,
        brief_digest_sha256=brief_digest,
        authority_class=swarms_bridge.AUTHORITY_CLASS_CUSTOMER_COMMISSION,
        output_audience=audience,
        reuse_prohibited=True,
        project_id=project_id,
        project_revision=project_revision,
        question_block_id=question_block_id,
        question_text=question_text,
        question_digest_sha256=question_digest,
        budget_cap_usd=budget_str,
        currency="USD",
        stop_criteria=criteria,
        attachments=tuple(attachments),
        created_at=created_at,
        notebook_uploaded=False,
        offline_inspectable=True,
    )


def _index_query_preview(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(
        params,
        frozenset(
            {
                "selection_block_ids",
                "parts",
                "audience_scope",
                "max_selection_bytes",
                "collections",
                "limit",
                "endpoint_configured",
                "offline",
            }
        ),
    )
    # Whole notes by id, or the chosen part of each. Not both: one of them would be ignored.
    if ("parts" in params) == ("selection_block_ids" in params):
        raise index_bridge.IndexBridgeError(
            index_bridge.IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED,
            "give either selection_block_ids, a non-empty list of block IDs, or parts",
        )
    chosen = params.get("parts", params.get("selection_block_ids"))
    if not isinstance(chosen, list):
        raise index_bridge.IndexBridgeError(
            index_bridge.IndexBridgeRefusalCode.WHOLE_NOTEBOOK_REFUSED, "the selection must be a non-empty list"
        )
    collections = params.get("collections", ())
    if not isinstance(collections, (list, tuple)):
        raise BridgesRpcError("invalid_params")
    query = index_bridge.build_scoped_index_query(
        project,
        [read_part(item) for item in chosen] if "parts" in params else chosen,
        params.get("audience_scope", "private"),
        params.get("max_selection_bytes", index_bridge.DEFAULT_MAX_SELECTION_BYTES),
        collections=collections,
        limit=_require_int(params.get("limit", index_bridge.DEFAULT_QUERY_LIMIT), field="limit"),
        endpoint_configured=_require_bool(
            params.get("endpoint_configured", True), field="endpoint_configured"
        ),
        offline=_require_bool(params.get("offline", False), field="offline"),
    )
    return {**query.to_dict(), "preview_only": True, "network": False}


def _index_pin(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(params, frozenset({"citation", "anchor_block_id"}))
    pinned = index_bridge.pin_index_citation_to_notebook(
        project,
        params.get("citation"),  # type: ignore[arg-type]
        anchor_block_id=_require_optional_str(params.get("anchor_block_id"), allow_empty=True),
    )
    return {"citation": view_pin(pinned, None).to_dict(), "network": False}


def _index_citations(
    project: NotebookProject, params: Mapping[str, Any], index_account: PinReader
) -> dict[str, Any]:
    _check_keys(params, frozenset({"anchor_block_id"}))
    anchor_block_id = _require_optional_str(params.get("anchor_block_id"))
    snapshot = project.read()
    citations = view_pins(project, index_account)
    if anchor_block_id is not None:
        citations = tuple(c for c in citations if c.anchor_block_id == anchor_block_id)
    return {
        "schema": index_bridge.INDEX_CITATION_SCHEMA,
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "citations": [item.to_dict() for item in citations],
        "count": len(citations),
        "network": False,
    }


def _swarms_brief_preview(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(
        params,
        frozenset(
            {
                "question_block_id",
                "selected_attachment_paths",
                "budget_cap_usd",
                "audience",
                "max_wall_seconds",
                "max_branches",
                "stop_on_conclusive_evidence",
            }
        ),
    )
    attachments = params.get("selected_attachment_paths", [])
    if not isinstance(attachments, list):
        raise swarms_bridge.SwarmsBridgeError(
            swarms_bridge.SwarmsBridgeRefusalCode.UNAPPROVED_ATTACHMENT_REFUSED,
            "selected_attachment_paths must be a list of project-relative paths",
        )
    brief = swarms_bridge.prepare_investigation_brief(
        project,
        params.get("question_block_id"),  # type: ignore[arg-type]
        attachments,
        params.get("budget_cap_usd", "5.00"),
        params.get("audience", "private"),
        max_wall_seconds=params.get("max_wall_seconds", swarms_bridge.DEFAULT_MAX_WALL_SECONDS),
        max_branches=params.get("max_branches", swarms_bridge.DEFAULT_MAX_BRANCHES),
        stop_on_conclusive_evidence=_require_bool(
            params.get("stop_on_conclusive_evidence", True),
            field="stop_on_conclusive_evidence",
        ),
    )
    return {**brief.to_dict(), "preview_only": True, "network": False}


def _swarms_attach(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(
        params,
        frozenset({"investigation_id", "run_ids", "branch_summary", "brief", "status", "audience"}),
    )
    run_ids = params.get("run_ids")
    if not isinstance(run_ids, list):
        raise _receipt_refusal("run_ids must be a non-empty list")
    branch_summary = params.get("branch_summary", [])
    if not isinstance(branch_summary, list):
        raise _receipt_refusal("branch_summary must be a list")
    raw_brief = params.get("brief")
    brief = None if raw_brief is None else _coerce_brief_mapping(raw_brief)
    receipt = swarms_bridge.attach_investigation_receipt(
        project,
        params.get("investigation_id"),  # type: ignore[arg-type]
        run_ids,
        branch_summary,
        brief=brief,
        status=params.get("status", "running"),
        audience=params.get("audience", "private"),
    )
    return {"receipt": receipt.to_dict(), "network": False}


def _swarms_reattach(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(params, frozenset({"investigation_id", "live_status", "offline"}))
    live_status = params.get("live_status")
    if live_status is not None and not isinstance(live_status, Mapping):
        raise BridgesRpcError("invalid_params")
    payload = swarms_bridge.reattach_status_payload(
        project,
        params.get("investigation_id"),  # type: ignore[arg-type]
        live_status=live_status,
        offline=_require_bool(params.get("offline", False), field="offline"),
    )
    return {**payload, "network": False}


def _swarms_list(project: NotebookProject, params: Mapping[str, Any]) -> dict[str, Any]:
    _check_keys(params, frozenset({"status"}))
    status_filter = _require_optional_str(params.get("status"))
    if status_filter is not None:
        status_filter = status_filter.lower()
        if status_filter not in _VALID_STATUSES:
            raise BridgesRpcError("invalid_status")
    snapshot = project.read()
    receipts = swarms_bridge.list_investigation_receipts(project)
    if status_filter is not None:
        receipts = tuple(item for item in receipts if item.status == status_filter)
    return {
        "schema": swarms_bridge.INVESTIGATION_RECEIPTS_SCHEMA,
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "investigations": [item.to_dict() for item in receipts],
        "count": len(receipts),
        "network": False,
    }


_HANDLERS = {
    "index_query_preview": _index_query_preview,
    "index_pin": _index_pin,
    "swarms_brief_preview": _swarms_brief_preview,
    "swarms_attach": _swarms_attach,
    "swarms_reattach": _swarms_reattach,
    "swarms_list": _swarms_list,
}


def handle(
    project: NotebookProject | CodeFolder,
    owner: Path,
    action: str,
    params: dict[str, Any],
    *,
    index_account: PinReader = None,
) -> dict[str, Any]:
    """Dispatch one offline-safe ``bridges/*`` Studio RPC. ``index_account`` is who reads the pins."""
    del owner  # Ledger persistence is scoped privately under project.notebook_root/.synth-evidence.
    if not isinstance(params, dict):
        raise BridgesRpcError("invalid_params")
    notebook = project.notes if isinstance(project, CodeFolder) else project
    if action == "index_citations":
        return _index_citations(notebook, params, index_account)
    handler = _HANDLERS.get(action)
    if handler is None:
        raise BridgesRpcError("unsupported_action")
    return handler(notebook, params)
