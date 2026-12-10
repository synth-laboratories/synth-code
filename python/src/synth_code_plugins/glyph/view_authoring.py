"""Shipped Visualizer view-authoring dispatcher and ViewIntent custody envelopes (SYN-6504, SYN-6551).

Composes ``recipe_host``, ``visuals_registry``, ``brief_store``, and ``view_intent`` fail-closed:
every candidate ``synth.glyph-recipe.v1`` view is validated, previewed read-only, and checked
through ``verify_authored_view`` BEFORE any brief is written, visual entry is registered, or
host mount snapshot is mutated. Remains import-safe on ``synth-glyph`` 0.0.1, 0.0.2, and 0.0.3.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from synth_code.brief_store import (
    INSIGHT_BRIEF_SCHEMA,
    Audience,
    AuthorKind,
    BriefStore,
    BriefStoreError,
    EvidenceKind,
    compute_brief_proof_sha256,
)
from synth_code.view_intent import (
    VIEW_INTENT_RECEIVED_KIND,
    VIEW_INTENT_RESOLVED_KIND,
    CustodyReceipt,
    ViewIntent,
    ViewIntentRefused,
)
from synth_code.visuals_registry import (
    RegistryError,
    RegistryErrorCode,
    VisualEntry,
    VisualKind,
    VisualsRegistry,
    VisualStatus,
    compute_render_receipt_sha256,
    validate_panel_id,
)

from .recipe_host import (
    DEFAULT_SURFACES,
    DEFAULT_WIDTHS,
    AuthoredViewVerificationReport,
    BlindReaderClaim,
    HostPreviewReceipt,
    RecipeHost,
    RecipeHostError,
    validate_recipe_v1,
    verify_authored_view,
)

__all__ = [
    "AUTHOR_GLYPH_VIEW_TOOL_SCHEMA",
    "AuthorViewReceipt",
    "ViewAuthoringError",
    "author_glyph_view",
    "build_view_intent_custody_record",
    "build_view_intent_custody_resolution",
    "dispatch_author_glyph_view",
    "to_tool_call_arguments",
]

_MAX_BRIEF_CLAIMS = 5
_CLAIM_REQ_KEYS = frozenset({"record_key", "source_ref", "field_values"})
_CLAIM_ALL_KEYS = _CLAIM_REQ_KEYS | frozenset({"notes"})
_DISPATCH_KEYS = frozenset(
    {
        "question",
        "recipe",
        "recording",
        "blind_reader_claims",
        "view_id",
        "source_id",
        "author",
        "audience",
        "evidence_mode",
        "cursor",
        "widths",
        "surfaces",
        "require_unclipped",
        "reason",
        "origin_conversation_id",
        "expected_recipe_sha256",
    }
)
_DISPATCH_REQ_KEYS = frozenset({"question", "recipe", "recording", "blind_reader_claims"})

AUTHOR_GLYPH_VIEW_TOOL_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["question", "recipe", "recording", "blind_reader_claims"],
    "properties": {
        "question": {"type": "string", "minLength": 1, "maxLength": 512},
        "recipe": {
            "type": "object",
            "description": "synth.glyph-recipe.v1 Recipe with validated and rendered mark_kind",
        },
        "recording": {"type": ["object", "string"]},
        "blind_reader_claims": {"type": "array", "minItems": 1},
        "view_id": {"type": "string", "minLength": 1, "maxLength": 64},
        "source_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "author": {"type": "string", "minLength": 1, "maxLength": 64},
        "audience": {"type": "string", "enum": [a.value for a in Audience]},
        "evidence_mode": {
            "type": "string",
            "enum": ["deterministic_replay", "live_beam_qualification"],
        },
        "cursor": {"type": "integer", "minimum": 0},
        "widths": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 20, "maximum": 512}},
        "surfaces": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": list(DEFAULT_SURFACES)}},
        "require_unclipped": {"type": "boolean"},
        "reason": {"type": "string", "maxLength": 512},
        "origin_conversation_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "expected_recipe_sha256": {"type": "string", "minLength": 64, "maxLength": 64},
    },
}


class ViewAuthoringError(ValueError):
    """Typed fail-closed refusal raised when authoring a Glyph research view fails."""

    def __init__(self, code: str, detail: str, *, failed_codes: Sequence[str] = ()) -> None:
        self.code = code
        self.detail = detail
        self.failed_codes = tuple(failed_codes) if failed_codes else (code,)
        super().__init__(f"{code}: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "verification_passed": False,
            "error": self.code,
            "code": self.code,
            "detail": self.detail,
            "failed_codes": list(self.failed_codes),
        }


@dataclass(frozen=True, slots=True)
class AuthorViewReceipt:
    """Typed receipt returned only after a candidate view passes verification and persists."""

    view_id: str
    recipe_id: str
    recipe_digest: str
    verification_passed: bool
    verification_report_sha256: str
    render_receipt_sha256: str
    brief_ref: Mapping[str, Any]
    panel_spec: Mapping[str, Any]
    revision: int
    recipe: Mapping[str, Any]
    widths_checked: tuple[int, ...]
    surfaces_checked: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "view_id": self.view_id,
            "recipe_id": self.recipe_id,
            "recipe_digest": self.recipe_digest,
            "verification_passed": self.verification_passed,
            "verification_report_sha256": self.verification_report_sha256,
            "render_receipt_sha256": self.render_receipt_sha256,
            "brief_ref": dict(self.brief_ref),
            "panel_spec": dict(self.panel_spec),
            "revision": self.revision,
        }


def _canonical_sha256(obj: Mapping[str, Any]) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_claims(raw_claims: Sequence[BlindReaderClaim | Mapping[str, Any]]) -> tuple[BlindReaderClaim, ...]:
    if not isinstance(raw_claims, Sequence) or isinstance(raw_claims, (str, bytes)) or not raw_claims:
        raise ViewAuthoringError("missing_blind_reader_claims", "at least one blind reader claim is required")
    parsed: list[BlindReaderClaim] = []
    for idx, item in enumerate(raw_claims):
        if isinstance(item, BlindReaderClaim):
            parsed.append(item)
            continue
        if not isinstance(item, Mapping):
            raise ViewAuthoringError("invalid_blind_reader_claim", f"claim[{idx}] must be an object")
        keys = set(item)
        if (keys - _CLAIM_ALL_KEYS) or (_CLAIM_REQ_KEYS - keys):
            raise ViewAuthoringError("invalid_blind_reader_claim", f"claim[{idx}] has invalid keys")
        rkey, sref, fvals = item["record_key"], item["source_ref"], item["field_values"]
        notes = item.get("notes", "")
        if (
            not isinstance(rkey, str)
            or not isinstance(sref, str)
            or not isinstance(fvals, Mapping)
            or not isinstance(notes, str)
        ):
            raise ViewAuthoringError("invalid_blind_reader_claim", f"claim[{idx}] field types invalid")
        parsed.append(BlindReaderClaim(record_key=rkey, source_ref=sref, field_values=dict(fvals), notes=notes))
    return tuple(parsed)


def _evidence_from_cell(
    *,
    ref_id: str,
    run_id: str,
    source_sha256: str,
    source_ref: str,
    field_name: str,
    cell: Mapping[str, Any],
) -> dict[str, Any]:
    kind = cell["kind"]
    if kind == "measured":
        vkind, value, units, reason = "measured", float(cell["value"]), str(cell.get("unit", "")), None
    elif kind == "unavailable":
        vkind, value, units, reason = "unavailable", None, "", str(cell.get("reason", "missing"))
    else:
        vkind, value, units, reason = "blob", None, "", None
    return {
        "ref_id": ref_id,
        "run_id": run_id,
        "source_sha256": source_sha256,
        "kind": EvidenceKind.TABLE_ROW.value,
        "table": "measurements",
        "event_id": source_ref,
        "query_sql": None,
        "query_result_sha256": None,
        "relative_path": None,
        "artifact_sha256": None,
        "column": field_name,
        "value_kind": vkind,
        "value": value,
        "units": units,
        "tolerance": 0.0,
        "unavailable_reason": reason,
        "finality": "sealed",
    }


def _build_authored_brief(
    *,
    view_id: str,
    run_id: str,
    author: str,
    audience: Audience,
    spec: Mapping[str, Any],
    report: AuthoredViewVerificationReport,
    preview: HostPreviewReceipt,
    claims: Sequence[BlindReaderClaim],
    revision: int,
    created_at_ns: int,
) -> dict[str, Any]:
    rows_by_key = {str(row["key"]): row for row in preview.visible_rows}
    brief_claims: list[dict[str, Any]] = []
    capped = claims[:_MAX_BRIEF_CLAIMS]
    omitted = len(claims) - len(capped)
    query_sql = f"SELECT {','.join(spec['select'])} FROM {'.'.join(spec['source_path'])} /* recipe:{spec['recipe_id']} */"
    for idx, claim in enumerate(capped, 1):
        row = rows_by_key[claim.record_key]
        ev_refs = [
            _evidence_from_cell(
                ref_id=f"ev-{idx}-{fidx}",
                run_id=run_id,
                source_sha256=report.recording_source_sha256,
                source_ref=claim.source_ref,
                field_name=fname,
                cell=row["values"][fname],
            )
            for fidx, fname in enumerate(sorted(claim.field_values), 1)
        ]
        if not ev_refs:
            ev_refs.append(
                {
                    "ref_id": f"ev-{idx}-row",
                    "run_id": run_id,
                    "source_sha256": report.recording_source_sha256,
                    "kind": EvidenceKind.TABLE_ROW.value,
                    "table": "measurements",
                    "event_id": claim.source_ref,
                    "query_sql": None,
                    "query_result_sha256": None,
                    "relative_path": None,
                    "artifact_sha256": None,
                    "column": None,
                    "value_kind": "count",
                    "value": len(preview.visible_rows),
                    "units": "rows",
                    "tolerance": 0.0,
                    "unavailable_reason": None,
                    "finality": "sealed",
                }
            )
        summary = f"Verified {claim.record_key} ({claim.source_ref}) for recipe {spec['recipe_id']}"
        brief_claims.append(
            {
                "claim_id": f"claim-{idx}",
                "summary": summary,
                "query_sql": query_sql,
                "query_result_sha256": preview.receipt_sha256,
                "pinned_cursor": {
                    "trial": None,
                    "attempt_id": None,
                    "state_id": claim.record_key,
                    "step": report.cursor,
                    "x_axis": None,
                    "panel_id": view_id,
                },
                "evidence_refs": ev_refs,
                "audience": audience.value,
                "leaks_ground_truth": False,
                "metric_name": spec["select"][0],
                "finality": "sealed",
            }
        )
    row_count = len(preview.visible_rows)
    total_count = row_count + preview.omitted_rows
    unav = {"omitted_rows": preview.omitted_rows} if preview.omitted_rows else {}
    unsigned: dict[str, Any] = {
        "schema": INSIGHT_BRIEF_SCHEMA,
        "brief_id": f"view-{view_id}-r{revision}",
        "title": f"{spec['title']} ({report.evidence_mode})",
        "created_at_ns": created_at_ns,
        "author": {"kind": AuthorKind.AGENT.value, "identity": author},
        "audience": audience.value,
        "sources": [
            {
                "run_id": run_id,
                "source_sha256": report.recording_source_sha256,
                "manifest_sha256": report.recipe_sha256,
                "stream_sha256": report.report_sha256,
                "engine_sha256": None,
                "fold_version": "recipe-v1",
                "restore_semantics": None,
                "model_requested": None,
                "model_returned": None,
                "coverage": {"planned": total_count, "ended": total_count, "judged": row_count, "unavailable": unav},
                "cost_usd_micros": None,
                "cost_basis": "unavailable_read_only_preview",
            }
        ],
        "claims": brief_claims,
        "replay_command": f"synth-code glyph replay --recipe {spec['recipe_id']} --cursor {report.cursor}",
    }
    if omitted:
        unsigned["omitted_claims_count"] = omitted
        unsigned["omitted_ground_truth_count"] = 0
    return {**unsigned, "proof_sha256": compute_brief_proof_sha256(unsigned)}


def author_glyph_view(
    question: str,
    recipe: Mapping[str, Any],
    recording: Mapping[str, Any] | Path | str,
    blind_reader_claims: Sequence[BlindReaderClaim | Mapping[str, Any]],
    *,
    workspace_id: str,
    run_id: str,
    registry: VisualsRegistry,
    brief_store: BriefStore,
    host: RecipeHost | None = None,
    view_id: str | None = None,
    source_id: str | None = None,
    author: str = "visualizer",
    audience: Audience = Audience.HUMAN,
    evidence_mode: str = "deterministic_replay",
    cursor: int | None = None,
    widths: Sequence[int] = DEFAULT_WIDTHS,
    surfaces: Sequence[str] = DEFAULT_SURFACES,
    require_unclipped: bool = True,
    reason: str = "",
    origin_conversation_id: str | None = None,
    expected_recipe_sha256: str | None = None,
    now_ns: int | None = None,
) -> AuthorViewReceipt:
    """Validate, verify, register, and persist a proof-carrying ``synth.glyph-recipe.v1`` view."""
    active_host = RecipeHost() if host is None else host
    resolved_recording: Mapping[str, Any] | Path = Path(recording) if isinstance(recording, str) else recording
    try:
        spec = validate_recipe_v1(recipe)
    except RecipeHostError as exc:
        raise ViewAuthoringError(exc.code, exc.detail) from exc
    recipe_digest = _canonical_sha256(spec)
    if expected_recipe_sha256 is not None and (
        not isinstance(expected_recipe_sha256, str)
        or not hmac.compare_digest(expected_recipe_sha256, recipe_digest)
    ):
        raise ViewAuthoringError("recipe_digest_mismatch", "recipe SHA-256 differs from expected digest")

    claims = _parse_claims(blind_reader_claims)
    try:
        report = verify_authored_view(
            question,
            spec,
            resolved_recording,
            claims,
            cursor=cursor,
            widths=widths,
            surfaces=surfaces,
            evidence_mode=evidence_mode,
            require_unclipped=require_unclipped,
            revision_history=active_host.revisions(),
        )
    except RecipeHostError as exc:
        raise ViewAuthoringError(exc.code, exc.detail) from exc
    if not report.ok:
        failed = report.failed_codes()
        detail = "; ".join(f"{c.name}={c.code}({c.detail})" for c in report.checks if not c.passed)
        raise ViewAuthoringError(failed[0], detail, failed_codes=failed)

    try:
        preview = active_host.preview(spec, resolved_recording, cursor=report.cursor, widths=widths, surface="synth_code")
    except RecipeHostError as exc:
        raise ViewAuthoringError(exc.code, exc.detail) from exc

    ts = time.time_ns() if now_ns is None else now_ns
    next_rev = active_host.snapshot().revision + 1
    try:
        resolved_view_id = validate_panel_id(spec["recipe_id"] if view_id is None else view_id)
    except RegistryError as exc:
        raise ViewAuthoringError(exc.code.value, exc.detail) from exc
    try:
        registry.get(resolved_view_id)
    except RegistryError as exc:
        if exc.code is not RegistryErrorCode.VISUAL_NOT_FOUND:
            raise ViewAuthoringError(exc.code.value, exc.detail) from exc
    else:
        raise ViewAuthoringError(RegistryErrorCode.VISUAL_ALREADY_EXISTS.value, resolved_view_id)

    resolved_source_id = report.recording_id if source_id is None else source_id
    panel_spec: dict[str, Any] = {
        "view_id": resolved_view_id,
        "source": resolved_source_id,
        "recipe_id": spec["recipe_id"],
        "recipe_sha256": report.recipe_sha256,
        "recording_id": report.recording_id,
        "recording_source_sha256": report.recording_source_sha256,
        "cursor": report.cursor,
        "title": spec["title"],
        "presentation": spec["presentation"],
        "mark_kind": spec["mark_kind"],
        "source_fields": list(spec["select"]),
        "evidence_targets": list(preview.evidence_targets),
        "widths": list(report.widths_checked),
        "surfaces": list(report.surfaces_checked),
        "evidence_mode": report.evidence_mode,
        "revision": next_rev,
    }
    render_receipt_sha256 = compute_render_receipt_sha256(
        {
            "preview_receipt_sha256": preview.receipt_sha256,
            "report_sha256": report.report_sha256,
            "recipe_sha256": report.recipe_sha256,
            "recording_source_sha256": report.recording_source_sha256,
            "cursor": report.cursor,
        }
    )
    try:
        entry = VisualEntry(
            visual_id=resolved_view_id,
            title=spec["title"],
            kind=VisualKind.PANEL,
            status=VisualStatus.SEALED,
            workspace_id=workspace_id,
            run_id=run_id,
            source_id=resolved_source_id,
            view_id=spec["recipe_id"],
            revision=next_rev,
            created_at_ns=ts,
            last_opened_at_ns=ts,
            origin_conversation_id=origin_conversation_id,
            render_receipt_sha256=render_receipt_sha256,
            source_sha256=report.recording_source_sha256,
            tags=("authored-view", report.evidence_mode.replace("_", "-")),
        )
    except RegistryError as exc:
        raise ViewAuthoringError(exc.code.value, exc.detail) from exc

    signed_brief = _build_authored_brief(
        view_id=resolved_view_id,
        run_id=run_id,
        author=author,
        audience=audience,
        spec=spec,
        report=report,
        preview=preview,
        claims=claims,
        revision=next_rev,
        created_at_ns=ts,
    )
    try:
        stored = brief_store.put(signed_brief, now_ns=ts)
    except BriefStoreError as exc:
        raise ViewAuthoringError(exc.code.value, exc.detail) from exc

    apply_width = 80 if 80 in widths else min(widths)
    try:
        active_host.apply(
            spec,
            resolved_recording,
            cursor=report.cursor,
            width=apply_width,
            reason=reason,
            author=author,
            question=question,
        )
    except RecipeHostError as exc:
        raise ViewAuthoringError(exc.code, exc.detail) from exc
    try:
        registry.register(entry, verify_socket=False)
    except RegistryError as exc:
        active_host.undo()
        raise ViewAuthoringError(exc.code.value, exc.detail) from exc

    brief_ref = {
        "brief_id": stored.brief_id,
        "proof_sha256": stored.proof_sha256,
        "content_sha256": stored.content_sha256,
        "blob_relative_path": stored.blob_relative_path,
    }
    return AuthorViewReceipt(
        view_id=resolved_view_id,
        recipe_id=spec["recipe_id"],
        recipe_digest=report.recipe_sha256,
        verification_passed=True,
        verification_report_sha256=report.report_sha256,
        render_receipt_sha256=render_receipt_sha256,
        brief_ref=brief_ref,
        panel_spec=panel_spec,
        revision=next_rev,
        recipe=spec,
        widths_checked=report.widths_checked,
        surfaces_checked=report.surfaces_checked,
    )


def dispatch_author_glyph_view(
    args: Mapping[str, Any],
    *,
    workspace_id: str,
    run_id: str,
    registry: VisualsRegistry,
    brief_store: BriefStore,
    host: RecipeHost | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Validate tool JSON arguments strictly and execute ``author_glyph_view`` fail-closed."""
    if not isinstance(args, Mapping):
        return ViewAuthoringError("invalid_arguments", "arguments must be a JSON object").to_dict()
    keys = set(args)
    if unknown := sorted(keys - _DISPATCH_KEYS):
        return ViewAuthoringError("unknown_fields", ",".join(unknown)).to_dict()
    if missing := sorted(_DISPATCH_REQ_KEYS - keys):
        return ViewAuthoringError("missing_fields", ",".join(missing)).to_dict()
    raw_audience = args.get("audience", Audience.HUMAN.value)
    try:
        audience = Audience(raw_audience) if isinstance(raw_audience, str) else Audience("")
    except ValueError:
        return ViewAuthoringError("invalid_audience", repr(raw_audience)).to_dict()
    try:
        receipt = author_glyph_view(
            args["question"],
            args["recipe"],
            args["recording"],
            args["blind_reader_claims"],
            workspace_id=workspace_id,
            run_id=run_id,
            registry=registry,
            brief_store=brief_store,
            host=host,
            view_id=args.get("view_id"),
            source_id=args.get("source_id"),
            author=args.get("author", "visualizer"),
            audience=audience,
            evidence_mode=args.get("evidence_mode", "deterministic_replay"),
            cursor=args.get("cursor"),
            widths=args.get("widths", DEFAULT_WIDTHS),
            surfaces=args.get("surfaces", DEFAULT_SURFACES),
            require_unclipped=args.get("require_unclipped", True),
            reason=args.get("reason", ""),
            origin_conversation_id=args.get("origin_conversation_id"),
            expected_recipe_sha256=args.get("expected_recipe_sha256"),
            now_ns=now_ns,
        )
    except ViewAuthoringError as exc:
        return exc.to_dict()
    return receipt.to_dict()


