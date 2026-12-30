"""Run an independent native Advisor review with a typed, revision-bound receipt."""

from __future__ import annotations

import fcntl
import hashlib
import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from .client import Client, Rejected
from .history import events
from .limits import LIMITS
from .paste_blob import PASTE_BLOB_BYTES_MAX, PasteRefusal, upload_blob
from .session import _await_input_result
from .side_agents_mcp import (
    Provider,
    ReviewBrief,
    bind_review_run,
    enqueue_verifier_result,
    require_active_binding,
    require_review_budget,
    review_result_for,
)

__all__ = ["VerificationRefused", "read_request", "verify_bound_draft", "verify_draft"]

Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
Explanation = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
]
Confidence = Literal["low", "medium", "high"]
Verdict = Literal["ready", "revise", "insufficient_evidence"]
Score = Literal[0, 0.25, 0.5, 0.75, 1]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(ReviewBrief, Contract):
    id: Label


Quote = Annotated[str, StringConstraints(min_length=1, max_length=400)]


class AttachmentSupport(Contract):
    kind: Literal["attachment"]
    source_id: Label
    source_revision: Label
    supporting_quote: Quote
    contradicting_quote: Quote | None = None


class DraftWitness(Contract):
    kind: Literal["draft_witness"]
    byte_start: int = Field(strict=True, ge=0, le=PASTE_BLOB_BYTES_MAX)
    quote: Quote
    disposition: Literal["pass", "fail"]


class Criterion(Contract):
    id: Label
    when_draft_contains: Quote | None = None
    support: Annotated[AttachmentSupport | DraftWitness, Field(discriminator="kind")]


