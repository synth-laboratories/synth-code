"""Chautauqua (CHQ) client & MCP bridge seam (`CHQ06`).

Reconciles the native CHQ client invariants from `cloud-community/synth-code` (`319da467c458`)
onto the v0.0.9 canonical Synth Ontology and `2026-07-28` MCP surface:
- Origin & deep-link validation (`ChautauquaOrigin`, `ChautauquaDeepLink`; Clerk hosts excluded).
- Export preview (`propose_contribution`) stripping private tracker links/keys, draft-only notes,
  absolute local paths, and credentials by default, with a lossless `RedactionReport`.
- Human-gated `public_chq` promotion (`promote_to_public_chq`) requiring `explicit_visibility_promotion=True`
  and a human `Decision` (`dec_...`, `verdict='publish'`, `decided_by_kind='human'`) bound to the
  exact `preview_digest_sha256` and `bundle_digest_sha256`, plus MRTR `input_required` prompt helper.
- Citation round-trip verification (`chq://projects/{id}@commit`, `chq://papers/{id}@v{n}`,
  `chq://claims/{id}`) and pinned related-work selection (`13bcfea10`, `5de105a24`, `3754c961d`).
- Scoped clone/branch token handoff (`c92f6d64a`, `242c2728e`, `84268f724`) using `secret://<ns>/<name>`
  references only (never raw inline tokens) with fast-forward lease validation and `in_doubt` recovery.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .chq_edition import (
    PRODUCTION_BROWSER_HOST,
    TRACKER_LABEL,
    TRACKER_REFERENCE_RE,
    RedactionReport,
    is_tracker_metadata,
)
from .limits import LIMITS
from .mcp_serve_workspace import (
    EpistemicVerdict,
    ResearchObjectKind,
    SynthEntityRef,
    VisibilityScope,
)
from .redact import Masked

__all__ = (
    "ALLOWED_SPDX_LICENSES",
    "PRODUCTION_API_HOST",
    "PRODUCTION_BROWSER_HOST",
    "BranchTokenHandoff",
    "ChautauquaBridgeError",
    "ChautauquaOrigin",
    "CitationPin",
    "ContributionPreview",
    "HumanPublishDecision",
    "PublicationReceipt",
    "RedactionReport",
    "RelatedWorkSelection",
    "build_promotion_mrtr_payload",
    "prepare_branch_handoff",
    "promote_to_public_chq",
    "propose_contribution",
    "validate_contribution_preview",
    "validate_publish_decision",
    "verify_citation_round_trip",
)

PRODUCTION_API_HOST: Final = "api.usesynth.ai"
ALLOWED_SPDX_LICENSES: Final = frozenset(
    {"CC0-1.0", "CC-BY-4.0", "CC-BY-SA-4.0", "MIT", "Apache-2.0", "CC-BY-ND-4.0"}
)
_BUNDLE_REVISION_HEX: Final = 16
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_OBJECT_ID_RE: Final = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_RESOURCE_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SECRET_REF_RE: Final = re.compile(r"^secret://[a-z0-9][a-z0-9_-]{0,47}/[a-z0-9][a-z0-9._-]{0,95}$")
_CLERK_HOST_RE: Final = re.compile(r"(?:^|\.)clerk\.(?:accounts\.dev|com|dev)$", re.IGNORECASE)
# Limit matches to token boundaries so public links and relative sources survive.
# Quoted paths may contain spaces. File URIs and UNC shares also carry local data.
_LOCAL_PATH_START: Final = r"(?:file://|[a-z]:[\\/]|\\\\|~?/(?!/))"
_LOCAL_PATH_RE: Final = re.compile(
    rf"""(?i)(?:'{_LOCAL_PATH_START}[^'\n]+'|"{_LOCAL_PATH_START}[^"\n]+"|"""
    rf"""(?<![\w./]){_LOCAL_PATH_START}[^\s"',;<>]+)"""
)
_CREDENTIAL_MARK: Final = "[stripped:credential]"
_CREDENTIAL_FIELD: Final = re.compile(r"(?:api[_-]?key|secret|token|password|passwd|credential)$")
_CREDENTIAL_RE: Final = re.compile(
    r"(?i)(?:\bbearer\s+[A-Za-z0-9._~+/=-]{8,}|\bbasic[ \t]+[A-Za-z0-9+/=-]{6,}|"
    r"\b(?:sk|rk)-[A-Za-z0-9_-]{8,}|\b(?:sk|pk|ghp|gho|ghu|ghs|ghr|pat|tok|synth)_[A-Za-z0-9_-]{8,}|"
    r"(?:api[_-]?key|token|secret|password|passwd)\s*[:=]\s*(?!\[stripped:credential\])[^\s\"',;]{6,})"
)
_CHQ_URI_RE: Final = re.compile(
    r"^chq://(?P<kind>projects|papers|claims|questions|definitions|experiments)/"
    r"(?P<id>[A-Za-z0-9_-]{1,128})(?:@(?P<pin>v[1-9][0-9]*|[0-9a-f]{40}(?:[0-9a-f]{24})?))?$"
)


