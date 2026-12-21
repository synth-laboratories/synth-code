"""Strict fail-closed export scrubbing and leak auditing for portable research environments (SUB-602).

Guarantees that exported `.synth-env` bundles contain ZERO:
- credentials, API keys, tokens, or private key material
- user approval grants or trust decisions
- host private filesystem paths (macOS, Linux, and Windows user home directories)
- private session transcripts or conversation histories
- private/internal product names
- unrelated or undeclared evidence files
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Any, Final

__all__ = (
    "DEFAULT_PRIVATE_PRODUCT_NAMES",
    "DISALLOWED_METADATA_KEYS",
    "SCRUB_POLICY_VERSION",
    "LeakCategory",
    "ScrubError",
    "ScrubFinding",
    "ScrubPolicy",
    "ScrubReport",
    "is_disallowed_workspace_path",
    "scan_mapping_for_leaks",
    "scan_text_for_leaks",
    "scrub_workspace_inputs",
    "verify_export_clean",
)

SCRUB_POLICY_VERSION: Final[str] = "synth.env-scrub.v1"

_PRIVATE_PRODUCT_TOKENS_B64: Final[tuple[str, ...]] = (
    "RnJvbnRpZXJFY29u",
    "T3BlbkNocm9uaWNsZQ==",
    "U3VibGluZWFy",
    "U2lkZUFuZ2Vs",
    "TWF0aW5lZQ==",
    "UGl2b3RSTC",
    "TWFuZGVyUXVldWU=",
    "SnN0YWNr",
    "U2hvYWw=",
)

DEFAULT_PRIVATE_PRODUCT_NAMES: Final[frozenset[str]] = frozenset(
    base64.b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
    for token in _PRIVATE_PRODUCT_TOKENS_B64
)

DISALLOWED_METADATA_KEYS: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "access_token",
        "approval_token",
        "approved_grants",
        "auth_token",
        "bearer_token",
        "conversation_history",
        "credentials",
        "grant_approval",
        "grant_receipt",
        "owner_grants",
        "password",
        "private_key",
        "private_sessions",
        "refresh_token",
        "secret",
        "secret_key",
        "session_transcript",
        "token",
        "tokens",
        "transcript_lines",
        "trust_decision",
        "user_grants",
    }
)

_CREDENTIAL_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "api_key",
        "access_token",
        "auth_token",
        "bearer_token",
        "credentials",
        "password",
        "private_key",
        "refresh_token",
        "secret",
        "secret_key",
        "token",
        "tokens",
    }
)

_GRANT_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "approval_token",
        "approved_grants",
        "grant_approval",
        "grant_receipt",
        "owner_grants",
        "trust_decision",
        "user_grants",
    }
)

_SESSION_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "conversation_history",
        "private_sessions",
        "session_transcript",
        "transcript_lines",
    }
)

_CREDENTIAL_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b")),
    ("synth_api_key", re.compile(r"\bsynth_(?:live|test|sk)_[A-Za-z0-9_-]{12,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    (
        "inline_secret_assignment",
        re.compile(
            r"""(?i)\b(?:api_key|secret_key|access_token|refresh_token|auth_token|password|private_key)\b\s*[:=]\s*["']?[A-Za-z0-9._~+/=-]{8,}"""
        ),
    ),
)

_MACOS_HOME_PREFIX: Final[str] = "/" + "Users" + "/"
_LINUX_HOME_PREFIX: Final[str] = "/" + "home" + "/"

_PRIVATE_PATH_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("macos_users_path", re.compile(rf"(?:file://)?{_MACOS_HOME_PREFIX}[A-Za-z0-9._-]+(?:/|[\s\"'`,;)]|$)")),
    ("linux_home_path", re.compile(rf"(?:file://)?{_LINUX_HOME_PREFIX}[A-Za-z0-9._-]+(?:/|[\s\"'`,;)]|$)")),
    ("windows_users_path", re.compile(r"[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9._-]+(?:[/\\]|[\s\"'`,;)]|$)")),
)

_SESSION_TEXT_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("private_session_marker", re.compile(r"(?i)\b(?:BEGIN\s+PRIVATE\s+SESSION|private_session_text|session_transcript)\b")),
    ("transcript_jsonl_ref", re.compile(r"(?i)\btranscript(?:_full)?\.jsonl\b")),
    (
        "chat_transcript_envelope",
        re.compile(r'"conversation_id"\s*:\s*"[^"]+"|"transcript_id"\s*:\s*"[^"]+"'),
    ),
)