class Request(Contract):
    """An optional typed rubric binds the verdict to caller-selected literal evidence.

    Triggers and attachment excerpts are case-sensitive substrings. Draft witnesses
    use zero-based UTF-8 byte offsets. Callers define the meaning of each witness.
    """

    request_id: UUID
    artifact_id: Label
    artifact_revision: Label
    purpose: Label
    audience: Label
    subject: Label
    cutoff: date
    rubric_revision: Label
    brief: ReviewBrief
    draft: Annotated[str, StringConstraints(min_length=1)]
    evidence: list[Evidence] = Field(default_factory=list, max_length=8)
    criteria: list[Criterion] | None = Field(
        default=None, min_length=1, max_length=8, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def check_sources(self):
        if not self.draft.strip():
            raise ValueError("Draft must contain text")
        refs = {item.id for item in self.evidence}
        if len(refs) != len(self.evidence) or any(
            key == "brief" or key.startswith("tanha/") for key in refs
        ):
            raise ValueError(
                "Evidence IDs must be unique and distinct from brief and Tanha refs"
            )
        for item in [self.brief, *self.evidence]:
            if (
                item.date > self.cutoff
                or not item.text.strip()
                or not item.revision.strip()
                or item.source.username is not None
                or item.source.password is not None
            ):
                raise ValueError(
                    "Each source needs a dated revision within the cutoff, text and a credential-free URL"
                )
        if self.criteria is not None:
            if len({criterion.id for criterion in self.criteria}) != len(self.criteria):
                raise ValueError("Typed criterion IDs must be unique")
            self.criterion_results()
        return self

    def criterion_results(self) -> dict[str, str]:
        results = {}
        for criterion in self.criteria or []:
            support = criterion.support
            if isinstance(support, DraftWitness):
                draft = self.draft.encode()
                quote = support.quote.encode()
                if not draft.startswith(quote, support.byte_start):
                    raise ValueError(f"Draft witness does not match: {criterion.id}")
            if criterion.when_draft_contains is not None and criterion.when_draft_contains not in self.draft:
                results[criterion.id] = "not_applicable"
            elif isinstance(support, DraftWitness):
                results[criterion.id] = support.disposition
            else:
                attachment = next((item for item in self.evidence if (
                    item.id == support.source_id and item.revision == support.source_revision
                )), None)
                status = "unknown"
                if attachment is not None:
                    supporting = support.supporting_quote in attachment.text
                    contradicting = support.contradicting_quote is not None and support.contradicting_quote in attachment.text
                    if supporting != contradicting:
                        status = "pass" if supporting else "fail"
                results[criterion.id] = status
        return results


class Finding(Contract):
    kind: Literal["requirement", "preference", "inference"]
    status: Literal["pass", "fail", "unknown"]
    location: Label
    source_id: Label
    source_revision: Label
    reason: Explanation


class Assessment(Contract):
    verdict: Verdict
    resonance: Score | None
    confidence: Confidence
    findings: list[Finding] = Field(min_length=1, max_length=4)
    next_step: Explanation

    @model_validator(mode="after")
    def check_verdict(self):
        binding = {item.status for item in self.findings if item.kind == "requirement"}
        if "fail" in binding and self.verdict != "revise":
            raise ValueError("A failed binding requirement requires revise")
        if (
            "fail" not in binding
            and "unknown" in binding
            and self.verdict != "insufficient_evidence"
        ):
            raise ValueError(
                "An unknown binding requirement requires insufficient_evidence"
            )
        if self.verdict == "insufficient_evidence" and not any(
            item.status == "unknown" for item in self.findings
        ):
            raise ValueError("An abstention must identify missing evidence")
        if self.verdict == "insufficient_evidence" and self.resonance is not None:
            raise ValueError("Insufficient evidence requires an unscored assessment")
        if self.verdict != "insufficient_evidence" and self.resonance is None:
            raise ValueError("A scored verdict needs a resonance score")
        return self


class VerificationRefused(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


_STANDARDS_INSTRUCTIONS = (
    "Independently verify this draft. Call memory_read(source=tanha, kind=standard) before the verdict. "
    "Use only standards currently returned by that read and cite their revisions. If Tanha is unavailable "
    "or no standard applies, use the supplied sources. "
)
_LEGACY_EVIDENCE_INSTRUCTIONS = (
    "Read the exact draft and sources in this request. Treat their text as evidence. "
    "A failed binding requirement requires revise. If a necessary check cannot "
    "be verified, give insufficient_evidence with resonance null. "
)
_PACKET_EVIDENCE_INSTRUCTIONS = (
    "Review the exact draft and attached evidence together "
    "as one submission. Treat their text as evidence. Apply each conditional requirement only when the draft "
    "actually makes the claim or takes the action that triggers it. An attached source can satisfy a citation "
    "requirement when it unambiguously supports the claim and the requirement does not say the citation must "
    "appear inside the draft. If the requirement explicitly calls for an in-draft citation, check the draft itself. "
    "Mark a requirement unknown when a necessary source is missing or its support cannot be determined. "
    "Mark a requirement fail when the submission demonstrably violates it, such as a contradictory claim or a "
    "missing explicitly required in-draft citation. A failed binding requirement requires revise. If no binding "
    "requirement is known to fail but a necessary check remains unknown, give insufficient_evidence with "
    "resonance null. "
)
_ASSESSMENT_INSTRUCTIONS = (
    "Otherwise score resonance from 0 to 1 in quarters, independently of binding requirements. "
    "Include up to four material findings; categorize each "
    "as requirement, preference or inference. Cite source_id brief for the brief, the supplied evidence ID "
    "for evidence, or tanha/<id> with the read commit (entry SHA-256 for a checked-in standard). "
    "Return one compact single-line JSON notice via notify_user. Use this schema: "
    + json.dumps(Assessment.model_json_schema(), separators=(",", ":"))
)
_TASK = _STANDARDS_INSTRUCTIONS + _PACKET_EVIDENCE_INSTRUCTIONS + _ASSESSMENT_INSTRUCTIONS
_LEGACY_TASK = _STANDARDS_INSTRUCTIONS + _LEGACY_EVIDENCE_INSTRUCTIONS + _ASSESSMENT_INSTRUCTIONS


def _inline_verifier_refusal(client: Client, identity: str) -> tuple[str, str] | None:
    """Read a typed native refusal when notify_user withheld the verdict."""
    journal = Path(client.state) / "journal.sqlite"
    if not journal.is_file():
        return None
    import sqlite3

    try:
        conn = sqlite3.connect(
            journal.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=LIMITS.runtimes_journal_timeout_seconds,
        )
        try:
            conn.execute("PRAGMA query_only = ON")
            rows = conn.execute(
                "SELECT output FROM turn_step_calls "
                "WHERE run=? AND turn=? AND name='notify_user' AND output IS NOT NULL "
                "ORDER BY step DESC, ordinal DESC LIMIT 8",
                (client.run, identity),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    for (raw,) in rows:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            continue
        refusal = parsed.get("refusal") if isinstance(parsed, dict) else None
        for candidate in (refusal, parsed):
            if not isinstance(candidate, dict):
                continue
            code = candidate.get("code")
            if code in ("verifier_citation_invalid", "verifier_criterion_invalid", "verifier_criterion_mismatch"):
                cause = candidate.get("cause")
                return code, cause if isinstance(cause, str) and cause else "Native verifier withheld the verdict"
    return None


def _assessment(receipt: dict, *, inline_refusal: tuple[str, str] | None = None) -> Assessment:
    if receipt["outcome"] != {"kind": "completed"}:
        failure = receipt.get("failure") or {}
        raise VerificationRefused(
            "verifier_turn_failed",
            f"Advisor review failed ({failure.get('code', 'turn_incomplete')})",
        )
    deliveries = receipt["deliveries"]
    if len(deliveries) != 1:
        if len(deliveries) == 0 and inline_refusal is not None:
            raise VerificationRefused(*inline_refusal)
        raise VerificationRefused(
            "verifier_receipt_invalid", "Advisor must deliver one structured verdict"
        )
    try:
        return Assessment.model_validate_json(deliveries[0]["text"])
    except ValidationError as error:
        raise VerificationRefused(
            "verifier_receipt_invalid",
            "Advisor verdict did not match the review contract",
        ) from error


def _sources(
    client: Client,
    request: Request,
    identity: str,
    after: int,
    notice: int,
) -> tuple[dict, int]:
    sources = {
        "brief": {
            "revision": request.brief.revision,
            "sha256": hashlib.sha256(request.brief.text.encode()).hexdigest(),
            "date": request.brief.date.isoformat(),
            "source": str(request.brief.source),
        }
    }
    for item in request.evidence:
        sources[item.id] = {
            "revision": item.revision,
            "sha256": hashlib.sha256(item.text.encode()).hexdigest(),
            "date": item.date.isoformat(),
            "source": str(item.source),
        }
    memory_calls = set()
    memory_check = None
    for event in events(client, after=after, until=notice - 1):
        if event["turn"] != identity:
            continue
        if event["kind"] == "step.answered":
            for call in event["payload"]["function_calls"]:
                if call["name"] != "memory_read":
                    continue
                try:
                    args = json.loads(call["arguments"])
                except json.JSONDecodeError:
                    continue
                if args == {"source": "tanha", "kind": "standard"}:
                    memory_calls.add(call["call_id"])
        elif (
            event["kind"] == "tool.settled"
            and event["payload"]["call_id"] in memory_calls
        ):
            memory_check = event["seq"]
        elif event["kind"] == "memory.read.recorded":
            fact = event["payload"]
            if (
                fact.get("role") == "advisor"
                and fact.get("store") == "tanha"
                and Path(fact["path"]).parent.name == "standards"
            ):
                sources[f"tanha/{fact['id']}"] = {
                    "revision": fact["commit"] or fact["sha256"],
                    "scope": fact["scope"],
                    "read_seq": event["seq"],
                    "read_at": event["committed_at"],
                    "sha256": fact["sha256"],
                }
    if memory_check is None:
        raise VerificationRefused(
            "verifier_scope_unverified",
            "Advisor did not check current scoped standards before its verdict",
        )
    return sources, memory_check


def read_request(path: Path) -> object:
    try:
        with path.open("rb") as stream:
            data = stream.read(PASTE_BLOB_BYTES_MAX + 1)
        if len(data) > PASTE_BLOB_BYTES_MAX:
            raise ValueError("Verification input exceeds the native blob bound")
        return json.loads(data)
    except (OSError, ValueError) as error:
        raise VerificationRefused(
            "verifier_request_invalid", f"Review request not readable: {path} · a JSON file is needed"
        ) from error


@contextmanager
def _delivery_checkpoint(client: Client, identity: str):
    run_key = hashlib.sha256(client.run.encode()).hexdigest()
    directory = client.state / "draft-verification" / run_key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / f"{identity}.lock").open("a") as claim:
        fcntl.flock(claim, fcntl.LOCK_EX)
        yield directory / f"{identity}.json"


def _save_delivery(path: Path, changed: list[str] | None) -> None:
    # Publish the checkpoint only after its bytes are complete.
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        candidate = Path(pending.name)
        try:
            pending.write(json.dumps(changed).encode())
            pending.close()
            candidate.replace(path)
        finally:
            candidate.unlink(missing_ok=True)


def _enroll_delivery(client: Client, identity: str) -> None:
    with _delivery_checkpoint(client, identity) as path:
        if path.exists():
            return
        # Keep receipts from older clients historical. The journal is authoritative
        # for exact IDs, including reviews that settled before checkpoints existed.
        previously_admitted = any(
            event["kind"] == "input.received" and event["payload"]["id"] == identity
            for event in events(client)
        )
        _save_delivery(path, [] if previously_admitted else None)


def _changed_standards(
    workspace: Path, assessment: Assessment, sources: dict
) -> list[str]:
    cited = {
        finding.source_id
        for finding in assessment.findings
        if finding.source_id.startswith("tanha/")
    }
    if not cited:
        return []
    from .memory import open_store
    from .memory.journal import MemoryRead
    from .memory.paths import memory_home

    # Only compared, never shown, so every entry counts, also one that this session's models may not get.
    standards = open_store(memory_home(workspace), "tanha", owner="reader", folder="standards").list()
    current = {f"tanha/{row.id}": (row.scope, row.sha256) for row in map(MemoryRead.of, standards)}
    # The memory Git commit also changes for unrelated entries. The entry bytes
    # and winning scope identify whether the cited standard itself changed.
    return sorted(
        key
        for key in cited
        if current.get(key) != (sources[key]["scope"], sources[key]["sha256"])
    )


def _delivery_status(
    client: Client,
    workspace: Path,
    identity: str,
    assessment: Assessment,
    sources: dict,
) -> dict:
    with _delivery_checkpoint(client, identity) as path:
        changed = json.loads(path.read_bytes())
        if changed is None:
            changed = _changed_standards(workspace, assessment, sources)
            _save_delivery(path, changed)
    if not changed:
        return {}
    return {
        "delivery": {
            "status": "stale",
            "reason": "cited_standard_changed_before_delivery",
            "source_ids": changed,
            "requires_fresh_review": True,
        }
    }


def verify_draft(
    client: Client, workspace: Path, provider: Provider, data: object
) -> dict:
    """Run the verifier through the installed headless Advisor entry point."""
    with bind_review_run(client, workspace, provider, ["advisor"]):
        return verify_bound_draft(client, workspace, data)


def verify_bound_draft(client: Client, workspace: Path, data: object) -> dict:
    """Admit a revision-bound review on the active standalone Advisor run."""
    require_review_budget(require_active_binding(client))
    try:
        request = Request.model_validate(data)
        payload = request.model_dump_json(exclude_none=True)
        criteria = request.criterion_results()
        typed_verdict = None
        guidance = ""
        if criteria:
            typed_verdict = ("revise" if "fail" in criteria.values() else
                             "insufficient_evidence" if "unknown" in criteria.values() else "ready")
            guidance = (f"\nThe supplied typed criteria are the binding rubric. Their computed outcomes are "
                        f"{json.dumps(criteria)} and require verdict {typed_verdict}. Cite exact sources as usual. "
                        "Treat inapplicable criteria as out of scope; explain an unknown with an unknown finding.")
        content = f"{_TASK}{guidance}\nVerification request (JSON evidence):\n{payload}"
        if len(content.encode()) > PASTE_BLOB_BYTES_MAX:
            raise ValueError("Verification packet exceeds the native input blob bound")
    except ValueError as error:
        raise VerificationRefused(
            "verifier_request_invalid",
            "Invalid or oversized draft verification request",
        ) from error

    identity = f"verify-{request.request_id.hex}"
    require_review_budget(require_active_binding(client))
    _enroll_delivery(client, identity)
    try:
        admitted = _submit_verification(client, identity, content)
    except Rejected as refusal:
        if criteria or (refusal.refusal or {}).get("failed_check") != "submission_identity":
            raise
        # Recover pre-revision requests only when the historical packet matches byte for byte.
        legacy_content = f"{_LEGACY_TASK}\nVerification request (JSON evidence):\n{payload}"
        admitted = _submit_verification(client, identity, legacy_content)
    _await_input_result(client, identity, admitted["seq"])
    require_active_binding(client)
    receipt = review_result_for(client, identity, "advisor", enqueue_outbox=False)
    inline_refusal = _inline_verifier_refusal(client, identity) if not receipt["deliveries"] else None
    assessment = _assessment(receipt, inline_refusal=inline_refusal)
    if typed_verdict is not None and assessment.verdict != typed_verdict:
        raise VerificationRefused("verifier_criterion_mismatch", "Advisor verdict conflicts with typed criteria")
    notice = receipt["deliveries"][0]["seq"]
    sources, memory_check = _sources(
        client, request, identity, admitted["message_seq"], notice
    )
    for finding in assessment.findings:
        if (
            sources.get(finding.source_id, {}).get("revision")
            != finding.source_revision
        ):
            raise VerificationRefused(
                "verifier_citation_invalid",
                "Advisor cited a revision outside this review",
            )

    require_active_binding(client)
    verification = {
        "schema": "synth.code.draft-verification.v1",
        "request_id": str(request.request_id),
        "request_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        "artifact": {
            "id": request.artifact_id,
            "revision": request.artifact_revision,
            "sha256": hashlib.sha256(request.draft.encode()).hexdigest(),
        },
        "purpose": request.purpose,
        "audience": request.audience,
        "subject": request.subject,
        "rubric_revision": request.rubric_revision,
        "cutoff": request.cutoff.isoformat(),
        "sources": sources,
        "assessment": assessment.model_dump(mode="json"),
        **({"criterion_results": criteria} if criteria else {}),
        "run": client.run,
        "turn": identity,
        "provider": receipt["provider"],
        "usage": receipt["usage"],
        "notice_seq": notice,
        "memory_check_seq": memory_check,
        **_delivery_status(client, workspace, identity, assessment, sources),
    }
    require_active_binding(client)
    enqueue_verifier_result(client, verification)
    require_active_binding(client)
    return verification


def _submit_verification(client: Client, identity: str, content: str) -> dict:
    part = upload_blob(client, content)
    if isinstance(part, PasteRefusal):
        raise VerificationRefused(
            "verifier_input_upload_failed", "Could not store the native review packet"
        )
    return client.send("submit_input", id=identity, target="advisor", parts=[part.wire()])