class ChautauquaBridgeError(ValueError):
    """Typed fail-closed error for CHQ client & MCP bridge operations."""

    def __init__(self, code: str, message: str, *, in_doubt: bool = False) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.in_doubt = in_doubt

    def to_wire(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "cause": self.message, "in_doubt": self.in_doubt}


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256_hex(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_branch_name(branch: str) -> str:
    if not isinstance(branch, str) or not (1 <= len(branch) <= LIMITS.chq_branch_chars_max):
        raise ChautauquaBridgeError("invalid_branch", f"branch name must be 1..{LIMITS.chq_branch_chars_max} chars")
    if branch == "HEAD" or branch.startswith("-") or ".." in branch or branch.endswith("."):
        raise ChautauquaBridgeError("invalid_branch", f"unsafe git branch name {branch!r}")
    for part in branch.split("/"):
        if not part or part.startswith(".") or part.endswith(".lock"):
            raise ChautauquaBridgeError("invalid_branch", f"unsafe git branch component {part!r}")
        if not all(ch.isalnum() or ch in "._-" for ch in part):
            raise ChautauquaBridgeError("invalid_branch", f"invalid character in branch {branch!r}")
    return branch


def _validate_source_path(path: str) -> str:
    if (
        not isinstance(path, str)
        or not (1 <= len(path) <= LIMITS.chq_source_path_chars_max)
        or path.startswith("/")
        or "\\" in path
    ):
        raise ChautauquaBridgeError("invalid_source_path", f"unsafe relative source path {path!r}")
    if any(ord(ch) < 32 for ch in path):
        raise ChautauquaBridgeError("invalid_source_path", "source path contains control characters")
    for part in path.split("/"):
        if not part or part in (".", "..") or part.lower() == ".git":
            raise ChautauquaBridgeError("invalid_source_path", f"disallowed path segment {part!r}")
    return path


@dataclass(frozen=True, slots=True)
class ChautauquaOrigin:
    """Validated CHQ API and browser origin (reconciling `319da467c458`: Clerk hosts excluded)."""

    api_url: str
    browser_url: str

    @classmethod
    def create(
        cls,
        api_url: str,
        *,
        allows_loopback: bool = False,
        private_staging_browser: str | None = None,
    ) -> ChautauquaOrigin:
        parts = urlsplit(api_url)
        if parts.username or parts.password or parts.query or parts.fragment or parts.path:
            raise ChautauquaBridgeError("invalid_link", "origin URL must have scheme and host only")
        host = (parts.hostname or "").lower()
        if not host or _CLERK_HOST_RE.search(host):
            raise ChautauquaBridgeError("invalid_link", "Clerk hosts are excluded from Chautauqua origins")
        if PRODUCTION_BROWSER_HOST is None and (private_staging_browser is not None or host == PRODUCTION_API_HOST):
            raise ChautauquaBridgeError("invalid_link", "no browser origin configured for this edition")
        if private_staging_browser is not None:
            if allows_loopback or parts.scheme != "https" or parts.port is not None:
                raise ChautauquaBridgeError("invalid_link", "private staging requires https origin without port")
            web = urlsplit(private_staging_browser)
            web_host = (web.hostname or "").lower()
            if (
                web.scheme != "https"
                or not web_host
                or web.port is not None
                or web.path
                or web.query
                or web.fragment
                or web_host == host
                or _CLERK_HOST_RE.search(web_host)
            ):
                raise ChautauquaBridgeError("invalid_link", "invalid private staging browser origin")
            return cls(api_url=api_url, browser_url=private_staging_browser)
        if parts.scheme == "https" and host == PRODUCTION_API_HOST and parts.port is None:
            return cls(api_url=api_url, browser_url=f"https://{PRODUCTION_BROWSER_HOST}")
        if allows_loopback and parts.scheme == "http" and host == "127.0.0.1" and parts.port is not None:
            return cls(api_url=api_url, browser_url=api_url)
        raise ChautauquaBridgeError("invalid_link", f"unsupported Chautauqua origin {api_url!r}")

    def remote_git_url(self, project_id: str) -> str:
        parsed_uuid = UUID(project_id)
        return f"{self.api_url}/v1/chautauqua/projects/{str(parsed_uuid).lower()}/git"


@dataclass(frozen=True, slots=True)
class RelatedWorkSelection:
    """Pinned statement/source selection for CHQ related-work search (`13bcfea10`, `5de105a24`, `3754c961d`)."""

    kind: str  # "git" | "notebook"
    project: str
    revision: str
    path: str
    source_sha256: str
    selection_id: str
    term: str

    @classmethod
    def create(
        cls,
        *,
        kind: str,
        project: str,
        revision: str,
        path: str,
        source_text: str,
        selected_term: str,
        selection_id: str | None = None,
    ) -> RelatedWorkSelection:
        if kind not in ("git", "notebook"):
            raise ChautauquaBridgeError("invalid_record", f"unsupported related-work kind {kind!r}")
        if not _RESOURCE_RE.fullmatch(project):
            raise ChautauquaBridgeError("invalid_record", f"invalid project resource id {project!r}")
        if not _OBJECT_ID_RE.fullmatch(revision) or (kind == "notebook" and len(revision) != 64):
            raise ChautauquaBridgeError("invalid_record", f"invalid revision {revision!r} for {kind!r}")
        clean_path = _validate_source_path(path)
        term = " ".join(selected_term.split())
        if not (2 <= len(term.encode("utf-8")) <= LIMITS.chq_term_bytes_max) or any(ord(ch) < 32 for ch in term):
            raise ChautauquaBridgeError(
                "invalid_record", f"selected related-work term must be 2..{LIMITS.chq_term_bytes_max} printable bytes"
            )
        if term not in " ".join(source_text.split()):
            raise ChautauquaBridgeError("stale_evidence", "selected term is not present in pinned source")
        digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        return cls(
            kind=kind,
            project=project,
            revision=revision,
            path=clean_path,
            source_sha256=digest,
            selection_id=selection_id or str(uuid4()),
            term=term,
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": self.kind,
            "project": self.project,
            "revision": self.revision,
            "path": self.path,
            "source_sha256": self.source_sha256,
            "selection": self.selection_id,
            "term": self.term,
        }


@dataclass(frozen=True, slots=True)
class CitationPin:
    uri: str
    resource_kind: str
    resource_id: str
    version_or_commit: str | None
    content_digest_sha256: str
    verdict: EpistemicVerdict


def verify_citation_round_trip(
    uri: str,
    *,
    expected_digest_sha256: str,
    fetched_payload: Mapping[str, Any],
    verdict: EpistemicVerdict = EpistemicVerdict.SUPPORTS,
) -> CitationPin:
    """Parse a `chq://` citation URI and verify lossless round-trip digest binding."""
    match = _CHQ_URI_RE.fullmatch(uri)
    if match is None:
        raise ChautauquaBridgeError("invalid_citation", f"invalid chq:// citation URI {uri!r}")
    if not _SHA256_RE.fullmatch(expected_digest_sha256):
        raise ChautauquaBridgeError("invalid_citation", "expected_digest_sha256 must be 64 lowercase hex chars")
    actual_digest = _sha256_hex(dict(fetched_payload))
    if actual_digest != expected_digest_sha256:
        raise ChautauquaBridgeError(
            "citation_digest_mismatch",
            f"citation {uri!r} content digest {actual_digest} != expected {expected_digest_sha256}",
        )
    return CitationPin(
        uri=uri,
        resource_kind=match.group("kind"),
        resource_id=match.group("id"),
        version_or_commit=match.group("pin"),
        content_digest_sha256=actual_digest,
        verdict=verdict,
    )


@dataclass(frozen=True, slots=True)
class BranchTokenHandoff:
    """Scoped clone/push token handoff using `secret://` references only (`c92f6d64a`, `242c2728e`)."""

    project_id: str
    remote_url: str
    branch: str
    commit: str
    previous_commit: str | None
    read_token_ref: str
    push_token_ref: str | None
    lease_spec: str

    def to_wire(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "remote_url": self.remote_url,
            "branch": self.branch,
            "commit": self.commit,
            "previous_commit": self.previous_commit,
            "read_token_ref": self.read_token_ref,
            "push_token_ref": self.push_token_ref,
            "lease_spec": self.lease_spec,
        }


def prepare_branch_handoff(
    *,
    origin: ChautauquaOrigin,
    project_id: str,
    branch: str,
    commit: str,
    read_token_ref: str,
    push_token_ref: str | None = None,
    previous_commit: str | None = None,
    is_fast_forward: bool = True,
) -> BranchTokenHandoff:
    """Validate and assemble a scoped CHQ clone/push branch handoff without raw inline secrets."""
    remote_url = origin.remote_git_url(project_id)
    clean_branch = _validate_branch_name(branch)
    if not _OBJECT_ID_RE.fullmatch(commit):
        raise ChautauquaBridgeError("invalid_record", f"invalid git commit {commit!r}")
    if previous_commit is not None and not _OBJECT_ID_RE.fullmatch(previous_commit):
        raise ChautauquaBridgeError("invalid_record", f"invalid previous git commit {previous_commit!r}")
    if not _SECRET_REF_RE.fullmatch(read_token_ref):
        raise ChautauquaBridgeError(
            "inline_secret_refused",
            "read_token_ref must be a secret://<ns>/<name> reference, never an inline token",
        )
    if push_token_ref is not None:
        if not _SECRET_REF_RE.fullmatch(push_token_ref):
            raise ChautauquaBridgeError(
                "inline_secret_refused",
                "push_token_ref must be a secret://<ns>/<name> reference, never an inline token",
            )
        if push_token_ref == read_token_ref:
            raise ChautauquaBridgeError(
                "token_scope_violation",
                "paired push verification requires an independent read_token_ref separate from push_token_ref",
            )
        if not is_fast_forward:
            raise ChautauquaBridgeError("non_fast_forward", "refusing non-fast-forward push handoff")
    lease = f"--force-with-lease=refs/heads/{clean_branch}:{previous_commit or ''}"
    return BranchTokenHandoff(
        project_id=str(UUID(project_id)).lower(),
        remote_url=remote_url,
        branch=clean_branch,
        commit=commit,
        previous_commit=previous_commit,
        read_token_ref=read_token_ref,
        push_token_ref=push_token_ref,
        lease_spec=lease,
    )


# ---------------------------------------------------------------------------
# `propose_contribution` dry-run preview & human-gated `public_chq` promotion
# ---------------------------------------------------------------------------

def _scrub_text(text: str, counts: dict[str, int]) -> str:
    def _sub(pattern: re.Pattern[str], label: str, key: str, value: str) -> str:
        cleaned, matches = pattern.subn(label, value)
        counts[key] += matches
        return cleaned

    masked = Masked(_sub(_CREDENTIAL_RE, _CREDENTIAL_MARK, "credentials", text))
    counts["credentials"] += sum(masked.hide_all(_CREDENTIAL_MARK).values())
    out = _sub(TRACKER_REFERENCE_RE, TRACKER_LABEL, "tracker", masked.text)
    out = _sub(_LOCAL_PATH_RE, "[stripped:local_path]", "local_paths", out)
    return out


def _omit_record(record: Mapping[str, Any], counts: dict[str, int]) -> bool:
    visibility = record.get("visibility", VisibilityScope.WORKSPACE.value)
    if isinstance(visibility, Mapping):
        visibility = visibility.get("visibility")
    if not isinstance(visibility, str) or visibility not in tuple(VisibilityScope):
        raise ChautauquaBridgeError("invalid_visibility", "unknown contribution visibility")
    if (
        visibility == VisibilityScope.PRIVATE_LOCAL
        or str(record.get("note_kind")).strip().casefold() == "draft"
        or str(record.get("state")).strip().casefold() == "draft"
    ):
        counts["drafts"] += 1
        return True
    return False


def _scrub_records(
    records: Sequence[Mapping[str, Any]], counts: dict[str, int], *, require_visibility: bool,
) -> tuple[dict[str, Any], ...]:
    cleaned = []
    for record in records:
        if not isinstance(record, Mapping):
            raise ChautauquaBridgeError("invalid_record", "contribution records must be objects")
        if require_visibility and "visibility" not in record:
            raise ChautauquaBridgeError("invalid_visibility", "contribution item requires explicit visibility")
        if not _omit_record(record, counts):
            cleaned.append(_scrub_value(record, counts))
    return tuple(cleaned)


def _scrub_value(value: Any, counts: dict[str, int]) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, counts)
    if isinstance(value, (list, tuple)):
        return [
            _scrub_value(item, counts)
            for item in value
            if not isinstance(item, Mapping) or not _omit_record(item, counts)
        ]
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        if not all(isinstance(key, str) for key in value):
            raise ChautauquaBridgeError("invalid_record", "contribution fields require string keys")
        for k, v in sorted(value.items()):
            field = k.strip().casefold()
            if is_tracker_metadata(field) or field.endswith(("_issue_key", "_tracker_url", "_tracker_key")):
                counts["tracker"] += 1
                continue
            if field in {"private_notes", "draft_notes", "local_path", "local_workspace_path"}:
                counts["local_paths" if "path" in field else "drafts"] += 1
                continue
            if isinstance(v, Mapping) and _omit_record(v, counts):
                continue
            clean_key = _scrub_text(k, counts)
            if clean_key in cleaned:
                raise ChautauquaBridgeError("invalid_record", "redacted contribution keys conflict")
            if _CREDENTIAL_FIELD.search(field) and isinstance(v, str) and v:
                counts["credentials"] += int(v != _CREDENTIAL_MARK)
                cleaned[clean_key] = _CREDENTIAL_MARK
            else:
                cleaned[clean_key] = _scrub_value(v, counts)
        return cleaned
    return value