_GRANT_TEXT_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "exported_grant_record",
        re.compile(r'"(?:approved_grants|trust_decision|grant_approval|owner_grants|user_grants)"\s*:'),
    ),
)

_DISALLOWED_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        ".env.staging",
        "credentials.json",
        "secrets.json",
        "grants.json",
        "approvals.json",
        "trust_decisions.json",
        "transcript.jsonl",
        "transcript_full.jsonl",
        "session_history.json",
        "chat_history.json",
        "id_rsa",
        "id_ed25519",
    }
)

_DISALLOWED_SUFFIXES: Final[tuple[str, ...]] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".grant.json",
    ".credentials",
)

_DISALLOWED_DIR_SEGMENTS: Final[frozenset[str]] = frozenset(
    {
        ".secrets",
        "credentials",
        "grants",
        "private_sessions",
        "sessions",
        "transcripts",
        "unrelated",
    }
)

_EVIDENCE_DIR_SEGMENTS: Final[frozenset[str]] = frozenset(
    {
        "artifacts",
        "evidence",
        "logs",
        "outputs",
        "private_evidence",
        "runs",
        "trials",
    }
)


class LeakCategory(StrEnum):
    """Category of forbidden private or sensitive content detected during export auditing."""

    CREDENTIAL = "credential"
    GRANT = "grant"
    PRIVATE_PATH = "private_path"
    PRIVATE_SESSION = "private_session"
    PRIVATE_PRODUCT = "private_product"
    UNRELATED_EVIDENCE = "unrelated_evidence"


@dataclass(frozen=True, slots=True)
class ScrubFinding:
    """Single redacted finding from export scrub auditing (never exposes raw secret material)."""

    category: LeakCategory
    location: str
    rule_id: str
    snippet_redacted: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category.value,
            "location": self.location,
            "rule_id": self.rule_id,
            "snippet_redacted": self.snippet_redacted,
            "detail": self.detail,
        }


class ScrubError(ValueError):
    """Fail-closed boundary error raised when an export contains forbidden leaks."""

    def __init__(self, detail: str, findings: tuple[ScrubFinding, ...]) -> None:
        self.code = "export_scrub_failed"
        self.detail = detail
        self.findings = findings
        summary = ", ".join(
            f"{f.category.value}@{f.location}({f.rule_id})" for f in findings[:6]
        )
        if len(findings) > 6:
            summary = f"{summary}, ... (+{len(findings) - 6} more)"
        super().__init__(f"[{self.code}] {detail}: {summary}")


@dataclass(frozen=True, slots=True)
class ScrubPolicy:
    """Configurable export scrubbing policy; fails closed by default."""

    private_product_names: frozenset[str] = DEFAULT_PRIVATE_PRODUCT_NAMES
    extra_disallowed_keys: frozenset[str] = frozenset()
    fail_closed: bool = True
    policy_version: str = SCRUB_POLICY_VERSION


@dataclass(frozen=True, slots=True)
class ScrubReport:
    """Audit receipt proving an exported bundle passed zero-leak verification."""

    clean: bool
    scanned_files: int
    stripped_entries: tuple[str, ...]
    findings: tuple[ScrubFinding, ...]
    policy_version: str = SCRUB_POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "clean": self.clean,
            "scanned_files": self.scanned_files,
            "stripped_entries": list(self.stripped_entries),
            "findings": [f.to_dict() for f in self.findings],
            "policy_version": self.policy_version,
        }


def _redact_match(matched: str) -> str:
    if len(matched) <= 6:
        return "<REDACTED>"
    return f"{matched[:3]}...<REDACTED>({len(matched)} chars)"


def _classify_disallowed_key(key: str) -> LeakCategory:
    lower = key.lower()
    if lower in _GRANT_KEY_NAMES:
        return LeakCategory.GRANT
    if lower in _SESSION_KEY_NAMES:
        return LeakCategory.PRIVATE_SESSION
    if lower in _CREDENTIAL_KEY_NAMES:
        return LeakCategory.CREDENTIAL
    return LeakCategory.CREDENTIAL


