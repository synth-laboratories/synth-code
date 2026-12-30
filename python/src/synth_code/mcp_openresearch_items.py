"""Strict ADR-002 Draft 2020-12 `research_items.schema.json` builders for `synth.flow.v1`."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from . import mcp_flow_lanes
from .limits import LIMITS
from .mcp_ontology_conformance import CostMeasurement, JobRunBinding
from .mcp_workspace_models import (
    ENTITY_REF_SCHEMA_VERSION,
    NotebookBlockProjection,
    ProofReceiptProjection,
    ResearchObjectEnvelope,
    ResearchObjectKind,
    SynthEntityRef,
    VisibilityPolicy,
    VisibilityScope,
    WorkspaceMcpError,
    canonical_sha256_hex,
)

__all__ = (
    "DEFAULT_TIMESTAMP_UTC",
    "build_accounting_block",
    "build_block_flow_item",
    "build_object_flow_item",
    "build_proof_flow_item",
    "build_visibility_policy_wire",
    "deterministic_ulid",
    "normalize_v1_utc",
)

DEFAULT_TIMESTAMP_UTC: Final = "1970-01-01T00:00:00Z"
_ULID_HEX: Final = 32
_CROCKFORD: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_V1_UTC_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_RFC3339_FRAC_RE: Final = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d{1,6})?Z$")
_V1_ENTITY_ID_RE: Final = re.compile(
    r"^(?:run_[A-Za-z0-9_-]{22}|(?:qst|ida|src|exp|res|prf|job|dec|not|cnt)_[0-7][0-9A-HJKMNP-TV-Z]{25})$"
)
_V1_OBJECT_ID_RE: Final = re.compile(
    r"^(?:qst|ida|src|exp|res|prf|job|dec|not|cnt)_[0-7][0-9A-HJKMNP-TV-Z]{25}$"
)
_JOB_ID_RE: Final = re.compile(r"^job_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_PROVIDER_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_REQUEST_ID_RE: Final = re.compile(r"^drq_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_DEC_ID_RE: Final = re.compile(r"^dec_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_ASM_ID_RE: Final = re.compile(r"^asm_[a-zA-Z0-9_-]{2,64}$")
_CHQ_URI_RE: Final = re.compile(r"^chq://[^\s]{1,512}$")
_PROOF_URI_RE: Final = re.compile(r"^proof://[^\s]{1,512}$")
_DOC_URI_RE: Final = re.compile(r"^(?:paradigm|chq|synth|docs|proof)://[^\s]{1,512}$")
_SIG_HEX_RE: Final = re.compile(r"^[0-9a-f]{64,128}$")
_COMMIT_RE: Final = re.compile(r"^[0-9a-f]{7,40}$")
_AUTHOR_KINDS: Final = frozenset({"human", "agent", "plugin", "system"})
_REDACTION_TIERS: Final = frozenset({"none", "metadata_only", "secret_redacted"})
_SPLIT_FENCES: Final = frozenset({"train", "validation", "held_out_sealed", "final_test_sealed"})
_PROVERS: Final = frozenset({"lean4", "coq", "isabelle", "smt"})
_EVIDENCE_RELS: Final = frozenset({"supports", "refutes", "neutral", "inconclusive", "tests_assumption", "superseded_by"})
_EXEC_STATUSES: Final = frozenset({"queued", "running", "succeeded", "failed", "cancelled", "in_doubt"})
_CLEANUP_STATUSES: Final = frozenset({"not_started", "pending", "cleaned", "cleanup_failed", "in_doubt"})
_BLOCK_KINDS: Final = frozenset({"markdown", "code", "claim", "table", "citation", "ui_app"})
_DEC_STATES: Final = frozenset({"proposed", "ratified", "superseded", "revoked"})
_DEC_VERDICTS: Final = frozenset({"keep", "discard", "promote", "defer", "block", "publish"})
_COST_UNITS: Final = frozenset({"usd_micros", "compute_units", "flat_rate"})
_VIS_VALUES: Final = frozenset({"private_local", "workspace", "team_shared", "public_chq"})
_TOKEN_SUBKEYS: Final = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


def _flow_lane(payload: Mapping[str, Any], *, remote: bool) -> str:
    if remote:
        field = "remote_lane"
        supported = mcp_flow_lanes.REMOTE_LANES
        legacy = None
    else:
        field = "compute_lane"
        supported = mcp_flow_lanes.COMPUTE_LANES
        legacy = mcp_flow_lanes.LEGACY_COMPUTE_LANE
    if field not in payload and legacy is None:
        raise WorkspaceMcpError(f"missing_{field}", f"synth.flow.v1 export requires {field}")
    lane = payload.get(field, legacy)
    if not isinstance(lane, str) or lane not in supported:
        raise WorkspaceMcpError(f"unsupported_{field}", f"unsupported synth.flow.v1 {field}")
    return lane


def deterministic_ulid(prefix: str, seed: Mapping[str, Any]) -> str:
    """Derive a deterministic Crockford Base32 ULID matching `^<prefix>_[0-7][0-9A-HJKMNP-TV-Z]{25}$`."""
    val = int(canonical_sha256_hex(seed)[:_ULID_HEX], 16)
    chars = [_CROCKFORD[(val >> (5 * i)) & 31] for i in range(25)] + [_CROCKFORD[(val >> 125) & 7]]
    return f"{prefix}_{''.join(reversed(chars))}"


def normalize_v1_utc(raw: object, default: str = DEFAULT_TIMESTAMP_UTC) -> str:
    if isinstance(raw, str):
        m = _RFC3339_FRAC_RE.fullmatch(raw.strip())
        if m:
            return f"{m.group(1)}Z"
    return default


def _non_empty(raw: object, fallback: str, max_len: int) -> str:
    text = str(raw).strip() if isinstance(raw, str) and raw.strip() else fallback
    return text[:max_len]


def build_visibility_policy_wire(policy: VisibilityPolicy) -> dict[str, Any]:
    tier = policy.redaction_tier if policy.redaction_tier in _REDACTION_TIERS else "secret_redacted"
    for identity in (policy.owner_profile_id, policy.workspace_id):
        if identity != identity.strip() or len(identity) > LIMITS.flow_visibility_id_chars_max:
            raise WorkspaceMcpError("invalid_visibility", "visibility identity cannot be exported unchanged")
    for field, values, maximum in (
        ("required_capabilities", policy.required_capabilities, LIMITS.flow_required_capabilities_max),
        ("allowed_profiles", policy.allowed_profiles, LIMITS.flow_allowed_profiles_max),
    ):
        if (
            not isinstance(values, (list, tuple))
            or len(values) > maximum
            or any(not isinstance(value, str) or not value.strip() for value in values)
        ):
            raise WorkspaceMcpError("invalid_visibility", f"{field} must contain at most {maximum} nonblank strings")
    return {
        "visibility": policy.visibility.value,
        "owner_profile_id": policy.owner_profile_id,
        "workspace_id": policy.workspace_id,
        "required_capabilities": list(policy.required_capabilities),
        "allowed_profiles": list(policy.allowed_profiles),
        "redaction_tier": tier,
    }


def _provenance_wire(
    raw: Mapping[str, Any] | None,
    *,
    owner_id: str,
    workspace_id: str,
    plugin_id: str,
    fallback_ts: str,
) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    rev = _non_empty(src.get("source_rev"), "0000000", 128)
    if len(rev) < 7:
        rev = rev.ljust(7, "0")
    ak = str(src.get("author_kind") or "system")
    return {
        "source_rev": rev,
        "author_kind": ak if ak in _AUTHOR_KINDS else "system",
        "author_id": _non_empty(src.get("author_id"), owner_id, 128),
        "thread_id": _non_empty(src.get("thread_id"), workspace_id, 128),
        "plugin_id": _non_empty(src.get("plugin_id"), plugin_id, 128),
        "created_at_utc": normalize_v1_utc(src.get("created_at_utc"), fallback_ts),
    }


def _measured_int(val: int | None, reason: str = "not_metered_locally") -> dict[str, Any]:
    if val is None:
        return {"state": "unavailable", "amount": None, "unavailable_reason": reason}
    return {"state": "measured", "amount": max(0, int(val)), "unavailable_reason": None}


def _measured_number(val: float | None, reason: str = "not_metered_locally") -> dict[str, Any]:
    if val is None or not math.isfinite(val):
        return {"state": "unavailable", "value": None, "unavailable_reason": reason}
    return {"state": "measured", "value": max(0.0, round(float(val), 6)), "unavailable_reason": None}


def _cost_measurement(raw: object = None, *, fallback_usd: int | None = None) -> dict[str, Any]:
    if isinstance(raw, Mapping) and raw.get("state") in ("measured", "unavailable"):
        unit = str(raw.get("unit") or "usd_micros")
        unit = unit if unit in _COST_UNITS else "usd_micros"
        if raw["state"] == "measured" and type(raw.get("amount")) is int and raw["amount"] >= 0:
            return {"state": "measured", "unit": unit, "amount": raw["amount"], "unavailable_reason": None}
        reason = _non_empty(raw.get("unavailable_reason"), "not_metered_locally", 128)
        return {"state": "unavailable", "unit": unit, "amount": None, "unavailable_reason": reason}
    if fallback_usd is not None:
        return {"state": "measured", "unit": "usd_micros", "amount": max(0, int(fallback_usd)), "unavailable_reason": None}
    return {"state": "unavailable", "unit": "usd_micros", "amount": None, "unavailable_reason": "not_metered_locally"}


def _entity_ref_wire(entity_id: str, kind: str, revision: int, digest: str) -> dict[str, Any] | None:
    if not _V1_ENTITY_ID_RE.fullmatch(entity_id) or not _SHA256_RE.fullmatch(digest):
        return None
    return {
        "schema_version": ENTITY_REF_SCHEMA_VERSION,
        "entity_id": entity_id,
        "kind": kind,
        "revision": max(1, int(revision)),
        "content_digest_sha256": digest,
    }


def _object_ref_wire(
    ref_raw: object,
    obj_index: Mapping[str, ResearchObjectEnvelope],
) -> dict[str, Any] | None:
    if isinstance(ref_raw, Mapping):
        oid = str(ref_raw.get("object_id") or ref_raw.get("entity_id") or "")
        if oid not in obj_index:
            return None
        kind = str(ref_raw.get("kind") or "")
        rev = ref_raw.get("revision")
        dig = str(ref_raw.get("content_digest_sha256") or "")
        if _V1_OBJECT_ID_RE.fullmatch(oid) and kind and type(rev) is int and rev >= 1 and _SHA256_RE.fullmatch(dig):
            return {"object_id": oid, "kind": kind, "revision": rev, "content_digest_sha256": dig}
        ref_raw = oid
    if isinstance(ref_raw, str) and ref_raw in obj_index:
        o = obj_index[ref_raw]
        if _V1_OBJECT_ID_RE.fullmatch(o.object_id):
            return {
                "object_id": o.object_id,
                "kind": o.kind.value,
                "revision": o.revision,
                "content_digest_sha256": o.content_digest_sha256,
            }
    return None


def _normalize_metrics(raw_metrics: object) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(raw_metrics, Sequence) and not isinstance(raw_metrics, (str, bytes)):
        for idx, m in enumerate(raw_metrics[: LIMITS.flow_metrics_max]):
            if not isinstance(m, Mapping):
                continue
            name = _non_empty(m.get("name"), f"metric_{idx}", 128)
            unit = _non_empty(m.get("unit"), "unitless", 64)
            state = m.get("state")
            if state == "measured" and isinstance(m.get("value"), (int, float)) and not isinstance(m.get("value"), bool) and math.isfinite(m["value"]):
                entry: dict[str, Any] = {
                    "name": name,
                    "unit": unit,
                    "state": "measured",
                    "value": float(m["value"]),
                    "unavailable_reason": None,
                }
                if isinstance(m.get("rational_exact"), Mapping):
                    num, den = m["rational_exact"].get("numerator"), m["rational_exact"].get("denominator")
                    if type(num) is int and type(den) is int and den >= 1:
                        entry["rational_exact"] = {"numerator": num, "denominator": den}
                out.append(entry)
            else:
                reason = _non_empty(m.get("unavailable_reason"), "not_metered_locally", 128)
                out.append({"name": name, "unit": unit, "state": "unavailable", "value": None, "unavailable_reason": reason})
    if not out:
        out.append({
            "name": "primary_metric",
            "unit": "unitless",
            "state": "unavailable",
            "value": None,
            "unavailable_reason": "not_recorded_in_payload",
        })
    return out


def _in_doubt_block(ts: str, plugin_id: str) -> dict[str, Any]:
    return {
        "reconciliation_owner": _non_empty(plugin_id, "synth-code-local", 128),
        "suspected_cause": "epistemic_state_in_doubt",
        "last_contact_at_utc": ts,
        "recovery_action": "inspect_local_workspace_object",
    }


def _extract_usd_micros(obj: ResearchObjectEnvelope) -> int | None:
    for src in (obj.telemetry, obj.payload):
        e = src.get("usd_micros")
        if isinstance(e, Mapping) and e.get("state") == "measured" and type(e.get("amount")) is int and e["amount"] >= 0:
            return e["amount"]
    return None


def _text(data: Mapping[str, Any], field: str, maximum: int, minimum: int = 1) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or not minimum <= len(value) <= maximum:
        raise WorkspaceMcpError("invalid_flow_evidence", f"missing or invalid {field}")
    return value


def _evidence_status(certainty: str) -> str:
    if certainty == "in_doubt":
        raise WorkspaceMcpError("missing_reconciliation", "uncertain evidence requires reconciliation")
    return {"terminal": "completed", "failed": "failed", "pending": "in_progress"}.get(certainty, "incomplete")


def _recorded_provenance(raw: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise WorkspaceMcpError("invalid_provenance", "expected recorded provenance")
    result = {key: _text(raw, key, 128) for key in ("author_id", "thread_id", "plugin_id")}
    result["source_rev"] = _text(raw, "source_rev", 128, 7)
    result["author_kind"] = _text(raw, "author_kind", 128)
    result["created_at_utc"] = _text(raw, "created_at_utc", 20)
    if result["author_kind"] not in _AUTHOR_KINDS or not _V1_UTC_RE.fullmatch(result["created_at_utc"]):
        raise WorkspaceMcpError("invalid_provenance", "invalid author or timestamp")
    return result


def _proof_fields(data: Mapping[str, Any], *, content_digest: str) -> dict[str, Any]:
    """Project supplied evidence only. ADR-002 has no unsigned receipt variant."""
    lane = _flow_lane(data, remote=True)
    result = {
        "remote_lane": lane,
        "theorem_name": _text(data, "theorem_name", 512),
        "prover": _text(data, "prover", 128),
        "toolchain_version": _text(data, "toolchain_version", 128),
        "source_digest_sha256": _text(data, "source_digest_sha256", 64),
        "receipt_digest_sha256": _text(data, "receipt_digest_sha256", 64),
        "signature_alg": _text(data, "signature_alg", 128),
        "signature_hex": _text(data, "signature_hex", 128),
        "proof_uri": _text(data, "proof_uri", 520),
    }
    if result["prover"] not in _PROVERS or not _PROOF_URI_RE.fullmatch(result["proof_uri"]):
        raise WorkspaceMcpError("invalid_proof_receipt", "invalid prover or proof_uri")
    for field in ("source_digest_sha256", "receipt_digest_sha256"):
        if not _SHA256_RE.fullmatch(result[field]):
            raise WorkspaceMcpError("invalid_proof_receipt", f"invalid {field}")
    signature = result["signature_hex"]
    if (
        not _SIG_HEX_RE.fullmatch(signature)
        or len(signature) != {"hmac-sha256": 64, "ed25519": 128}.get(result["signature_alg"])
        or signature
        in (
            content_digest,
            result["source_digest_sha256"],
            result["receipt_digest_sha256"],
            data.get("statement_sha256"),
        )
        or data.get("offline_verifiable") is not True
    ):
        raise WorkspaceMcpError("invalid_proof_receipt", "requires offline-verifiable signature evidence")
    cost = data.get("verification_cost")
    if not isinstance(cost, Mapping) or set(cost) != {"state", "unit", "amount", "unavailable_reason"}:
        raise WorkspaceMcpError("invalid_measurement", "requires explicit verification_cost")
    measurement = CostMeasurement.from_dict(cost)
    if measurement.unit not in _COST_UNITS or len(measurement.unavailable_reason or "") > 128:
        raise WorkspaceMcpError("invalid_measurement", "invalid verification cost unit or reason")
    if "mathlib_rev" in data:
        result["mathlib_rev"] = _text(data, "mathlib_rev", 128, 7)
    return {**result, "offline_verifiable": data["offline_verifiable"], "verification_cost": measurement.to_dict()}


def _decision_ref(raw: object) -> dict[str, Any]:
    # Resolving a bare ID against the current store would approve a newer revision.
    if not isinstance(raw, Mapping):
        raise WorkspaceMcpError("invalid_decision", "unresolved decision reference")
    ref = SynthEntityRef.parse(raw)
    if (
        not _V1_OBJECT_ID_RE.fullmatch(ref.entity_id)
        or ref.revision is None
        or ref.revision > 1_000_000
        or ref.content_digest_sha256 is None
    ):
        raise WorkspaceMcpError("invalid_decision", "decision reference requires a revision and digest")
    return ref.to_object_ref_dict()


def _decision_list(payload: Mapping[str, Any], key: str) -> list[Any]:
    entries = payload.get(key, [])
    if not isinstance(entries, list) or len(entries) > LIMITS.flow_target_refs_max:
        raise WorkspaceMcpError("invalid_decision", f"invalid {key}")
    return entries


def _supervision(raw: object) -> dict[str, Any]:
    required = {"kind", "schema_version", "record_id", "revision", "snapshot_digest_sha256", "lever_mutates_state"}
    optional = {"lever_spend_usd_micros", "lever_visibility_target"}
    if not isinstance(raw, Mapping) or not required <= set(raw) <= required | optional:
        raise WorkspaceMcpError("invalid_decision", "invalid supervision input fields")
    kind = _text(raw, "kind", 128)
    _text(raw, "record_id", 128)
    spend = raw.get("lever_spend_usd_micros", 0)
    if (
        kind not in ("lever", "sensor", "preference", "belief")
        or raw["schema_version"] != f"synth.decision.{kind}.v1"
        or not _SHA256_RE.fullmatch(_text(raw, "snapshot_digest_sha256", 64))
        or type(raw["revision"]) is not int
        or not 1 <= raw["revision"] <= 1_000_000
        or type(raw["lever_mutates_state"]) is not bool
        or type(spend) is not int
        or spend < 0
        or ("lever_visibility_target" in raw and _text(raw, "lever_visibility_target", 128) not in _VIS_VALUES)
    ):
        raise WorkspaceMcpError("invalid_decision", "invalid supervision input")
    return dict(raw)


def _decision_fields(obj: ResearchObjectEnvelope, item: dict[str, Any]) -> None:
    p = obj.payload
    state = obj.state
    verdict = _text(p, "verdict", 128)
    actor = _text(p, "decided_by_kind", 128)
    if (
        not _DEC_ID_RE.fullmatch(obj.object_id)
        or p.get("decision_id", obj.object_id) != obj.object_id
        or state not in _DEC_STATES
        or p.get("state", state) != state
        or verdict not in _DEC_VERDICTS
        or actor not in _AUTHOR_KINDS
        or type(p.get("nonce_consumed")) is not bool
    ):
        raise WorkspaceMcpError("invalid_decision", "invalid decision identity, authority, state or nonce")
    if (
        state == "ratified"
        and verdict in ("publish", "promote")
        and (actor != "human" or item["provenance"]["author_kind"] != "human")
    ):
        raise WorkspaceMcpError("permission_denied", "ratification requires a recorded human decision")
    targets = [_decision_ref(ref) for ref in _decision_list(p, "target_refs")]
    if not targets:
        raise WorkspaceMcpError("invalid_decision", "decision requires a target")
    evidence = []
    for binding in _decision_list(p, "evidence_bindings"):
        if (
            not isinstance(binding, Mapping)
            or set(binding) != {"ref", "relation", "epistemic_state"}
            or _text(binding, "relation", 128) not in _EVIDENCE_RELS
            or binding["epistemic_state"]
            not in ("absent", "unavailable", "pending", "in_doubt", "blocked", "failed", "terminal")
        ):
            raise WorkspaceMcpError("invalid_decision", "invalid evidence binding")
        evidence.append({**binding, "ref": _decision_ref(binding["ref"])})
    bridge = {
        "schema_version": "synth.decision.bridge.v1",
        "decision_id": obj.object_id,
        "state": state,
        "verdict": verdict,
        "title": _text(p, "title", 256),
        "rationale": _text(p, "rationale", 8192),
        "decided_by_kind": actor,
        "target_refs": targets,
        "evidence_bindings": evidence,
        "supervision_inputs": [_supervision(entry) for entry in _decision_list(p, "supervision_inputs")],
        "provenance": item["provenance"],
        "visibility": item["visibility"],
    }
    bridge["content_digest_sha256"] = canonical_sha256_hex(bridge)
    item["decision_bridge"] = bridge
    item["nonce_consumed"] = p["nonce_consumed"]
    for key, pattern in (("mrtr_request_id", _REQUEST_ID_RE), ("human_signature_hex", _SIG_HEX_RE)):
        if key in p:
            if not pattern.fullmatch(_text(p, key, 128)):
                raise WorkspaceMcpError("invalid_decision", f"invalid {key}")
            item[key] = p[key]


def build_object_flow_item(
    obj: ResearchObjectEnvelope,
    *,
    item_id: str,
    item_type: str,
    workspace_id: str,
    plugin_id: str,
    fallback_ts: str,
    obj_index: Mapping[str, ResearchObjectEnvelope],
) -> dict[str, Any]:
    """Convert one `ResearchObjectEnvelope` into a strict ADR-002 Draft 2020-12 `flow_item`."""
    vis = build_visibility_policy_wire(obj.visibility)
    if item_type in ("proof_receipt", "decision_verdict"):
        ResearchObjectEnvelope.from_dict(obj.to_wire())
        prov = _recorded_provenance(obj.provenance)
        status = _evidence_status(obj.certainty.value)
    else:
        prov = _provenance_wire(
            obj.provenance,
            owner_id=obj.visibility.owner_profile_id,
            workspace_id=workspace_id,
            plugin_id=plugin_id,
            fallback_ts=fallback_ts,
        )
        status = "in_doubt" if obj.certainty.value == "in_doubt" else ("failed" if obj.state == "failed" else "completed")
    item: dict[str, Any] = {
        "item_id": item_id,
        "type": item_type,
        "status": status,
        "epistemic_state": obj.certainty.value,
        "provenance": prov,
        "visibility": vis,
        "content_digest_sha256": obj.content_digest_sha256,
    }
    eref = _entity_ref_wire(obj.object_id, obj.kind.value, obj.revision, obj.content_digest_sha256)
    if eref is not None:
        item["entity_ref"] = eref
    if status == "in_doubt" or obj.certainty.value == "in_doubt":
        item["in_doubt_reconciliation"] = _in_doubt_block(prov["created_at_utc"], plugin_id)

    p = obj.payload
    title_fb = f"{item_type}:{obj.object_id}"
    if item_type == "question":
        assumptions: list[dict[str, Any]] = []
        for idx, raw_a in enumerate(p.get("assumptions") if isinstance(p.get("assumptions"), list) else ()):
            if isinstance(raw_a, Mapping):
                aid = str(raw_a.get("assumption_id") or f"asm_{idx + 1:02d}")
                if not _ASM_ID_RE.fullmatch(aid):
                    aid = f"asm_{idx + 1:02d}"
                ep = str(raw_a.get("epistemic_state") or "pending")
                if ep not in {"absent", "unavailable", "pending", "in_doubt", "blocked", "failed", "terminal"}:
                    ep = "pending"
                assumptions.append({
                    "assumption_id": aid,
                    "statement": _non_empty(raw_a.get("statement"), "unspecified assumption", 2048),
                    "epistemic_state": ep,
                })
        item["title"] = _non_empty(p.get("title"), title_fb, 256)
        item["statement"] = _non_empty(p.get("statement") or p.get("title"), title_fb, 8192)
        item["assumptions"] = assumptions
        if isinstance(p.get("inclusion_rule"), str) and p["inclusion_rule"].strip():
            item["inclusion_rule"] = p["inclusion_rule"].strip()[: LIMITS.flow_inclusion_rule_chars_max]
    elif item_type == "source_passage":
        excerpt = _non_empty(p.get("excerpt_text") or p.get("statement") or p.get("title"), title_fb, 32768)
        raw_sa = p.get("span_anchor")
        if isinstance(raw_sa, Mapping) and isinstance(raw_sa.get("document_uri"), str) and _DOC_URI_RE.fullmatch(raw_sa["document_uri"]) and _SHA256_RE.fullmatch(str(raw_sa.get("document_digest_sha256") or "")) and _SHA256_RE.fullmatch(str(raw_sa.get("excerpt_sha256") or "")):
            span_anchor = {
                "document_uri": raw_sa["document_uri"],
                "document_digest_sha256": raw_sa["document_digest_sha256"],
                "utf8_byte_start": max(0, int(raw_sa.get("utf8_byte_start", 0))),
                "utf8_byte_end": max(0, int(raw_sa.get("utf8_byte_end", len(excerpt.encode("utf-8"))))),
                "utf16_unit_start": max(0, int(raw_sa.get("utf16_unit_start", 0))),
                "utf16_unit_end": max(0, int(raw_sa.get("utf16_unit_end", len(excerpt.encode("utf-16-le")) // 2))),
                "excerpt_sha256": raw_sa["excerpt_sha256"],
            }
        else:
            span_anchor = {
                "document_uri": f"synth://workspace/{workspace_id}/sources/{obj.object_id}",
                "document_digest_sha256": obj.content_digest_sha256,
                "utf8_byte_start": 0,
                "utf8_byte_end": len(excerpt.encode("utf-8")),
                "utf16_unit_start": 0,
                "utf16_unit_end": len(excerpt.encode("utf-16-le")) // 2,
                "excerpt_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
            }
        item["title"] = _non_empty(p.get("title"), title_fb, 512)
        item["span_anchor"] = span_anchor
        item["excerpt_text"] = excerpt
    elif item_type == "idea":
        item["title"] = _non_empty(p.get("title"), title_fb, 256)
        item["hypothesis"] = _non_empty(p.get("hypothesis") or p.get("statement") or p.get("title"), title_fb, 8192)
        pq = _object_ref_wire(p.get("parent_question_ref"), obj_index)
        if pq is not None:
            item["parent_question_ref"] = pq
    elif item_type == "experiment":
        pd = str(p.get("protocol_digest_sha256") or "")
        fence = str(p.get("dataset_split_fence") or "validation")
        item["title"] = _non_empty(p.get("title"), title_fb, 256)
        item["protocol_digest_sha256"] = pd if _SHA256_RE.fullmatch(pd) else canonical_sha256_hex(p)
        item["dataset_split_fence"] = fence if fence in _SPLIT_FENCES else "validation"
        item["compute_lane"] = _flow_lane(p, remote=False)
        item["estimated_cost"] = _cost_measurement(p.get("estimated_cost"), fallback_usd=_extract_usd_micros(obj))
        ir = _object_ref_wire(p.get("idea_ref"), obj_index)
        if ir is not None:
            item["idea_ref"] = ir
    elif item_type == "run_binding":
        item["compute_lane"] = _flow_lane(p, remote=False)
        execution = p.get("execution_status", obj.state)
        cleanup = p.get("cleanup_status")
        if not isinstance(execution, str) or execution not in _EXEC_STATUSES:
            raise WorkspaceMcpError("invalid_execution_status", "unrecognized job execution status")
        if not isinstance(cleanup, str) or cleanup not in _CLEANUP_STATUSES:
            raise WorkspaceMcpError("invalid_cleanup_status", "missing or unrecognized cleanup status")
        raw_binding = p.get("binding")
        if not isinstance(raw_binding, Mapping):
            raise WorkspaceMcpError("invalid_run_binding", "missing recorded job binding")
        binding = JobRunBinding.from_dict(raw_binding)
        if (
            binding.job_id != obj.object_id or not _JOB_ID_RE.fullmatch(binding.job_id)
            or not _PROVIDER_RE.fullmatch(binding.provider)
            or not _V1_UTC_RE.fullmatch(binding.bound_at_utc)
            or binding.attempt > 10_000 or binding.generation > 1_000_000
        ):
            raise WorkspaceMcpError("invalid_run_binding", "invalid job binding identity or bounds")
        item["binding"] = binding.to_dict()
        item["execution_status"] = execution
        item["cleanup_status"] = cleanup
        if execution in ("queued", "running"):
            item["status"] = "in_progress"
        elif execution == "cancelled":
            item["status"] = "incomplete"
        elif execution in ("failed", "in_doubt"):
            item["status"] = execution
        if execution == "in_doubt":
            item["in_doubt_reconciliation"] = _in_doubt_block(prov["created_at_utc"], plugin_id)
        item["cost"] = _cost_measurement(p.get("cost"), fallback_usd=_extract_usd_micros(obj))
    elif item_type == "result":
        ev_rel = obj.verdict.value if obj.verdict is not None else str(p.get("evidence_relation") or "neutral")
        item["metrics"] = _normalize_metrics(p.get("metrics"))
        item["cost"] = _cost_measurement(p.get("cost"), fallback_usd=_extract_usd_micros(obj))
        item["evidence_relation"] = ev_rel if ev_rel in _EVIDENCE_RELS else "neutral"
        item["summary"] = _non_empty(p.get("summary") or p.get("title"), title_fb, 4096)
        er = _object_ref_wire(p.get("experiment_ref"), obj_index)
        if er is not None:
            item["experiment_ref"] = er
    elif item_type == "proof_receipt":
        item.update(_proof_fields(p, content_digest=obj.content_digest_sha256))
    elif item_type == "decision_verdict":
        _decision_fields(obj, item)
    elif item_type == "notebook_block":
        bk = str(p.get("block_kind") or "markdown")
        item["block_kind"] = bk if bk in _BLOCK_KINDS else "markdown"
        item["content_markdown"] = str(p.get("content_markdown") or p.get("body_markdown") or p.get("title") or "")[
            : LIMITS.flow_markdown_chars_max
        ]
        item["passive_only"] = True
        crefs = [r for raw_r in (p.get("cited_refs") or ()) if (r := _object_ref_wire(raw_r, obj_index)) is not None]
        if crefs:
            item["cited_refs"] = crefs[: LIMITS.flow_cited_refs_max]
    elif item_type == "contribution":
        chq_uri = str(p.get("chq_uri") or "")
        tvis = str(p.get("target_visibility") or obj.visibility.visibility.value)
        tvis = tvis if tvis in _VIS_VALUES else VisibilityScope.PUBLIC_CHQ.value
        irefs = [r for raw_r in (p.get("included_refs") or ()) if (r := _object_ref_wire(raw_r, obj_index)) is not None]
        if not irefs:
            irefs = [{"object_id": obj.object_id, "kind": obj.kind.value, "revision": obj.revision, "content_digest_sha256": obj.content_digest_sha256}]
        promo_ref = _object_ref_wire(p.get("promotion_decision_ref"), obj_index)
        preview_only = bool(p.get("preview_only", promo_ref is None))
        if tvis == "public_chq" and not preview_only and promo_ref is None:
            preview_only = True
        item["chq_uri"] = chq_uri if _CHQ_URI_RE.fullmatch(chq_uri) else f"chq://contributions/{obj.object_id}"
        item["target_visibility"] = tvis
        item["preview_only"] = preview_only
        item["stripped_private_fields"] = [
            s[: LIMITS.flow_private_field_chars_max]
            for s in (p.get("stripped_private_fields") or ())
            if isinstance(s, str) and s.strip()
        ][: LIMITS.flow_private_fields_max]
        item["included_refs"] = irefs[: LIMITS.flow_included_refs_max]
        if promo_ref is not None:
            item["promotion_decision_ref"] = promo_ref
        if isinstance(p.get("commit_sha"), str) and _COMMIT_RE.fullmatch(p["commit_sha"]):
            item["commit_sha"] = p["commit_sha"]
    return item


def build_block_flow_item(
    blk: NotebookBlockProjection,
    *,
    item_id: str,
    workspace_id: str,
    plugin_id: str,
    fallback_ts: str,
) -> dict[str, Any]:
    """Convert one `NotebookBlockProjection` into a strict ADR-002 `notebook_block_item`."""
    item: dict[str, Any] = {
        "item_id": item_id,
        "type": "notebook_block",
        "status": "completed",
        "epistemic_state": "terminal",
        "provenance": _provenance_wire(
            None,
            owner_id=blk.visibility.owner_profile_id,
            workspace_id=workspace_id,
            plugin_id=plugin_id,
            fallback_ts=fallback_ts,
        ),
        "visibility": build_visibility_policy_wire(blk.visibility),
        "content_digest_sha256": blk.content_digest_sha256,
        "block_kind": "markdown",
        "content_markdown": blk.body_markdown[: LIMITS.flow_markdown_chars_max],
        "passive_only": True,
    }
    eref = _entity_ref_wire(blk.block_id, ResearchObjectKind.RESEARCH_NOTE.value, blk.revision, blk.content_digest_sha256)
    if eref is not None:
        item["entity_ref"] = eref
    return item


def build_proof_flow_item(
    rcpt: ProofReceiptProjection,
    *,
    item_id: str,
    workspace_id: str,
    plugin_id: str,
    fallback_ts: str,
) -> dict[str, Any]:
    """Convert one `ProofReceiptProjection` into a strict ADR-002 `proof_receipt_item`."""
    lane = _flow_lane(rcpt.to_wire(), remote=True)
    evidence = rcpt.evidence
    if evidence is None:
        raise WorkspaceMcpError("invalid_proof_receipt", "missing detached receipt evidence")
    data = {
        "remote_lane": lane,
        "theorem_name": rcpt.theorem_name,
        "prover": rcpt.verifier_kind,
        "toolchain_version": rcpt.checker_version,
        "source_digest_sha256": evidence.source_digest_sha256,
        "receipt_digest_sha256": evidence.receipt_digest_sha256,
        "signature_alg": evidence.signature_alg,
        "signature_hex": evidence.signature_hex,
        "offline_verifiable": evidence.offline_verifiable,
        "proof_uri": evidence.proof_uri,
        "verification_cost": evidence.verification_cost,
    }
    if evidence.mathlib_rev is not None:
        data["mathlib_rev"] = evidence.mathlib_rev
    data["statement_sha256"] = rcpt.statement_sha256
    prov = _recorded_provenance(evidence.provenance)
    status = _evidence_status(rcpt.certainty.value)
    item: dict[str, Any] = {
        "item_id": item_id,
        "type": "proof_receipt",
        "status": status,
        "epistemic_state": rcpt.certainty.value,
        "provenance": prov,
        "visibility": build_visibility_policy_wire(rcpt.visibility),
        "content_digest_sha256": rcpt.receipt_digest_sha256,
        **_proof_fields(data, content_digest=rcpt.receipt_digest_sha256),
    }
    if rcpt.proof_ref.revision is not None and rcpt.proof_ref.content_digest_sha256 is not None:
        item["entity_ref"] = rcpt.proof_ref.to_wire()
    return item


def build_accounting_block(
    *,
    usd_micros: int | None,
    chq_credits: int | None,
    compute_seconds: float | None,
    token_totals: Mapping[str, int],
    tranche_cap_usd_micros: int,
) -> dict[str, Any]:
    """Build strict ADR-002 4-ledger `accounting` (no extra `unit` keys; 4-field `token_ledger`)."""
    return {
        "usd_micros": _measured_int(usd_micros),
        "chq_credits": _measured_int(chq_credits),
        "compute_seconds": _measured_number(compute_seconds),
        "tokens": {sub: _measured_int(token_totals.get(sub)) for sub in _TOKEN_SUBKEYS},
        "tranche_cap_usd_micros": tranche_cap_usd_micros,
        "subscription_isolated": True,
    }