@dataclass(frozen=True, slots=True)
class ContributionPreview:
    """Dry-run redacted CHQ export preview (`propose_contribution`)."""

    contribution_ref: SynthEntityRef
    title: str
    summary: str
    license_spdx: str
    source_visibility: VisibilityScope
    target_visibility: VisibilityScope
    bundle_items: tuple[dict[str, Any], ...]
    attribution: tuple[dict[str, Any], ...]
    redaction_report: RedactionReport
    bundle_digest_sha256: str
    preview_digest_sha256: str
    dry_run: bool = True

    def to_wire(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "contribution_ref": self.contribution_ref.to_wire(),
            "title": self.title,
            "summary": self.summary,
            "license_spdx": self.license_spdx,
            "source_visibility": self.source_visibility.value,
            "target_visibility": self.target_visibility.value,
            "bundle_items": [dict(item) for item in self.bundle_items],
            "attribution": [dict(item) for item in self.attribution],
            "redaction_report": self.redaction_report.to_wire(),
            "bundle_digest_sha256": self.bundle_digest_sha256,
            "preview_digest_sha256": self.preview_digest_sha256,
        }


def propose_contribution(
    *,
    contribution_id: str,
    title: str,
    summary: str,
    license_spdx: str,
    items: Sequence[Mapping[str, Any]],
    attribution: Sequence[Mapping[str, Any]],
    source_visibility: VisibilityScope = VisibilityScope.WORKSPACE,
    target_visibility: VisibilityScope = VisibilityScope.PUBLIC_CHQ,
) -> ContributionPreview:
    """Build a dry-run CHQ contribution preview, stripping private tracker/draft/path/secret data by default."""
    ref = SynthEntityRef(entity_id=contribution_id, kind=ResearchObjectKind.CONTRIBUTION.value, revision=1)
    if license_spdx not in ALLOWED_SPDX_LICENSES:
        raise ChautauquaBridgeError(
            "public_redistribution_not_established",
            f"license_spdx {license_spdx!r} is not in allowed CHQ licenses",
        )
    counts = {"tracker": 0, "drafts": 0, "local_paths": 0, "credentials": 0}
    sanitized_items = _scrub_records(items, counts, require_visibility=True)
    clean_title = _scrub_text(title.strip(), counts)
    clean_summary = _scrub_text(summary.strip(), counts)
    clean_attr = _scrub_records(attribution, counts, require_visibility=False)
    if not clean_attr or not all(clean_attr):
        raise ChautauquaBridgeError("missing_attribution", "CHQ contribution requires public attribution")
    report = RedactionReport.from_counts(counts)
    bundle_digest = _sha256_hex(
        {"items": sanitized_items, "attribution": list(clean_attr), "license_spdx": license_spdx}
    )
    preview_digest = _sha256_hex(
        {
            "contribution_ref": ref.to_wire(),
            "title": clean_title,
            "summary": clean_summary,
            "license_spdx": license_spdx,
            # The original digest contract uses an implicit workspace source.
            **(
                {"source_visibility": source_visibility.value} if source_visibility != VisibilityScope.WORKSPACE else {}
            ),
            "target_visibility": target_visibility.value,
            "bundle_digest_sha256": bundle_digest,
        }
    )
    return ContributionPreview(
        contribution_ref=ref,
        title=clean_title,
        summary=clean_summary,
        license_spdx=license_spdx,
        source_visibility=source_visibility,
        target_visibility=target_visibility,
        bundle_items=sanitized_items,
        attribution=clean_attr,
        redaction_report=report,
        bundle_digest_sha256=bundle_digest,
        preview_digest_sha256=preview_digest,
        dry_run=True,
    )