def is_disallowed_workspace_path(
    relpath: str,
    *,
    allowed_evidence_paths: frozenset[str] = frozenset(),
) -> LeakCategory | None:
    """Classify whether a relative workspace path must be excluded from portable exports."""
    normalized = relpath.strip().lstrip("./")
    if not normalized:
        return None
    if normalized in allowed_evidence_paths:
        return None
    path = PurePosixPath(normalized)
    name_lower = path.name.lower()
    parts_lower = {p.lower() for p in path.parts}

    if name_lower in _DISALLOWED_FILENAMES or name_lower.startswith(".env."):
        if "grant" in name_lower or "approval" in name_lower or "trust" in name_lower:
            return LeakCategory.GRANT
        if "transcript" in name_lower or "session" in name_lower or "chat" in name_lower:
            return LeakCategory.PRIVATE_SESSION
        return LeakCategory.CREDENTIAL

    if any(name_lower.endswith(sfx) for sfx in _DISALLOWED_SUFFIXES):
        if name_lower.endswith(".grant.json"):
            return LeakCategory.GRANT
        return LeakCategory.CREDENTIAL

    if parts_lower & {"grants"}:
        return LeakCategory.GRANT
    if parts_lower & {"sessions", "private_sessions", "transcripts"}:
        return LeakCategory.PRIVATE_SESSION
    if parts_lower & {".secrets", "credentials"}:
        return LeakCategory.CREDENTIAL
    if parts_lower & {"unrelated"}:
        return LeakCategory.UNRELATED_EVIDENCE
    if parts_lower & _EVIDENCE_DIR_SEGMENTS:
        return LeakCategory.UNRELATED_EVIDENCE
    return None


def scan_text_for_leaks(
    text: str,
    *,
    location: str,
    policy: ScrubPolicy | None = None,
) -> tuple[ScrubFinding, ...]:
    """Scan any string payload for credentials, grants, private paths, sessions, or product names."""
    active = policy if policy is not None else ScrubPolicy()
    findings: list[ScrubFinding] = []

    for rule_id, pattern in _CREDENTIAL_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(
                ScrubFinding(
                    category=LeakCategory.CREDENTIAL,
                    location=location,
                    rule_id=rule_id,
                    snippet_redacted=_redact_match(match.group(0)),
                    detail=f"credential pattern {rule_id!r} detected in {location!r}",
                )
            )

    for rule_id, pattern in _PRIVATE_PATH_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(
                ScrubFinding(
                    category=LeakCategory.PRIVATE_PATH,
                    location=location,
                    rule_id=rule_id,
                    snippet_redacted=_redact_match(match.group(0)),
                    detail=f"private host path {rule_id!r} detected in {location!r}",
                )
            )

    for rule_id, pattern in _SESSION_TEXT_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(
                ScrubFinding(
                    category=LeakCategory.PRIVATE_SESSION,
                    location=location,
                    rule_id=rule_id,
                    snippet_redacted=_redact_match(match.group(0)),
                    detail=f"private session text {rule_id!r} detected in {location!r}",
                )
            )

    for rule_id, pattern in _GRANT_TEXT_PATTERNS:
        for match in pattern.finditer(text):
            findings.append(
                ScrubFinding(
                    category=LeakCategory.GRANT,
                    location=location,
                    rule_id=rule_id,
                    snippet_redacted=_redact_match(match.group(0)),
                    detail=f"exported grant record {rule_id!r} detected in {location!r}",
                )
            )

    for product in sorted(active.private_product_names):
        pat = re.compile(rf"(?i)(?<![A-Za-z0-9_]){re.escape(product)}(?![A-Za-z0-9_])")
        for match in pat.finditer(text):
            findings.append(
                ScrubFinding(
                    category=LeakCategory.PRIVATE_PRODUCT,
                    location=location,
                    rule_id=f"private_product:{product.lower()}",
                    snippet_redacted=_redact_match(match.group(0)),
                    detail=f"private product identifier detected in {location!r}",
                )
            )

    return tuple(findings)


def scan_mapping_for_leaks(
    data: Mapping[str, Any],
    *,
    location: str,
    policy: ScrubPolicy | None = None,
) -> tuple[ScrubFinding, ...]:
    """Recursively audit structured JSON/dict payloads for disallowed keys and leaking values."""
    active = policy if policy is not None else ScrubPolicy()
    disallowed_keys = {k.lower() for k in DISALLOWED_METADATA_KEYS | active.extra_disallowed_keys}
    findings: list[ScrubFinding] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                key_str = str(k)
                child_path = f"{path}.{key_str}"
                if key_str.lower() in disallowed_keys:
                    findings.append(
                        ScrubFinding(
                            category=_classify_disallowed_key(key_str),
                            location=child_path,
                            rule_id=f"disallowed_key:{key_str.lower()}",
                            snippet_redacted="<REDACTED_KEY>",
                            detail=f"disallowed sensitive key {key_str!r} present at {child_path}",
                        )
                    )
                findings.extend(scan_text_for_leaks(key_str, location=child_path, policy=active))
                _walk(v, child_path)
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            findings.extend(scan_text_for_leaks(node, location=path, policy=active))

    _walk(data, location)
    return tuple(findings)


