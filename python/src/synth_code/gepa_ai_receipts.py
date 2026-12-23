"""Pin upstream gepa-ai callback events as JSON receipts (SYN-6482).

Upstream ``gepa`` hands each callback a TypedDict that may hold live engine
objects (``GEPAState``, ``DataLoader``, exceptions). A receipt keeps every
JSON-representable field verbatim, names what it drops, and stamps a cursor
ordinal so a replay can be compared against the receipts that produced it.
This module has no dependency on ``gepa`` or Glyph: the recorder (which runs
the real upstream engine) and the replay share it.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .local_index_readonly import IndexExcerpt
from .paired_comparison import ComparisonDecision, EvidenceCitation, canonical_sha256
from .redact import redact

__all__ = (
    "BUNDLE_SCHEMA",
    "CALLBACKS",
    "DROPPED_FIELDS",
    "Receipt",
    "ReceiptError",
    "ReceiptRecorder",
    "RedactedReceiptBundle",
    "UpstreamIdentity",
    "build_redacted_receipt_bundle",
    "receipt_from_event",
    "redact_receipt_payload",
)

BUNDLE_SCHEMA = "synth-code.gepa-ai-redacted-receipts.v1"
_SENSITIVE_FIELDS = frozenset(
    {
        "api_key",
        "x_api_key",
        "authorization",
        "proxy_authorization",
        "access_token",
        "auth_token",
        "refresh_token",
        "bearer_token",
        "api_token",
        "x_auth_token",
        "x_access_token",
        "token",
        "secret",
        "client_secret",
        "api_secret",
        "password",
        "passwd",
        "private_key",
        "cookie",
        "set_cookie",
        "credential",
        "credentials",
        "env",
        "environ",
        "environment",
        "environment_variables",
        "env_vars",
        "env_values",
        "environment_values",
        "process_env",
    }
)
_SECRET_VALUE_RE = re.compile(
    "(?:"
    + "|".join(
        (
            r"sk-(?:proj-|ant-api\d+-|svcacct-)?[A-Za-z0-9_-]{12,}",
            r"(?:gh[pousr]_|github_pat_|glpat-|hf_)[A-Za-z0-9_-]{16,}",
            "x-access" + r"-token:[^@\s]+",
            r"(?i:\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*)",
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----",
            r"(?i:/(?:home|users)/[^\s/\"'<>]+|/root/[^\s/\"'<>]+)",
        )
    )
    + ")"
)


def _is_sensitive_field(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return normalized in _SENSITIVE_FIELDS


class Callback(StrEnum):
    """Every callback method on upstream ``gepa.core.callbacks.GEPACallback``."""

    OPTIMIZATION_START = "on_optimization_start"
    OPTIMIZATION_END = "on_optimization_end"
    ITERATION_START = "on_iteration_start"
    ITERATION_END = "on_iteration_end"
    CANDIDATE_SELECTED = "on_candidate_selected"
    MINIBATCH_SAMPLED = "on_minibatch_sampled"
    EVALUATION_START = "on_evaluation_start"
    EVALUATION_END = "on_evaluation_end"
    EVALUATION_SKIPPED = "on_evaluation_skipped"
    VALSET_EVALUATED = "on_valset_evaluated"
    REFLECTIVE_DATASET_BUILT = "on_reflective_dataset_built"
    PROPOSAL_START = "on_proposal_start"
    PROPOSAL_END = "on_proposal_end"
    CANDIDATE_ACCEPTED = "on_candidate_accepted"
    CANDIDATE_REJECTED = "on_candidate_rejected"
    MERGE_ATTEMPTED = "on_merge_attempted"
    MERGE_ACCEPTED = "on_merge_accepted"
    MERGE_REJECTED = "on_merge_rejected"
    PARETO_FRONT_UPDATED = "on_pareto_front_updated"
    STATE_SAVED = "on_state_saved"
    BUDGET_UPDATED = "on_budget_updated"
    ERROR = "on_error"


CALLBACKS = tuple(Callback)

# Live engine handles and local paths never cross into a receipt. ``exception``
# is kept as its type and message under ``exception`` instead.
DROPPED_FIELDS = frozenset({"state", "final_state", "trainset_loader", "run_dir"})


class ReceiptError(ValueError):
    """An upstream event could not be pinned faithfully."""


@dataclass(frozen=True, slots=True)
class UpstreamIdentity:
    package: str
    version: str
    commit: str
    source: str

    def as_json(self) -> dict[str, str]:
        return {
            "package": self.package,
            "version": self.version,
            "commit": self.commit,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class Receipt:
    cursor: int
    callback: Callback
    event: dict[str, Any]
    dropped: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "cursor": self.cursor,
            "callback": self.callback.value,
            "event": self.event,
            "dropped": list(self.dropped),
        }

    @classmethod
    def from_json(cls, raw: object) -> Receipt:
        if not isinstance(raw, dict) or set(raw) != {"cursor", "callback", "event", "dropped"}:
            raise ReceiptError("receipt_shape")
        cursor = raw["cursor"]
        if type(cursor) is not int or cursor < 0:
            raise ReceiptError("receipt_cursor")
        try:
            callback = Callback(raw["callback"])
        except ValueError as error:
            raise ReceiptError("receipt_callback_unknown") from error
        if not isinstance(raw["event"], dict) or not isinstance(raw["dropped"], list):
            raise ReceiptError("receipt_shape")
        return cls(cursor, callback, raw["event"], tuple(raw["dropped"]))


def _json_value(value: Any, path: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReceiptError(f"receipt_non_finite:{path}")
        return value
    if isinstance(value, dict):
        # Upstream keys val ids by the caller's own ids; JSON needs strings.
        return {str(key): _json_value(item, f"{path}.{key}") for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item, f"{path}[]") for item in value]
    raise ReceiptError(f"receipt_unsupported:{path}:{type(value).__name__}")


def receipt_from_event(cursor: int, callback: Callback, event: dict[str, Any]) -> Receipt:
    pinned: dict[str, Any] = {}
    dropped = []
    for key, value in event.items():
        if key in DROPPED_FIELDS or _is_sensitive_field(key):
            dropped.append(key)
        elif key == "exception":
            pinned[key] = {
                "type": type(value).__name__,
                "message": redact_receipt_payload(str(value)),
            }
        else:
            pinned[key] = redact_receipt_payload(_json_value(value, key))
    receipt = Receipt(cursor, callback, pinned, tuple(sorted(dropped)))
    json.dumps(receipt.as_json(), allow_nan=False)
    return receipt


class ReceiptRecorder:
    """An upstream ``GEPACallback`` that pins every event it receives, in order.

    ``sink`` sees each receipt as it is made, so a live consumer (the Glyph
    adapter) and the recorder observe the same cursor sequence.
    """

    def __init__(self, sink=None) -> None:
        self.receipts: list[Receipt] = []
        # Upstream ``notify_callbacks`` logs and swallows callback exceptions,
        # so failures are retained here and the caller must check them.
        self.failures: list[str] = []
        self._sink = sink

    def _record(self, callback: Callback, event: dict[str, Any]) -> None:
        try:
            receipt = receipt_from_event(len(self.receipts), callback, event)
            self.receipts.append(receipt)
            if self._sink is not None:
                self._sink(receipt)
        except Exception as error:
            self.failures.append(f"{callback.value}:{type(error).__name__}:{error}")
            raise

    def __getattr__(self, name: str):
        try:
            callback = Callback(name)
        except ValueError:
            raise AttributeError(name) from None
        return lambda event: self._record(callback, event)


def redact_receipt_payload(value: Any) -> Any:
    """Recursively drop engine/path/auth/env fields and redact inline secret values."""
    if isinstance(value, str):
        return redact(_SECRET_VALUE_RE.sub("[REDACTED]", value))[0]
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if key in DROPPED_FIELDS or _is_sensitive_field(key):
                continue
            cleaned[key] = redact_receipt_payload(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [redact_receipt_payload(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class RedactedReceiptBundle:
    """Tamper-evident, redacted gepa-ai receipt bundle with verified ledger & comparison citations."""

    schema: str
    run_id: str
    upstream: UpstreamIdentity | None
    receipts: tuple[dict[str, Any], ...]
    citations: tuple[EvidenceCitation, ...]
    decision: dict[str, Any] | None
    bundle_sha256: str

    def _unsigned_json(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "upstream": None if self.upstream is None else self.upstream.as_json(),
            "receipts": list(self.receipts),
            "citations": [citation.to_dict() for citation in self.citations],
            "decision": self.decision,
        }

    def as_json(self) -> dict[str, Any]:
        payload = self._unsigned_json()
        payload["bundle_sha256"] = self.bundle_sha256
        return payload

    @classmethod
    def from_json(cls, raw: object) -> RedactedReceiptBundle:
        if not isinstance(raw, Mapping) or raw.get("schema") != BUNDLE_SCHEMA:
            raise ReceiptError("receipt_bundle_schema")
        run_id = raw.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ReceiptError("receipt_bundle_run_id")
        raw_upstream = raw.get("upstream")
        upstream = (
            None
            if raw_upstream is None
            else UpstreamIdentity(
                package=str(raw_upstream["package"]),
                version=str(raw_upstream["version"]),
                commit=str(raw_upstream["commit"]),
                source=str(raw_upstream["source"]),
            )
        )
        raw_receipts = raw.get("receipts")
        raw_citations = raw.get("citations")
        if not isinstance(raw_receipts, list) or not isinstance(raw_citations, list):
            raise ReceiptError("receipt_bundle_shape")
        citations = tuple(EvidenceCitation.from_dict(item) for item in raw_citations)
        bundle_sha256 = raw.get("bundle_sha256")
        if not isinstance(bundle_sha256, str):
            raise ReceiptError("receipt_bundle_sha256")
        bundle = cls(
            schema=BUNDLE_SCHEMA,
            run_id=run_id,
            upstream=upstream,
            receipts=tuple(raw_receipts),
            citations=citations,
            decision=raw.get("decision"),
            bundle_sha256=bundle_sha256,
        )
        expected = canonical_sha256(bundle._unsigned_json())
        if bundle.bundle_sha256 != expected:
            raise ReceiptError("receipt_bundle_sha256_mismatch")
        return bundle


def build_redacted_receipt_bundle(
    run_id: str,
    receipts: Sequence[Receipt],
    *,
    upstream: UpstreamIdentity | None = None,
    decision: ComparisonDecision | None = None,
    ledger_excerpts: Sequence[IndexExcerpt] = (),
    extra_citations: Sequence[EvidenceCitation] = (),
) -> RedactedReceiptBundle:
    """Build a redacted, digest-signed receipt bundle with exact ledger & comparison citations."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ReceiptError("receipt_bundle_run_id")

    ordered: list[dict[str, Any]] = []
    expected_cursor: int | None = None
    for receipt in receipts:
        if expected_cursor is not None and receipt.cursor <= expected_cursor:
            raise ReceiptError("receipt_cursor_order")
        expected_cursor = receipt.cursor
        redacted_event = redact_receipt_payload(receipt.event)
        ordered.append(
            {
                "cursor": receipt.cursor,
                "callback": receipt.callback.value,
                "event": redacted_event,
                "dropped": list(receipt.dropped),
            }
        )

    citations: list[EvidenceCitation] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(citation: EvidenceCitation) -> None:
        key = (citation.role, citation.locator, citation.content_sha256)
        if key not in seen:
            seen.add(key)
            citations.append(citation)

    decision_summary: dict[str, Any] | None = None
    if decision is not None:
        verified = ComparisonDecision.from_dict(decision.to_dict())
        for citation in verified.citations:
            _add(citation)
        decision_summary = {
            "schema": verified.schema,
            "decision": verified.decision.value,
            "rationale": redact_receipt_payload(verified.rationale),
            "baseline_run_id": verified.baseline_run_id,
            "candidate_run_id": verified.candidate_run_id,
            "split": verified.split,
            "mean_delta": verified.mean_delta,
            "scored_pairs": verified.scored_pairs,
            "regressed_count": verified.regressed_count,
            "first_failing_case": (
                None if verified.first_failing_case is None else verified.first_failing_case.to_dict()
            ),
            "decision_sha256": verified.decision_sha256,
        }

    for excerpt in ledger_excerpts:
        _add(
            EvidenceCitation(
                role="ledger_excerpt",
                locator=excerpt.locator,
                content_sha256=excerpt.content_sha256,
            )
        )
    for citation in extra_citations:
        _add(citation)

    unsigned = {
        "schema": BUNDLE_SCHEMA,
        "run_id": run_id,
        "upstream": None if upstream is None else upstream.as_json(),
        "receipts": ordered,
        "citations": [citation.to_dict() for citation in citations],
        "decision": decision_summary,
    }
    json.dumps(unsigned, sort_keys=True, allow_nan=False)
    return RedactedReceiptBundle(
        schema=BUNDLE_SCHEMA,
        run_id=run_id,
        upstream=upstream,
        receipts=tuple(ordered),
        citations=tuple(citations),
        decision=decision_summary,
        bundle_sha256=canonical_sha256(unsigned),
    )
