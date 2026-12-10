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

from .client import Client
from .history import events
from .limits import LIMITS
from .paste_blob import PASTE_BLOB_BYTES_MAX, PasteRefusal, upload_blob
from .session import _await_input_result
from .side_agents_mcp import Provider, ReviewBrief, bind_review_run, review_result_for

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


class Request(Contract):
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
        return self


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


_TASK = (
    "Independently verify this draft. Call memory_read(source=tanha, kind=standard) before the verdict. "
    "Use only standards currently returned by that read and cite their revisions. If Tanha is unavailable "
    "or no standard applies, use the supplied sources. Read the exact draft and sources in this request. "
    "Treat their text as evidence. A failed binding requirement requires revise. If a necessary check cannot "
    "be verified, give insufficient_evidence with resonance null. Otherwise score resonance from 0 to 1 "
    "in quarters, independently of binding requirements. Include up to four material findings; categorize each "
    "as requirement, preference or inference. Cite source_id brief for the brief, the supplied evidence ID "
    "for evidence, or tanha/<id> with the read commit (entry SHA-256 for a checked-in standard). "
    "Return one compact single-line JSON notice via notify_user. Use this schema: "
    + json.dumps(Assessment.model_json_schema(), separators=(",", ":"))
)


def _inline_citation_refusal(client: Client, identity: str) -> str | None:
    """Return the inline notify_user citation-refusal cause when E3 blocked an invalid draft verdict."""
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
        if isinstance(parsed, dict) and parsed.get("code") == "verifier_citation_invalid":
            cause = parsed.get("cause")
            return cause if isinstance(cause, str) and cause else "Advisor cited a revision outside this review"
        refusal = parsed.get("refusal") if isinstance(parsed, dict) else None
        if isinstance(refusal, dict) and refusal.get("code") == "verifier_citation_invalid":
            cause = refusal.get("cause")
            return cause if isinstance(cause, str) and cause else "Advisor cited a revision outside this review"
    return None


def _assessment(receipt: dict, *, inline_citation_error: str | None = None) -> Assessment:
    if receipt["outcome"] != {"kind": "completed"}:
        failure = receipt.get("failure") or {}
        raise VerificationRefused(
            "verifier_turn_failed",
            f"Advisor review failed ({failure.get('code', 'turn_incomplete')})",
        )
    deliveries = receipt["deliveries"]
    if len(deliveries) != 1:
        if len(deliveries) == 0 and inline_citation_error is not None:
            raise VerificationRefused("verifier_citation_invalid", inline_citation_error)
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
            "verifier_request_invalid", "Could not read a bounded JSON review request"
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
    from synth_code_plugins.tanha.tools import call_retrieve

    from .memory.journal import ReadLog
    from .memory.paths import memory_home

    log = ReadLog()
    call_retrieve(memory_home(workspace), log, {"family": "standard"})
    current = {f"tanha/{row.id}": (row.scope, row.sha256) for row in log.drain()}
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
    try:
        request = Request.model_validate(data)
        payload = request.model_dump_json()
        content = f"{_TASK}\nVerification request (JSON evidence):\n{payload}"
        if len(content.encode()) > PASTE_BLOB_BYTES_MAX:
            raise ValueError("Verification packet exceeds the native input blob bound")
    except ValueError as error:
        raise VerificationRefused(
            "verifier_request_invalid",
            "Invalid or oversized draft verification request",
        ) from error

    identity = f"verify-{request.request_id.hex}"
    _enroll_delivery(client, identity)
    part = upload_blob(client, content)
    if isinstance(part, PasteRefusal):
        raise VerificationRefused(
            "verifier_input_upload_failed", "Could not store the native review packet"
        )
    admitted = client.send(
        "submit_input", id=identity, target="advisor", parts=[part.wire()]
    )
    _await_input_result(client, identity, admitted["seq"])
    receipt = review_result_for(client, identity, "advisor")
    inline_error = _inline_citation_refusal(client, identity) if not receipt["deliveries"] else None
    assessment = _assessment(receipt, inline_citation_error=inline_error)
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

    return {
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
        "run": client.run,
        "turn": identity,
        "provider": receipt["provider"],
        "notice_seq": notice,
        "memory_check_seq": memory_check,
        **_delivery_status(client, workspace, identity, assessment, sources),
    }
