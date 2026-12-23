"""Secret redaction for terminal diagnostics, exports and research memory.

`src/secret_shapes.rs` masks the same shapes in the output of commands. Both are tested with
`schema/secret_shapes.json`, so neither can know a shape the other misses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = ["KEY_PREFIXES", "PLAIN_KEY_PREFIXES", "SecretKind", "redact", "redact_value"]

# Prefixes of issued keys. What follows may hold `-` and `_`.
KEY_PREFIXES: Final = (
    "sk-", "sk_live_", "sk_test_", "rk_live_", "rk_test_", "pk_live_", "whsec_", "ghp_", "gho_", "ghs_", "ghu_", "ghr_", "github_pat_",
    "xoxa-", "xoxb-", "xoxp-", "xoxr-", "xoxs-", "xapp-", "glpat-", "AIza", "pypi-", "hvs.",
)
# Prefixes that ordinary names also start with (`hf_hub_download`): letters and digits only follow.
PLAIN_KEY_PREFIXES: Final = ("hf_", "npm_")


class SecretKind(StrEnum):
    PRIVATE_KEY = "private_key"
    BEARER = "bearer_token"
    ASSIGNMENT = "credential_assignment"
    PROVIDER_KEY = "provider_key"
    GITHUB_TOKEN = "github_token"
    AWS_ACCESS_KEY = "aws_access_key"
    JWT = "jwt"
    URL_PASSWORD = "url_password"
    BASIC = "basic_sign_in"
    COOKIE = "cookie"
    NETRC = "netrc_password"


@dataclass(frozen=True, slots=True)
class _Rule:
    kind: SecretKind
    pattern: re.Pattern[str]
    # Group kept verbatim before the redaction marker (the key name in an assignment).
    keep_group: int | None = None


_RULES: tuple[_Rule, ...] = (
    # A key that was cut off before its end is masked as far as it looks like one.
    _Rule(SecretKind.PRIVATE_KEY, re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|[A-Za-z0-9+/=\s\\]*)", re.DOTALL)),
    _Rule(SecretKind.URL_PASSWORD, re.compile(
        r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s/?#\"'`<>:@]*:)[^\s/?#\"'`<>]+(?=@)"), keep_group=1),
    _Rule(SecretKind.BASIC, re.compile(
        r"(?i)(\bauthorization[\\'\"]*\s*[:=]\s*[\\'\"]*basic\s+)[A-Za-z0-9+/=_-]+"), keep_group=1),
    _Rule(SecretKind.COOKIE, re.compile(
        r"(?i)(\bcookie[\\'\"]*\s*:\s*[\\'\"]*)[^\s\"'=][^\"'\n=]*=[^\"'\n]*"), keep_group=1),
    _Rule(SecretKind.NETRC, re.compile(r"(?i)(\blogin\s+\S+\s+password\s+)\S+"), keep_group=1),
    _Rule(SecretKind.BEARER, re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), keep_group=1),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{20,}")),
    _Rule(SecretKind.GITHUB_TOKEN, re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    _Rule(SecretKind.AWS_ACCESS_KEY, re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(
        r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_.-]{20})(?:" + "|".join(map(re.escape, KEY_PREFIXES)) + r")[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:" + "|".join(PLAIN_KEY_PREFIXES) + r")[A-Za-z0-9]{26,}\b")),
    _Rule(SecretKind.JWT, re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    _Rule(SecretKind.ASSIGNMENT, re.compile(
        # The name may be quoted, as in JSON, and JSON inside a JSON string escapes the quotes.
        r"(?i)(\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password|passwd)[A-Z0-9_]*(?:\\?['\"])?\s*[:=]\s*)"
        # A quoted value may hold spaces.
        r"(?!\\?['\"]?[\[<])(?:\\?\"[^\"\\\n]{8,}\\?\"|\\?'[^'\\\n]{8,}\\?'|(?:\\?['\"])?[^\s'\"]{8,}['\"]?)"), keep_group=1),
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


def redact_value(value: object) -> object:
    """VALUE with every string redacted. A string filed under a secret's name is masked whole."""
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _named(key, item) for key, item in value.items()}
    return value


_SECRET_NAME = re.compile(r"(?i)(?:api[_-]?key|secret|token|password|passwd|credential)$")


def _named(key: object, value: object) -> object:
    if isinstance(key, str) and isinstance(value, str) and value and _SECRET_NAME.search(key):
        return _marker(SecretKind.ASSIGNMENT)
    return redact_value(value)