def to_tool_call_arguments(
    receipt: AuthorViewReceipt,
    *,
    source: str,
    question: str,
) -> dict[str, Any]:
    """Project a verified ``AuthorViewReceipt`` into the Rust ``author_glyph_view`` wire payload."""
    return {
        "view_id": receipt.view_id,
        "question": question,
        "source": source,
        "evidence_mode": receipt.panel_spec["evidence_mode"],
        "cursor": receipt.panel_spec["cursor"],
        "recipe": dict(receipt.recipe),
        "recipe_digest": receipt.recipe_digest,
        "verification": {
            "passed": receipt.verification_passed,
            "report_sha256": receipt.verification_report_sha256,
            "widths_checked": list(receipt.widths_checked),
            "surfaces_checked": list(receipt.surfaces_checked),
        },
        "brief_ref": {
            "brief_id": receipt.brief_ref["brief_id"],
            "proof_sha256": receipt.brief_ref["proof_sha256"],
            "blob_relative_path": receipt.brief_ref["blob_relative_path"],
        },
    }


def build_view_intent_custody_record(
    intent: ViewIntent,
    *,
    panel_id: str,
    run_id: str,
    approval_digest: str | None = None,
) -> dict[str, Any]:
    """Build the ``glyph.view_intent.received`` envelope matching Rust ``view_intent_op.rs`` 1:1."""
    payload: dict[str, Any] = {
        "schema": intent.schema,
        "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key,
        "action": intent.action.value,
        "tier": intent.approval_tier.value,
        "panel_id": panel_id,
        "run_id": run_id,
        "source_revision": intent.source_revision,
        "payload": dict(intent.payload),
    }
    if approval_digest is not None:
        payload["approval_digest"] = approval_digest
    return {"kind": VIEW_INTENT_RECEIVED_KIND, "payload": payload}


def build_view_intent_custody_resolution(
    intent: ViewIntent,
    *,
    panel_id: str,
    run_id: str,
    receipt: CustodyReceipt | None = None,
    refusal: ViewIntentRefused | None = None,
) -> dict[str, Any]:
    """Build the ``glyph.view_intent.resolved`` envelope matching Rust ``view_intent_op.rs`` 1:1."""
    payload: dict[str, Any] = {
        "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key,
        "action": intent.action.value,
        "tier": intent.approval_tier.value,
        "panel_id": panel_id,
        "run_id": run_id,
    }
    if refusal is not None:
        payload["outcome"] = "refused"
        payload["refusal_code"] = refusal.code.value
        payload["receipt"] = {}
    else:
        assert receipt is not None
        payload["outcome"] = receipt.status.value
        if receipt.approval_digest is not None:
            payload["approval_digest"] = receipt.approval_digest
        payload["receipt"] = dict(receipt.receipt_fields)
    return {"kind": VIEW_INTENT_RESOLVED_KIND, "payload": payload}