@dataclass(frozen=True, slots=True)
class HumanPublishDecision:
    """Durable `Decision` (`dec_...`) record authorizing `public_chq` visibility promotion."""

    decision_id: str
    verdict: str
    decided_by_kind: str
    decided_by_id: str
    approved_preview_digest_sha256: str
    approved_bundle_digest_sha256: str
    rationale: str


@dataclass(frozen=True, slots=True)
class PublicationReceipt:
    contribution_ref: SynthEntityRef
    decision_ref: SynthEntityRef
    visibility: VisibilityScope
    bundle_digest_sha256: str
    preview_digest_sha256: str
    license_spdx: str
    approved_at_utc: str

    def to_wire(self) -> dict[str, Any]:
        return {
            "ok": True,
            "contribution_ref": self.contribution_ref.to_wire(),
            "decision_ref": self.decision_ref.to_wire(),
            "visibility": self.visibility.value,
            "bundle_digest_sha256": self.bundle_digest_sha256,
            "preview_digest_sha256": self.preview_digest_sha256,
            "license_spdx": self.license_spdx,
            "approved_at_utc": self.approved_at_utc,
            "status": "approved_locally",
            "published": False,
        }


def build_promotion_mrtr_payload(preview: ContributionPreview, *, request_state: str) -> dict[str, Any]:
    """Build a stateless `2026-07-28` MRTR `input_required` payload for human `public_chq` confirmation."""
    revision = preview.bundle_digest_sha256[:_BUNDLE_REVISION_HEX]
    return {
        "resultType": "input_required",
        "requestState": request_state,
        "operationDigestSha256": preview.preview_digest_sha256,
        "revision": f"bundle:{revision}",
        "inputRequests": [
            {
                "id": "confirm_public_chq",
                "kind": "decision",
                "prompt": (
                    f"Approve publishing {preview.contribution_ref.entity_id} ({preview.title}) "
                    f"to public_chq under {preview.license_spdx}? "
                    f"(bundle={revision})"
                ),
                "required": True,
            }
        ],
    }


