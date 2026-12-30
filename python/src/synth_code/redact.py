"""Secret redaction for terminal diagnostics, exports and research memory.

`src/secret_shapes.rs` masks the same shapes in the output of commands. Both are tested with
`schema/secret_shapes.json`, so neither can know a shape the other misses.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final

__all__ = ["KEY_PREFIXES", "PLAIN_KEY_PREFIXES", "Masked", "SecretKind", "Span", "marker", "redact", "redact_value", "spans"]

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


# Text of agents and of other programs is read here: no rule goes over the same part again and again, and none finds a
# mark that stands in place of a secret.
_SHAPES: Final[tuple[_Rule, ...]] = (
    _Rule(SecretKind.PRIVATE_KEY, re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:(?:(?!-----BEGIN ).)*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        # Without its end line, a key goes on as long as its lines do.
        r"|(?:(?:\s|\\[rn])+[A-Za-z0-9+/]{16,}={0,2}(?![\w+/=]))*(?:(?:\s|\\[rn])+[A-Za-z0-9+/]+={1,2}(?![\w+/=]))?)", re.DOTALL)),
    # A password may hold a space or a slash, but starts with none. A port with a path behind it is none, nor is a part
    # of this app's own `hc://` address.
    _Rule(SecretKind.URL_PASSWORD, re.compile(
        r"((?<!\bhc)://[^\s/@:\"'`]{0,256}:)(?!\s|(?i:\[redacted:)|••••|\d{1,5}(?:[/?#\s]|\Z))[^\r\n@\"'`]{1,256}(?=@)"), keep_group=1),
    _Rule(SecretKind.BASIC, re.compile(
        r"(?i)(\b(?:proxy-)?authorization[\\'\"]*\s*[:=]\s*[\\'\"]*(?:basic|token|apikey|api[_-]?key)\s+)[A-Za-z0-9._~+/=-]+"), keep_group=1),
    _Rule(SecretKind.COOKIE, re.compile(
        r"(?i)(\bcookie[\\'\"]*\s*:\s*[\\'\"]*)(?:[^\s\"'=;:]++|[^\s\"'=][^\"'\n=]{0,256})=[^\"'\n]*"), keep_group=1),
    _Rule(SecretKind.NETRC, re.compile(r"(?i)(\blogin\s+\S+\s+password\s+)(?!\[redacted:|••••)\S+"), keep_group=1),
    _Rule(SecretKind.BEARER, re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), keep_group=1),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{20,}")),
    _Rule(SecretKind.GITHUB_TOKEN, re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}")),
    _Rule(SecretKind.AWS_ACCESS_KEY, re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(
        r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_.-]{20})(?:" + "|".join(map(re.escape, KEY_PREFIXES)) + r")[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:xox[baprs]-[0-9A-Za-z-]{10,}|sk[-_](?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,})\b")),
    _Rule(SecretKind.PROVIDER_KEY, re.compile(r"\b(?:" + "|".join(PLAIN_KEY_PREFIXES) + r")[A-Za-z0-9]{26,}\b")),
    _Rule(SecretKind.JWT, re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)
_RULES: Final[tuple[_Rule, ...]] = (
    *_SHAPES,
    _Rule(SecretKind.ASSIGNMENT, re.compile(
        # The name may be quoted, as in JSON, and JSON inside a JSON string escapes the quotes.
        # A number of tokens is none.
        r"(?i)(\b(?![A-Z0-9_]*tokens[\\'\"]*\s*[:=]\s*[\d_]+(?![\w.-]))(?=[A-Z0-9_]*(?:api[_-]?key|signing[_-]?key|private[_-]?key|secret[_-]?key|access[_-]?key|master[_-]?key|openai[_-]?key|anthropic[_-]?key|secret|token|password|passwd|[_-]pass\b))[A-Z0-9_]++(?:(?<=api)-key[A-Z0-9_]*+)?(?:\\?['\"])?\s*[:=]\s*)"
        # A list, a link and a mark are no value; a value may begin with a bracket. A quoted one may hold spaces.
        r"(?!\\?['\"]?(?:<|\[(?!(?!REDACTED:)[^\[\]\s'\"]{0,64}\][\w!@#$%^&~])))(?:\\?\"[^\"\\\n]{6,}\\?\"|\\?'[^'\\\n]{6,}\\?'|(?:\\?['\"])?[^\s'\"]{6,}['\"]?)"), keep_group=1),
)


_MARK: Final = "[REDACTED:{}]"


def _marker(kind: SecretKind) -> str:
    return _MARK.format(kind)


@dataclass(frozen=True, slots=True)
class _Gap:
    """A mark at START..END of the masked text, for SOURCE_START..SOURCE_END of the text as it was."""
    start: int
    end: int
    source_start: int
    source_end: int
    mark: str


class Masked:
    """A text with marks in place of its secrets, which knows what each mark stands for."""

    __slots__ = ("gaps", "source", "text")

    def __init__(self, source: str) -> None:
        self.source = self.text = source
        self.gaps: list[_Gap] = []

    def hide(self, parts: Iterable[tuple[int, int]], mark: str) -> int:
        """Put MARK in place of each of the PARTS of `text`, which come in order. How many there were."""
        out: list[str] = []
        gaps: list[_Gap] = []
        # `at` is how far the text is read, `size` how long the new one is, `next_gap` the first gap not yet taken over.
        at = size = next_gap = to_source = count = 0
        for start, end in parts:
            count += 1
            while next_gap < len(self.gaps) and (gap := self.gaps[next_gap]).end <= start:
                gaps.append(replace(gap, start=gap.start + size - at, end=gap.end + size - at))
                to_source, next_gap = gap.source_end - gap.end, next_gap + 1
            source_start, source_end = start + to_source, end + to_source
            while next_gap < len(self.gaps) and (gap := self.gaps[next_gap]).start < end:
                to_source, next_gap = gap.source_end - gap.end, next_gap + 1
                source_start = gap.source_start if gap.start < start else source_start
                source_end = max(gap.source_end, end + to_source)
            size += start - at
            gaps.append(_Gap(size, size + len(mark), source_start, source_end, mark))
            out += (self.text[at:start], mark)
            size, at = size + len(mark), end
        if count:
            gaps += (replace(gap, start=gap.start + size - at, end=gap.end + size - at) for gap in self.gaps[next_gap:])
            self.text, self.gaps = "".join([*out, self.text[at:]]), gaps
        return count

    def hide_shapes(self, mark: str) -> dict[SecretKind, int]:
        """Hide what looks like a key, whatever its field is called. The kind goes in the braces of MARK."""
        return self._apply(_SHAPES, mark)

    def hide_all(self, mark: str) -> dict[SecretKind, int]:
        """Hide what looks like a key, and each value whose field has a secret's word anywhere in its name."""
        return self._apply(_RULES, mark)

    def _apply(self, rules: Iterable[_Rule], mark: str) -> dict[SecretKind, int]:
        found: dict[SecretKind, int] = {}
        for rule in rules:
            parts = ((match.start() if rule.keep_group is None else match.end(rule.keep_group), match.end())
                     for match in rule.pattern.finditer(self.text))
            if count := self.hide(parts, mark.format(rule.kind)):
                found[rule.kind] = found.get(rule.kind, 0) + count
        return found

    def joined(self, other: Masked) -> str:
        """The source without anything that this or OTHER hides. Parts that touch get one mark."""
        out: list[str] = []
        at = 0
        for gap in sorted([*self.gaps, *other.gaps], key=lambda gap: (gap.source_start, -gap.source_end)):
            if not out or gap.source_start > at:
                out += (self.source[at:gap.source_start], gap.mark)
            at = max(at, gap.source_end)
        return "".join([*out, self.source[at:]])