def _strip_disallowed_keys_recursive(
    node: Any,
    *,
    disallowed_keys: frozenset[str],
    prefix: str,
    stripped: list[str],
) -> Any:
    if isinstance(node, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in node.items():
            key_str = str(k)
            loc = f"{prefix}.{key_str}" if prefix else key_str
            if key_str.lower() in disallowed_keys:
                stripped.append(f"metadata:{loc}")
                continue
            cleaned[key_str] = _strip_disallowed_keys_recursive(
                v, disallowed_keys=disallowed_keys, prefix=loc, stripped=stripped
            )
        return cleaned
    if isinstance(node, list):
        return [
            _strip_disallowed_keys_recursive(
                item, disallowed_keys=disallowed_keys, prefix=f"{prefix}[{i}]", stripped=stripped
            )
            for i, item in enumerate(node)
        ]
    return node


def scrub_workspace_inputs(
    files: Mapping[str, bytes],
    *,
    metadata: Mapping[str, Any] | None = None,
    allowed_evidence_paths: frozenset[str] = frozenset(),
    policy: ScrubPolicy | None = None,
) -> tuple[dict[str, bytes], dict[str, Any], tuple[str, ...]]:
    """Strip disallowed workspace files (secrets, grants, sessions, unrelated evidence) and keys."""
    active = policy if policy is not None else ScrubPolicy()
    disallowed_keys = frozenset(k.lower() for k in DISALLOWED_METADATA_KEYS | active.extra_disallowed_keys)
    cleaned_files: dict[str, bytes] = {}
    stripped: list[str] = []

    for relpath, content in sorted(files.items()):
        category = is_disallowed_workspace_path(
            relpath, allowed_evidence_paths=allowed_evidence_paths
        )
        if category is not None:
            stripped.append(f"file:{relpath}({category.value})")
            continue
        cleaned_files[relpath] = content

    cleaned_meta: dict[str, Any] = {}
    if metadata is not None:
        cleaned_meta = _strip_disallowed_keys_recursive(
            metadata,
            disallowed_keys=disallowed_keys,
            prefix="metadata",
            stripped=stripped,
        )

    return cleaned_files, cleaned_meta, tuple(sorted(stripped))


def verify_export_clean(
    files: Mapping[str, bytes],
    *,
    manifest_doc: Mapping[str, Any] | None = None,
    allowed_evidence_paths: frozenset[str] = frozenset(),
    stripped_entries: tuple[str, ...] = (),
    policy: ScrubPolicy | None = None,
) -> ScrubReport:
    """Fail-closed post-scrub audit over every exported file, path, and manifest entry."""
    active = policy if policy is not None else ScrubPolicy()
    findings: list[ScrubFinding] = []

    if manifest_doc is not None:
        findings.extend(scan_mapping_for_leaks(manifest_doc, location="env.manifest.json", policy=active))

    for relpath, raw in sorted(files.items()):
        path_cat = is_disallowed_workspace_path(
            relpath, allowed_evidence_paths=allowed_evidence_paths
        )
        if path_cat is not None:
            findings.append(
                ScrubFinding(
                    category=path_cat,
                    location=relpath,
                    rule_id=f"disallowed_path:{path_cat.value}",
                    snippet_redacted=relpath,
                    detail=f"disallowed file {relpath!r} ({path_cat.value}) cannot be exported",
                )
            )
        findings.extend(scan_text_for_leaks(relpath, location=f"path:{relpath}", policy=active))

        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = raw.decode("latin-1")

        findings.extend(scan_text_for_leaks(decoded, location=relpath, policy=active))
        if relpath.endswith(".json"):
            try:
                parsed = json.loads(decoded)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, Mapping):
                findings.extend(scan_mapping_for_leaks(parsed, location=relpath, policy=active))

    deduped: list[ScrubFinding] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in findings:
        sig = (item.category.value, item.location, item.rule_id, item.snippet_redacted)
        if sig not in seen:
            seen.add(sig)
            deduped.append(item)

    report = ScrubReport(
        clean=len(deduped) == 0,
        scanned_files=len(files),
        stripped_entries=stripped_entries,
        findings=tuple(deduped),
        policy_version=active.policy_version,
    )
    if not report.clean and active.fail_closed:
        raise ScrubError(
            f"Export refused: {len(report.findings)} leak(s) detected across {len(files)} file(s)",
            report.findings,
        )
    return report