def validate_contribution_preview(preview: ContributionPreview) -> None:
    """Rebuild the approved content and refuse any change, including additional redaction."""
    if preview.dry_run is not True or preview.target_visibility is not VisibilityScope.PUBLIC_CHQ:
        raise ChautauquaBridgeError("visibility_escalation_denied", "expected a public_chq dry-run preview")
    rebuilt = propose_contribution(
        contribution_id=preview.contribution_ref.entity_id,
        title=preview.title,
        summary=preview.summary,
        license_spdx=preview.license_spdx,
        items=preview.bundle_items,
        attribution=preview.attribution,
        source_visibility=preview.source_visibility,
        target_visibility=preview.target_visibility,
    )
    if (
        rebuilt.bundle_items != preview.bundle_items
        or rebuilt.attribution != preview.attribution
        or rebuilt.bundle_digest_sha256 != preview.bundle_digest_sha256
    ):
        raise ChautauquaBridgeError("stale_bundle_digest", "contribution bundle requires a new preview")
    if (
        rebuilt.contribution_ref != preview.contribution_ref
        or rebuilt.title != preview.title
        or rebuilt.summary != preview.summary
        or rebuilt.preview_digest_sha256 != preview.preview_digest_sha256
    ):
        raise ChautauquaBridgeError("stale_preview_digest", "contribution requires a new preview")


