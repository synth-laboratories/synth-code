"""Pure-stdlib secret redaction and ANSI-safe display clipping for TracePress."""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = ("clip_text", "redact_text", "sanitize_display")


@dataclass(frozen=True, slots=True)
class _SecretRule:
    kind: str
    pattern: re.Pattern[str]
    keep_group: int | None = None


_SECRET_RULES: tuple[_SecretRule, ...] = (
    _SecretRule(
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    _SecretRule(
        "bearer_token",
        re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"),
        keep_group=1,
    ),
    _SecretRule(
        "provider_key",
        re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{20,}"),
    ),
    _SecretRule(
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
    ),
    _SecretRule("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    _SecretRule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    _SecretRule(
        "credential_assignment",
        re.compile(
            r"(?i)(\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password|passwd)[A-Z0-9_]*\s*[:=]\s*)"
            r"(?![\[<])['\"]?[^\s'\",}]{8,}['\"]?"
        ),
        keep_group=1,
    ),
)
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x1b\x9b\x9d]")


def redact_text(value: str) -> tuple[str, tuple[str, ...]]:
    """Replace recognized secrets with typed markers and return discovered secret kinds."""
    found: list[str] = []
    out = value
    for rule in _SECRET_RULES:

        def _replace(match: re.Match[str], current: _SecretRule = rule) -> str:
            found.append(current.kind)
            prefix = match.group(current.keep_group) if current.keep_group is not None else ""
            return f"{prefix}[REDACTED:{current.kind}]"

        out = rule.pattern.sub(_replace, out)
    return out, tuple(dict.fromkeys(found))


def sanitize_display(value: str) -> str:
    """Strip ANSI escape sequences and non-printable control characters for display."""
    cleaned = _ANSI_RE.sub("", value)
    return "".join(
        " " if ch in ("\r", "\n", "\t") else ch
        for ch in cleaned
        if ch in ("\r", "\n", "\t") or (ord(ch) >= 32 and not (127 <= ord(ch) <= 159))
    )


def clip_text(value: str, limit: int) -> str:
    single = sanitize_display(value).strip()
    if len(single) <= limit:
        return single
    if limit <= 1:
        return "…"[:limit]
    return single[: limit - 1].rstrip() + "…"
