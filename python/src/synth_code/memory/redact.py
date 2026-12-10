"""Secret redaction applied to every memory write before it reaches disk or git."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

__all__ = ["SecretKind", "redact"]


class SecretKind(StrEnum):
    PRIVATE_KEY = "private_key"
    BEARER = "bearer_token"
    ASSIGNMENT = "credential_assignment"
    PROVIDER_KEY = "provider_key"
    GITHUB_TOKEN = "github_token"
    AWS_ACCESS_KEY = "aws_access_key"
    JWT = "jwt"


@dataclass(frozen=True, slots=True)
class _Rule:
    kind: SecretKind
    pattern: re.Pattern[str]
    # Group kept verbatim before the redaction marker (the key name in an assignment).
    keep_group: int | None = None


_RULES: tuple[_Rule, ...] = (
    _Rule(SecretKind.PRIVATE_KEY, re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)),
    _Rule(SecretKind.BEARER, re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), keep_group=1),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{20,}")),
    _Rule(SecretKind.GITHUB_TOKEN, re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    _Rule(SecretKind.AWS_ACCESS_KEY, re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    _Rule(SecretKind.JWT, re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    _Rule(SecretKind.ASSIGNMENT, re.compile(
        r"(?i)(\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password|passwd)[A-Z0-9_]*\s*[:=]\s*)"
        r"(?![\[<])['\"]?[^\s'\"]{8,}['\"]?"), keep_group=1),
)


def _marker(kind: SecretKind) -> str:
    return f"[REDACTED:{kind}]"


def redact(text: str) -> tuple[str, tuple[SecretKind, ...]]:
    """Return the text with every recognised secret replaced, and the kinds found."""
    found: list[SecretKind] = []
    for rule in _RULES:
        def substitute(match: re.Match[str], rule: _Rule = rule) -> str:
            found.append(rule.kind)
            kept = match.group(rule.keep_group) if rule.keep_group is not None else ""
            return f"{kept}{_marker(rule.kind)}"

        text = rule.pattern.sub(substitute, text)
    return text, tuple(dict.fromkeys(found))