def validate_publish_decision(
    preview: ContributionPreview,
    decision: HumanPublishDecision,
    *,
    explicit_visibility_promotion: bool,
) -> SynthEntityRef:
    """Gate `public_chq` publication on explicit visibility promotion and a human `Decision`."""
    decision_ref = SynthEntityRef(entity_id=decision.decision_id, kind=ResearchObjectKind.DECISION.value, revision=1)
    if explicit_visibility_promotion is not True:
        raise ChautauquaBridgeError(
            "visibility_escalation_denied",
            "promoting to public_chq requires explicit_visibility_promotion=True",
        )
    if decision.decided_by_kind != "human":
        raise ChautauquaBridgeError(
            "human_decision_required",
            f"public_chq promotion requires decided_by_kind='human', got {decision.decided_by_kind!r}",
        )
    if decision.verdict != "publish":
        raise ChautauquaBridgeError(
            "invalid_publish_verdict",
            f"public_chq promotion requires verdict='publish', got {decision.verdict!r}",
        )
    if not decision.decided_by_id.strip() or not decision.rationale.strip():
        raise ChautauquaBridgeError("invalid_decision", "human publish decision requires decided_by_id and rationale")
    if decision.approved_preview_digest_sha256 != preview.preview_digest_sha256:
        raise ChautauquaBridgeError(
            "stale_preview_digest",
            "human decision preview digest does not match current contribution preview",
        )
    if decision.approved_bundle_digest_sha256 != preview.bundle_digest_sha256:
        raise ChautauquaBridgeError(
            "stale_bundle_digest",
            "human decision bundle digest does not match current contribution bundle",
        )
    if preview.license_spdx not in ALLOWED_SPDX_LICENSES:
        raise ChautauquaBridgeError("public_redistribution_not_established", "disallowed license on promotion")
    return decision_ref


def promote_to_public_chq(
    preview: ContributionPreview,
    decision: HumanPublishDecision,
    *,
    explicit_visibility_promotion: bool,
) -> PublicationReceipt:
    """Return local approval only. Publication requires separate durable readback."""
    decision_ref = validate_publish_decision(
        preview, decision, explicit_visibility_promotion=explicit_visibility_promotion
    )
    validate_contribution_preview(preview)
    return PublicationReceipt(
        contribution_ref=preview.contribution_ref,
        decision_ref=decision_ref,
        visibility=VisibilityScope.PUBLIC_CHQ,
        bundle_digest_sha256=preview.bundle_digest_sha256,
        preview_digest_sha256=preview.preview_digest_sha256,
        license_spdx=preview.license_spdx,
        approved_at_utc=_utc_now(),
    )