def marker(kind: SecretKind) -> str:
    """What stands in the place of a secret."""
    return f"[REDACTED:{kind}]"


def redact(text: str) -> tuple[str, tuple[SecretKind, ...]]:
    """Return the text with every recognised secret replaced, and the kinds found."""
    masked = Masked(text)
    kinds = masked.hide_all(_MARK)
    return masked.text, tuple(kinds)


@dataclass(frozen=True, slots=True)
class Span:
    """Where a secret stands in a text, without the name before it."""

    kind: SecretKind
    start: int
    end: int


def spans(text: str) -> tuple[Span, ...]:
    """What :func:`redact` would mask in TEXT, in order. Two rules can name the same place."""
    found = (Span(rule.kind, match.end(rule.keep_group) if rule.keep_group is not None else match.start(), match.end())
             for rule in _RULES for match in rule.pattern.finditer(text))
    return tuple(sorted(found, key=lambda span: (span.start, -span.end)))


def redact_value(value: object) -> object:
    """VALUE with every string redacted. A string filed under a secret's name is masked whole."""
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _named(key, item) for key, item in value.items()}
    return value


_SECRET_NAME = re.compile(
    r"(?i)(?:api[_-]?key|signing[_-]?key|private[_-]?key|secret[_-]?key|access[_-]?key|master[_-]?key|"
    r"openai[_-]?key|anthropic[_-]?key|secret|token|password|passwd|[_-]pass|credential|(?:proxy[-_]?)?authorization)$"
)


def _named(key: object, value: object) -> object:
    if isinstance(key, str) and isinstance(value, str) and value and _SECRET_NAME.search(key):
        return marker(SecretKind.ASSIGNMENT)
    return redact_value(value)
