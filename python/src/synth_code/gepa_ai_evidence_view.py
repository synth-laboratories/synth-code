"""Polished upstream gepa-ai evidence view models, TUI renderer, and Glyph payloads (SUB-327).

Wraps upstream ``gepa-ai`` optimization outputs — compatible with
:mod:`synth_code.gepa_ai_receipts`, :mod:`synth_code.gepa_ai_glyph`,
:mod:`synth_code.gepa_ai_state`, :mod:`synth_code.hillclimb_evidence`, and
:mod:`synth_code.paired_comparison` — into deterministic, pure-stdlib views:

- Exact upstream producer, package/version/commit/source, and plugin version provenance.
- Candidate iteration progression, parent lineage (including multi-parent merges),
  Pareto-frontier membership, and matched-slice / same-eval paired delta vs baseline
  (failing closed with :class:`GepaSliceMismatchError` on mismatched slices, splits,
  evaluator digests, input digests, case sets, or seed sets).
- Verifier receipt SHA-256 links (bundles, paired comparison decisions, read-only SQLite
  ledger citations, and per-iteration receipt digests).
- Transparent denominator accounting: failed, invalid, and skipped candidates are ALWAYS
  retained in ``iterations``, ``failed_or_skipped``, ``total_iterations``, and
  ``total_proposals`` — never hidden from the denominator.
- Deep recursive credential/secret scrubbing that is ``PrivacyError``-safe on nested
  credentials (nested dicts, ``name``/``key``/``header`` + ``value`` pairs, 2-tuples,
  embedded JSON strings, split text fragments, auth headers, provider keys, bearer tokens,
  private keys, JWTs, env assignments, home paths, and high-entropy secrets).

Pure Python standard library implementation — zero third-party or network dependencies.
"""

from __future__ import annotations

import difflib
import json
import math
import re
import textwrap
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from .gepa_ai_glyph import GepaAiFold, HeldOut, candidate_key, proposal_key
from .gepa_ai_receipts import (
    BUNDLE_SCHEMA,
    Callback,
    Receipt,
    RedactedReceiptBundle,
    UpstreamIdentity,
)
from .paired_comparison import (
    CohortMismatchError,
    ComparisonDecision,
    EvaluationRun,
    EvidenceCitation,
    MismatchReason,
    canonical_json_bytes,
    canonical_sha256,
    compare_paired_runs,
    validate_cohort_parity,
)

__all__ = [
    "DEFAULT_PLUGIN_ID",
    "DEFAULT_PLUGIN_VERSION",
    "DEFAULT_SYNTH_API",
    "GEPA_EVIDENCE_SCHEMA",
    "GEPA_GLYPH_SCHEMA",
    "GEPA_GLYPH_VIEW_ID",
    "GepaCandidateIteration",
    "GepaCandidateStatus",
    "GepaEvalSlice",
    "GepaEvidenceError",
    "GepaEvidenceSummary",
    "GepaPrivacyError",
    "GepaProvenance",
    "GepaSliceMismatchError",
    "PairedDeltaSummary",
    "SliceMismatchReason",
    "VerifierReceiptLink",
    "assert_privacy_safe",
    "build_gepa_evidence_view",
    "build_gepa_glyph_payload",
    "canonical_json_bytes",
    "canonical_sha256",
    "is_valid_sha256",
    "render_gepa_evidence_tui",
    "scrub_gepa_payload",
]

GEPA_EVIDENCE_SCHEMA = "synth.gepa-ai-evidence-view.v1"
GEPA_GLYPH_SCHEMA = "synth.glyph.gepa-ai-evidence.v1"
GEPA_GLYPH_VIEW_ID = "gepa-ai-evidence"

DEFAULT_PLUGIN_ID = "gepa-ai"
DEFAULT_PLUGIN_VERSION = "0.1.0"
DEFAULT_SYNTH_API = 1

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_EPSILON = 1e-12
_MIN_TUI_WIDTH = 40
_MAX_DIFF_LINES = 16
_MAX_DIFF_CHARS = 180
_MAX_FEEDBACK_ITEMS = 8
_MAX_FEEDBACK_CHARS = 240
_MAX_REASON_CHARS = 320
_MAX_SCRUB_DEPTH = 64

# ---------------------------------------------------------------------------
# Privacy / secret scrubbing rules (pure stdlib, PrivacyError-safe)
# ---------------------------------------------------------------------------

_AUTH_KEYS = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "api_key",
        "x_api_key",
        "x_auth_token",
        "x_access_token",
        "access_token",
        "auth_token",
        "refresh_token",
        "bearer_token",
        "api_token",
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
        "auth",
        "session_token",
        "id_token",
        "signing_key",
        "webhook_secret",
    }
)
_ENV_KEYS = frozenset(
    {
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
_HOST_KEYS = frozenset({"host", "hostname", "peer_host", "server_hostname"})
_ENGINE_DROPPED_KEYS = frozenset({"state", "final_state", "trainset_loader", "run_dir"})

_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
    r".*?"
    r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----",
    re.DOTALL,
)
_PRIVATE_KEY_HEADER_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
)
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:"
    + r"sk-(?:proj-|ant-api\d+-|svcacct-)?[A-Za-z0-9_-]{12,}|"
    + r"(?:pk|rk)-(?:[A-Za-z0-9_-]{2,}-)?[A-Za-z0-9_-]{16,}|"
    + r"(?:gh[pousr]_|github_pat_|glpat-|hf_|npm_|pypi-)[A-Za-z0-9_-]{16,}|"
    + r"(?:AK" + r"IA|ASIA)[A-Z0-9]{16}|"
    + r"AIza[A-Za-z0-9_-]{35}|"
    + r"(?:xox[baprs]-|sk_(?:live|test)_|rk_live_)[A-Za-z0-9_-]{10,}"
    + r")\b"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{4,}=*")
_URL_USERINFO_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s@]+)@")
_X_ACCESS_TOKEN_RE = re.compile("x-access" + r"-token:[^@\s]+", re.IGNORECASE)
_AUTH_HEADER_INLINE_RE = re.compile(
    r"(?im)\b(?:authorization|proxy-authorization|x-api-key|x-auth-token|"
    r"x-access-token|cookie|set-cookie)[\s\"']*:[\s\"']*[^\s\"'\]};,]+"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_CREDENTIAL_ASSIGN_RE = re.compile(
    r"(?i)\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password|passwd)[A-Z0-9_]*\s*[:=]\s*"
    r"(?![\[<])['\"]?[^\s'\",;\]}]+['\"]?"
)
_ENV_ASSIGNMENT_RE = re.compile(r"(?m)(?:^|[\s;])(?:export\s+)?[A-Z_][A-Z_0-9]{1,}=\S+")
_HOME_PATH_RE = re.compile(
    r"(?i)(?:/(?:home|users)/[^\s/\"'<>]+(?:/[^\s\"'<>]*)?|"
    r"/root/[^\s\"'<>]+|"
    r"[a-z]:[\\/]users[\\/][^\s\"'<>]+|"
    r"(?<![\w/])~/[^\s\"'<>]+)"
)
_HOST_TLD_RE = re.compile(
    r"(?i)\b(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:ai|app|biz|cloud|co|com|corp|dev|edu|example|gov|info|int|internal|"
    r"intranet|invalid|io|lan|local|localhost|net|org|tech|test|uk|us)(?![\w-]|\.[a-z0-9])"
)
_NETWORK_URL_RE = re.compile(r"(?i)\b(?:https?|ssh|wss?|ftp)://[^\s\"'<>]+")
_NETWORK_HOST_FIELD_RE = re.compile(
    r"(?i)\b(?:hostname|host)\s*[:=]\s*[\"']?(?:[a-z0-9][a-z0-9.-]*|\[[a-f0-9:]+\])"
)
_HIGH_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9_+/-]{24,}={0,2}")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\Z")


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _sensitive_key_category(key: str, *, scrub_hosts: bool = False) -> str | None:
    norm = _normalize_key(key)
    if norm in _AUTH_KEYS:
        return "auth_header"
    if norm in _ENV_KEYS:
        return "env_values"
    if norm in _ENGINE_DROPPED_KEYS:
        return "engine_field"
    if scrub_hosts and norm in _HOST_KEYS:
        return "hostname"
    return None


def _shannon_entropy(token: str) -> float:
    if not token:
        return 0.0
    counts = Counter(token)
    length = len(token)
    return math.log2(length) - sum(n * math.log2(n) for n in counts.values()) / length


def _is_high_entropy_secret(token: str) -> bool:
    if len(token) < 24:
        return False
    if _UUID_RE.fullmatch(token):
        return False
    if _HEX64_RE.fullmatch(token):
        return False
    return _shannon_entropy(token) >= 4.25


def _sanitize_vcs_source(source: str, *, shareable: bool) -> tuple[str, tuple[str, ...]]:
    """Scrub credentials from a VCS/package source; normalize URLs when ``shareable=True``."""
    found: list[str] = []
    text = _ANSI_ESCAPE_RE.sub("", source)
    text = _CONTROL_CHARS_RE.sub(" ", text).strip()
    if not text:
        return "unavailable", ()

    if _X_ACCESS_TOKEN_RE.search(text):
        found.append("url_credential")
        text = _X_ACCESS_TOKEN_RE.sub("[REDACTED]", text)
    if _URL_USERINFO_RE.search(text):
        found.append("url_credential")
        text = _URL_USERINFO_RE.sub(r"\1", text)
    if _HOME_PATH_RE.search(text):
        found.append("home_path")
        text = _HOME_PATH_RE.sub("[REDACTED:home_path]", text)

    parsed = urlsplit(text)
    if parsed.scheme.lower() in {"http", "https", "ssh", "git", "git+https", "git+ssh"} and parsed.netloc:
        if shareable:
            repo_path = parsed.path.strip("/").removesuffix(".git")
            if repo_path and not _HOME_PATH_RE.search("/" + repo_path):
                # Strip any leftover secrets inside the repo path segments.
                cleaned_path, path_cats = _scrub_string(repo_path, scrub_hosts=True)
                found.extend(path_cats)
                return f"vcs:{cleaned_path}", tuple(dict.fromkeys(found))
            found.append("hostname")
            return "[REDACTED:url]", tuple(dict.fromkeys(found))
        # Non-shareable mode keeps host+path without userinfo credentials.
        host_only = parsed.netloc.rsplit("@", 1)[-1]
        rebuilt = f"{parsed.scheme}://{host_only}{parsed.path}"
        return rebuilt, tuple(dict.fromkeys(found))

    scrubbed, cats = _scrub_string(text, scrub_hosts=shareable)
    found.extend(cats)
    return scrubbed, tuple(dict.fromkeys(found))


def _scrub_string(value: str, *, scrub_hosts: bool = False) -> tuple[str, tuple[str, ...]]:
    """Scrub inline secrets, embedded JSON credentials, and control characters from a string."""
    found: list[str] = []
    text = _ANSI_ESCAPE_RE.sub("", value)
    text = _CONTROL_CHARS_RE.sub(" ", text)

    # Handle embedded JSON objects/arrays inside strings (a known PrivacyError vector).
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            embedded = json.loads(stripped)
        except json.JSONDecodeError:
            embedded = None
        if isinstance(embedded, (dict, list)):
            cleaned_obj, nested_cats = _scrub_value(embedded, scrub_hosts=scrub_hosts, depth=1)
            if nested_cats:
                found.extend(nested_cats)
                text = json.dumps(cleaned_obj, sort_keys=True, separators=(",", ":"), allow_nan=False)

    replacements: tuple[tuple[str, re.Pattern[str], str], ...] = (
        ("private_key", _PRIVATE_KEY_BLOCK_RE, "[REDACTED:private_key]"),
        ("private_key", _PRIVATE_KEY_HEADER_RE, "[REDACTED:private_key]"),
        ("provider_key", _PROVIDER_KEY_RE, "[REDACTED:provider_key]"),
        ("bearer_token", _BEARER_RE, "[REDACTED:bearer_token]"),
        ("url_credential", _X_ACCESS_TOKEN_RE, "[REDACTED:url_credential]"),
        ("auth_header", _AUTH_HEADER_INLINE_RE, "[REDACTED:auth_header]"),
        ("jwt", _JWT_RE, "[REDACTED:jwt]"),
        ("credential_assignment", _CREDENTIAL_ASSIGN_RE, "[REDACTED:credential]"),
        ("env_values", _ENV_ASSIGNMENT_RE, " [REDACTED:env_assignment]"),
        ("home_path", _HOME_PATH_RE, "[REDACTED:home_path]"),
    )
    if _URL_USERINFO_RE.search(text):
        found.append("url_credential")
        text = _URL_USERINFO_RE.sub(r"\1[REDACTED:url_credential]@", text)

    for category, pattern, marker in replacements:
        if pattern.search(text):
            found.append(category)
            text = pattern.sub(marker, text)

    if scrub_hosts:
        if _NETWORK_URL_RE.search(text):
            def _replace_url(match: re.Match[str]) -> str:
                raw_url = match.group(0)
                parsed = urlsplit(raw_url)
                path = parsed.path.strip("/")
                if path.endswith(".git") and len(path) > 4:
                    return f"vcs:{path[:-4]}"
                found.append("hostname")
                return "[REDACTED:url]"

            text = _NETWORK_URL_RE.sub(_replace_url, text)
        if _NETWORK_HOST_FIELD_RE.search(text):
            found.append("hostname")
            text = _NETWORK_HOST_FIELD_RE.sub("[REDACTED:hostname]", text)
        if _HOST_TLD_RE.search(text):
            found.append("hostname")
            text = _HOST_TLD_RE.sub("[REDACTED:hostname]", text)

    # Redact high-entropy opaque tokens while preserving UUIDs and 64-char SHA-256 hex digests.
    def _replace_entropy(match: re.Match[str]) -> str:
        token = match.group(0)
        if _is_high_entropy_secret(token):
            found.append("high_entropy")
            return "[REDACTED:high_entropy]"
        return token

    text = _HIGH_ENTROPY_TOKEN_RE.sub(_replace_entropy, text)
    return text, tuple(dict.fromkeys(found))


def _scrub_value(
    value: Any,
    *,
    scrub_hosts: bool = False,
    depth: int = 0,
) -> tuple[Any, tuple[str, ...]]:
    if depth > _MAX_SCRUB_DEPTH:
        return "[REDACTED:depth_exceeded]", ("depth_exceeded",)

    if value is None or isinstance(value, (bool, int)):
        return value, ()
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, ("non_finite",)
        return value, ()
    if isinstance(value, str):
        return _scrub_string(value, scrub_hosts=scrub_hosts)

    found: list[str] = []
    if isinstance(value, Mapping):
        # Detect {"name"/"key"/"header": "<sensitive>", "value": "..."} credential objects.
        if "value" in value:
            for label in ("name", "key", "header"):
                raw_label = value.get(label)
                if isinstance(raw_label, str):
                    cat = _sensitive_key_category(raw_label, scrub_hosts=scrub_hosts)
                    if cat is not None:
                        return {"redacted": True, "category": cat}, (cat,)

        cleaned_map: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            cat = _sensitive_key_category(key, scrub_hosts=scrub_hosts)
            if cat is not None:
                found.append(cat)
                continue
            scrubbed_key, key_cats = _scrub_string(key, scrub_hosts=scrub_hosts)
            found.extend(key_cats)
            scrubbed_item, item_cats = _scrub_value(item, scrub_hosts=scrub_hosts, depth=depth + 1)
            found.extend(item_cats)
            cleaned_map[scrubbed_key] = scrubbed_item
        return cleaned_map, tuple(dict.fromkeys(found))

    if isinstance(value, (list, tuple)):
        # Detect 2-element [sensitive_key, secret_value] pairs (flagged by PrivacyError).
        if len(value) == 2 and isinstance(value[0], str):
            cat = _sensitive_key_category(value[0], scrub_hosts=scrub_hosts)
            if cat is not None:
                return ["[REDACTED]", "[REDACTED]"], (cat,)

        # Detect split text fragments [{"type": "text", "text": "..."}, ...] whose concatenation
        # could reconstruct a secret across fragment boundaries.
        text_fragments = [
            part["text"]
            for part in value
            if isinstance(part, Mapping)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        ]
        if len(text_fragments) >= 2:
            combined = "".join(text_fragments)
            scrubbed_combined, combined_cats = _scrub_string(combined, scrub_hosts=scrub_hosts)
            if combined_cats:
                found.extend(combined_cats)
                out_list: list[Any] = []
                replaced = False
                for elem in value:
                    if isinstance(elem, Mapping) and elem.get("type") == "text" and isinstance(elem.get("text"), str):
                        if not replaced:
                            out_list.append({"type": "text", "text": scrubbed_combined})
                            replaced = True
                    else:
                        scrubbed_elem, elem_cats = _scrub_value(
                            elem, scrub_hosts=scrub_hosts, depth=depth + 1
                        )
                        found.extend(elem_cats)
                        out_list.append(scrubbed_elem)
                return out_list, tuple(dict.fromkeys(found))

        cleaned_seq: list[Any] = []
        for elem in value:
            scrubbed_elem, elem_cats = _scrub_value(elem, scrub_hosts=scrub_hosts, depth=depth + 1)
            found.extend(elem_cats)
            cleaned_seq.append(scrubbed_elem)
        return cleaned_seq, tuple(dict.fromkeys(found))

    # Fallback for unsupported opaque objects: stringify and scrub.
    scrubbed_str, str_cats = _scrub_string(str(value), scrub_hosts=scrub_hosts)
    return scrubbed_str, str_cats


def scrub_gepa_payload(
    value: Any,
    *,
    scrub_hosts: bool = False,
) -> tuple[Any, tuple[str, ...]]:
    """Recursively scrub credentials, secrets, env snapshots, and home paths from ``value``.

    Returns ``(scrubbed_value, scrubbed_categories)`` where ``scrubbed_categories`` lists
    only stable category names (never secret bytes or paths).
    """
    return _scrub_value(value, scrub_hosts=scrub_hosts, depth=0)


def _detect_text_privacy_violation(text: str, *, shareable: bool) -> str | None:
    if _AUTH_HEADER_INLINE_RE.search(text) or _BEARER_RE.search(text):
        return "auth_header"
    if _ENV_ASSIGNMENT_RE.search(text):
        return "env_values"
    if _PRIVATE_KEY_HEADER_RE.search(text):
        return "private_key"
    if _PROVIDER_KEY_RE.search(text):
        return "provider_key"
    if _JWT_RE.search(text):
        return "jwt"
    if _X_ACCESS_TOKEN_RE.search(text) or _URL_USERINFO_RE.search(text):
        return "url_credential"
    if _CREDENTIAL_ASSIGN_RE.search(text):
        return "credential_assignment"
    if shareable:
        if _HOME_PATH_RE.search(text):
            return "home_path"
        if _HOST_TLD_RE.search(text) or _NETWORK_URL_RE.search(text) or _NETWORK_HOST_FIELD_RE.search(text):
            return "hostname"
        for token in _HIGH_ENTROPY_TOKEN_RE.findall(text):
            if _is_high_entropy_secret(token):
                return "high_entropy"
    return None


def assert_privacy_safe(value: Any, *, shareable: bool = False) -> None:
    """Fail closed with :class:`GepaPrivacyError` if ``value`` contains nested credentials/secrets.

    Mirrors ``synth_glyph.privacy`` checks in pure Python stdlib so diagnostics expose only a
    stable category name — never secret content or location.
    """
    pending: list[Any] = [value]
    steps = 0
    while pending:
        steps += 1
        if steps > 100_000:
            raise GepaPrivacyError("unsupported_recording")
        item = pending.pop()
        if isinstance(item, Mapping):
            if "value" in item:
                for label in ("name", "key", "header"):
                    field = item.get(label)
                    if isinstance(field, str):
                        cat = _sensitive_key_category(field, scrub_hosts=shareable)
                        if cat is not None and cat != "engine_field":
                            raise GepaPrivacyError(cat)
            for raw_key, child in item.items():
                key = str(raw_key)
                cat = _sensitive_key_category(key, scrub_hosts=shareable)
                if cat is not None and cat != "engine_field":
                    if cat == "hostname" and not child:
                        continue
                    raise GepaPrivacyError(cat)
                pending.append(key)
                pending.append(child)
        elif isinstance(item, (list, tuple)):
            if len(item) == 2 and isinstance(item[0], str):
                cat = _sensitive_key_category(item[0], scrub_hosts=shareable)
                if cat is not None and cat != "engine_field":
                    raise GepaPrivacyError(cat)
            if shareable:
                fragments = [
                    part["text"]
                    for part in item
                    if isinstance(part, Mapping)
                    and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                ]
                if len(fragments) >= 2:
                    pending.append("".join(fragments))
            pending.extend(item)
        elif isinstance(item, str):
            if any(ord(ch) < 32 and ch not in "\t\r\n" for ch in item):
                raise GepaPrivacyError("unsupported_recording")
            stripped = item.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    embedded = json.loads(stripped)
                except json.JSONDecodeError:
                    embedded = None
                if isinstance(embedded, (dict, list)):
                    pending.append(embedded)
            reason = _detect_text_privacy_violation(item, shareable=shareable)
            if reason is not None:
                raise GepaPrivacyError(reason)


# ---------------------------------------------------------------------------
# Validation & formatting helpers
# ---------------------------------------------------------------------------


def is_valid_sha256(value: str) -> bool:
    """Return True iff ``value`` is a canonical lowercase 64-character SHA-256 hex digest."""
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def _sanitize_single_line(value: str, *, max_chars: int | None = None) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", value)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    if max_chars is not None and len(cleaned) > max_chars:
        return cleaned[: max(1, max_chars - 1)] + "…"
    return cleaned


def _require_non_empty(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GepaEvidenceError("empty_field", f"Field {field_name!r} must be a non-empty string")
    return _sanitize_single_line(value)


def _require_non_neg_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GepaEvidenceError(
            "invalid_integer",
            f"Field {field_name!r} must be a non-negative integer, got {value!r}",
        )
    return value


def _require_finite_float(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GepaEvidenceError(
            "invalid_number",
            f"Field {field_name!r} must be a finite number, got {type(value).__name__}",
        )
    result = float(value)
    if not math.isfinite(result):
        raise GepaEvidenceError("non_finite_number", f"Field {field_name!r} must be finite")
    return result


def _require_sha256(value: str, field_name: str) -> str:
    if not is_valid_sha256(value):
        raise GepaEvidenceError(
            "invalid_sha256",
            f"Field {field_name!r} must be a 64-character lowercase SHA-256 hex digest",
        )
    return value


def _short_digest(digest: str | None, chars: int = 10) -> str:
    if not digest:
        return "none"
    return digest[:chars]


def _fmt_float(value: float | None, *, signed: bool = False, precision: int = 4) -> str:
    if value is None:
        return "n/a"
    if signed:
        return f"{value:+.{precision}f}"
    return f"{value:.{precision}f}"


def _truncate_line(text: str, width: int) -> str:
    clean = _sanitize_single_line(text)
    if len(clean) <= width:
        return clean
    if width <= 1:
        return clean[:width]
    return clean[: width - 1] + "…"


def _wrap_block(text: str, width: int, *, indent: str = "") -> list[str]:
    clean = _sanitize_single_line(text)
    usable = max(8, width - len(indent))
    if not clean:
        return [indent] if indent else []
    wrapped = textwrap.wrap(
        clean,
        width=usable,
        break_long_words=True,
        break_on_hyphens=False,
    )
    return [f"{indent}{line}"[:width] for line in wrapped]


def _prompt_diff_lines(parent: str | None, child: str | None) -> list[str]:
    if parent is None or child is None:
        return []
    lines = [
        line[:_MAX_DIFF_CHARS]
        for line in difflib.unified_diff(parent.splitlines(), child.splitlines(), lineterm="", n=0)
        if not line.startswith(("---", "+++", "@@"))
    ]
    return lines[:_MAX_DIFF_LINES]


def _extract_feedback_lines(raw_rows: object) -> list[str]:
    if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
        return []
    out: list[str] = []
    for row in raw_rows:
        if isinstance(row, str):
            cleaned = _sanitize_single_line(row, max_chars=_MAX_FEEDBACK_CHARS)
            if cleaned:
                out.append(cleaned)
        elif isinstance(row, Mapping):
            fb = row.get("Feedback") or row.get("feedback")
            if isinstance(fb, str) and fb.strip():
                line = _sanitize_single_line(fb)
                output = row.get("Generated Outputs") or row.get("generated_output")
                if isinstance(output, str) and output.strip():
                    line = f"{line} (got: {_sanitize_single_line(output)})"
                out.append(line[:_MAX_FEEDBACK_CHARS])
        if len(out) >= _MAX_FEEDBACK_ITEMS:
            break
    return out


# ---------------------------------------------------------------------------
# Typed errors and enumerations
# ---------------------------------------------------------------------------


class GepaEvidenceError(ValueError):
    """Base fail-closed validation error for gepa-ai evidence views and payloads."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class GepaPrivacyError(GepaEvidenceError):
    """Raised when strict privacy enforcement detects nested credentials or secrets.

    Diagnostics expose only a stable category name — never secret content or location.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__("privacy_rejected", f"privacy_rejected:{reason}")


class SliceMismatchReason(StrEnum):
    """Typed reasons why a matched-slice paired comparison refuses to compute a delta."""

    SLICE_ID_MISMATCH = "slice_id_mismatch"
    DATASET_ID_MISMATCH = "dataset_id_mismatch"
    SPLIT_MISMATCH = "split_mismatch"
    EVALUATOR_DIGEST_MISMATCH = "evaluator_digest_mismatch"
    INPUT_DIGEST_MISMATCH = "input_digest_mismatch"
    CASE_SET_MISMATCH = "case_set_mismatch"
    SEED_SET_MISMATCH = "seed_set_mismatch"
    COHORT_SIZE_MISMATCH = "cohort_size_mismatch"
    EMPTY_COHORT = "empty_cohort"
    MULTIPLE_MISMATCHES = "multiple_slice_mismatches"


class GepaSliceMismatchError(GepaEvidenceError):
    """Raised before computing any paired delta when evaluation slices do not match."""

    def __init__(
        self,
        reason: SliceMismatchReason,
        detail: str,
        *,
        baseline_slice: GepaEvalSlice | None = None,
        candidate_slice: GepaEvalSlice | None = None,
        mismatched_fields: Sequence[str] = (),
    ) -> None:
        self.reason = reason
        self.baseline_slice = baseline_slice
        self.candidate_slice = candidate_slice
        self.mismatched_fields = tuple(mismatched_fields)
        super().__init__(reason.value, detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "reason": self.reason.value,
            "detail": self.detail,
            "mismatched_fields": list(self.mismatched_fields),
            "baseline_slice": self.baseline_slice.to_dict() if self.baseline_slice else None,
            "candidate_slice": self.candidate_slice.to_dict() if self.candidate_slice else None,
        }


class GepaCandidateStatus(StrEnum):
    """Lifecycle disposition of a gepa-ai candidate iteration."""

    SEED = "seed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FAILED = "failed"
    SKIPPED = "skipped"
    INVALID = "invalid"


_NON_EVALUATED_STATUSES = frozenset(
    {GepaCandidateStatus.FAILED, GepaCandidateStatus.INVALID, GepaCandidateStatus.SKIPPED}
)


# ---------------------------------------------------------------------------
# Domain dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GepaProvenance:
    """Exact upstream producer and plugin version provenance for a gepa-ai run."""

    producer: str = "gepa-ai"
    upstream_package: str = "gepa"
    upstream_version: str = "unavailable"
    upstream_commit: str = "unavailable"
    upstream_source: str = "unavailable"
    plugin_id: str = DEFAULT_PLUGIN_ID
    plugin_version: str = DEFAULT_PLUGIN_VERSION
    synth_api: int = DEFAULT_SYNTH_API
    adapter: str = "gepa_ai_evidence_view"
    target: str | None = None
    lever: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "producer", _require_non_empty(self.producer, "producer"))
        object.__setattr__(
            self, "upstream_package", _require_non_empty(self.upstream_package, "upstream_package")
        )
        object.__setattr__(
            self, "upstream_version", _require_non_empty(self.upstream_version, "upstream_version")
        )
        object.__setattr__(
            self, "upstream_commit", _require_non_empty(self.upstream_commit, "upstream_commit")
        )
        cleaned_source, _ = _sanitize_vcs_source(self.upstream_source, shareable=False)
        object.__setattr__(self, "upstream_source", cleaned_source)
        object.__setattr__(self, "plugin_id", _require_non_empty(self.plugin_id, "plugin_id"))
        object.__setattr__(
            self, "plugin_version", _require_non_empty(self.plugin_version, "plugin_version")
        )
        _require_non_neg_int(self.synth_api, "synth_api")
        object.__setattr__(self, "adapter", _require_non_empty(self.adapter, "adapter"))
        if self.target is not None:
            scrubbed_target, _ = _scrub_string(self.target)
            cleaned_target = _sanitize_single_line(scrubbed_target)
            object.__setattr__(self, "target", cleaned_target or None)
        if self.lever is not None:
            scrubbed_lever, _ = _scrub_string(self.lever)
            cleaned_lever = _sanitize_single_line(scrubbed_lever)
            object.__setattr__(self, "lever", cleaned_lever or None)

    @classmethod
    def from_upstream(
        cls,
        upstream: GepaProvenance | UpstreamIdentity | Mapping[str, Any] | None,
        *,
        plugin_id: str = DEFAULT_PLUGIN_ID,
        plugin_version: str = DEFAULT_PLUGIN_VERSION,
        synth_api: int = DEFAULT_SYNTH_API,
        producer: str = "gepa-ai",
        adapter: str = "gepa_ai_evidence_view",
        target: str | None = None,
        lever: str | None = None,
    ) -> tuple[GepaProvenance, tuple[str, ...]]:
        """Construct provenance from an ``UpstreamIdentity``, ``GepaProvenance``, or dict."""
        scrubbed_cats: list[str] = []
        if isinstance(upstream, GepaProvenance):
            return (
                cls(
                    producer=upstream.producer,
                    upstream_package=upstream.upstream_package,
                    upstream_version=upstream.upstream_version,
                    upstream_commit=upstream.upstream_commit,
                    upstream_source=upstream.upstream_source,
                    plugin_id=upstream.plugin_id or plugin_id,
                    plugin_version=upstream.plugin_version or plugin_version,
                    synth_api=upstream.synth_api,
                    adapter=upstream.adapter,
                    target=target if target is not None else upstream.target,
                    lever=lever if lever is not None else upstream.lever,
                ),
                (),
            )
        if isinstance(upstream, UpstreamIdentity):
            src, cats = _sanitize_vcs_source(upstream.source, shareable=False)
            scrubbed_cats.extend(cats)
            return (
                cls(
                    producer=producer,
                    upstream_package=upstream.package,
                    upstream_version=upstream.version,
                    upstream_commit=upstream.commit,
                    upstream_source=src,
                    plugin_id=plugin_id,
                    plugin_version=plugin_version,
                    synth_api=synth_api,
                    adapter=adapter,
                    target=target,
                    lever=lever,
                ),
                tuple(dict.fromkeys(scrubbed_cats)),
            )
        if isinstance(upstream, Mapping):
            raw_source = str(
                upstream.get("upstream_source") or upstream.get("source") or "unavailable"
            )
            src, cats = _sanitize_vcs_source(raw_source, shareable=False)
            scrubbed_cats.extend(cats)
            return (
                cls(
                    producer=str(upstream.get("producer") or producer),
                    upstream_package=str(
                        upstream.get("upstream_package") or upstream.get("package") or "gepa"
                    ),
                    upstream_version=str(
                        upstream.get("upstream_version") or upstream.get("version") or "unavailable"
                    ),
                    upstream_commit=str(
                        upstream.get("upstream_commit") or upstream.get("commit") or "unavailable"
                    ),
                    upstream_source=src,
                    plugin_id=str(upstream.get("plugin_id") or plugin_id),
                    plugin_version=str(upstream.get("plugin_version") or plugin_version),
                    synth_api=int(upstream.get("synth_api", synth_api)),
                    adapter=str(upstream.get("adapter") or adapter),
                    target=target if target is not None else upstream.get("target"),
                    lever=lever if lever is not None else upstream.get("lever"),
                ),
                tuple(dict.fromkeys(scrubbed_cats)),
            )
        return (
            cls(
                producer=producer,
                plugin_id=plugin_id,
                plugin_version=plugin_version,
                synth_api=synth_api,
                adapter=adapter,
                target=target,
                lever=lever,
            ),
            (),
        )

    def to_dict(self, *, shareable: bool = False) -> dict[str, Any]:
        src = self.upstream_source
        if shareable:
            src, _ = _sanitize_vcs_source(src, shareable=True)
        return {
            "producer": self.producer,
            "upstream_package": self.upstream_package,
            "upstream_version": self.upstream_version,
            "upstream_commit": self.upstream_commit,
            "upstream_source": src,
            "plugin_id": self.plugin_id,
            "plugin_version": self.plugin_version,
            "synth_api": self.synth_api,
            "adapter": self.adapter,
            "target": self.target,
            "lever": self.lever,
        }


@dataclass(frozen=True, slots=True)
class GepaEvalSlice:
    """Exact evaluation slice identity enforcing matched-slice / same-eval comparisons."""

    slice_id: str
    split: str = "valset"
    dataset_id: str | None = None
    evaluator_digest: str | None = None
    input_digest: str | None = None
    case_ids: tuple[str, ...] = ()
    seeds: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "slice_id", _require_non_empty(self.slice_id, "slice_id"))
        object.__setattr__(self, "split", _require_non_empty(self.split, "split"))
        if self.dataset_id is not None:
            cleaned_ds = _sanitize_single_line(self.dataset_id)
            object.__setattr__(self, "dataset_id", cleaned_ds or None)
        if self.evaluator_digest is not None:
            object.__setattr__(
                self, "evaluator_digest", _require_sha256(self.evaluator_digest, "evaluator_digest")
            )
        if self.input_digest is not None:
            object.__setattr__(
                self, "input_digest", _require_sha256(self.input_digest, "input_digest")
            )
        if isinstance(self.case_ids, str):
            raise GepaEvidenceError("invalid_sequence", "case_ids must be a sequence of strings")
        cases: list[str] = []
        seen_cases: set[str] = set()
        for cid in self.case_ids:
            clean = _require_non_empty(str(cid), "case_ids[]")
            if clean not in seen_cases:
                seen_cases.add(clean)
                cases.append(clean)
        object.__setattr__(self, "case_ids", tuple(cases))

        if isinstance(self.seeds, (str, bytes)):
            raise GepaEvidenceError("invalid_sequence", "seeds must be a sequence of integers")
        seed_out: list[int] = []
        seen_seeds: set[int] = set()
        for seed in self.seeds:
            val = _require_non_neg_int(seed, "seeds[]")
            if val not in seen_seeds:
                seen_seeds.add(val)
                seed_out.append(val)
        object.__setattr__(self, "seeds", tuple(seed_out))

    def signature_sha256(self) -> str:
        """Canonical SHA-256 over the evaluation slice identity."""
        return canonical_sha256(
            {
                "slice_id": self.slice_id,
                "split": self.split,
                "dataset_id": self.dataset_id,
                "evaluator_digest": self.evaluator_digest,
                "input_digest": self.input_digest,
                "case_ids": sorted(self.case_ids),
                "seeds": sorted(self.seeds),
            }
        )

    def assert_matched(self, other: GepaEvalSlice, *, context: str = "") -> None:
        """Fail closed with :class:`GepaSliceMismatchError` if ``other`` is not the exact slice."""
        if not isinstance(other, GepaEvalSlice):
            raise GepaEvidenceError("invalid_slice", f"Expected GepaEvalSlice, got {type(other).__name__}")
        mismatches: list[tuple[SliceMismatchReason, str, str]] = []
        if self.slice_id != other.slice_id:
            mismatches.append(
                (SliceMismatchReason.SLICE_ID_MISMATCH, "slice_id", f"slice_id {self.slice_id!r} != {other.slice_id!r}")
            )
        if self.split != other.split:
            mismatches.append(
                (SliceMismatchReason.SPLIT_MISMATCH, "split", f"split {self.split!r} != {other.split!r}")
            )
        if self.dataset_id != other.dataset_id:
            mismatches.append(
                (
                    SliceMismatchReason.DATASET_ID_MISMATCH,
                    "dataset_id",
                    f"dataset_id {self.dataset_id!r} != {other.dataset_id!r}",
                )
            )
        if self.evaluator_digest != other.evaluator_digest:
            mismatches.append(
                (
                    SliceMismatchReason.EVALUATOR_DIGEST_MISMATCH,
                    "evaluator_digest",
                    f"evaluator_digest {self.evaluator_digest!r} != {other.evaluator_digest!r}",
                )
            )
        if self.input_digest != other.input_digest:
            mismatches.append(
                (
                    SliceMismatchReason.INPUT_DIGEST_MISMATCH,
                    "input_digest",
                    f"input_digest {self.input_digest!r} != {other.input_digest!r}",
                )
            )
        if frozenset(self.case_ids) != frozenset(other.case_ids):
            mismatches.append(
                (
                    SliceMismatchReason.CASE_SET_MISMATCH,
                    "case_ids",
                    f"case_ids differ ({len(self.case_ids)} vs {len(other.case_ids)})",
                )
            )
        if frozenset(self.seeds) != frozenset(other.seeds):
            mismatches.append(
                (
                    SliceMismatchReason.SEED_SET_MISMATCH,
                    "seeds",
                    f"seeds {sorted(self.seeds)!r} != {sorted(other.seeds)!r}",
                )
            )
        if mismatches:
            reason = (
                mismatches[0][0]
                if len(mismatches) == 1
                else SliceMismatchReason.MULTIPLE_MISMATCHES
            )
            prefix = f"{context}: " if context else ""
            detail = prefix + "; ".join(msg for _, _, msg in mismatches)
            raise GepaSliceMismatchError(
                reason,
                detail,
                baseline_slice=self,
                candidate_slice=other,
                mismatched_fields=tuple(field for _, field, _ in mismatches),
            )

    def is_matched(self, other: GepaEvalSlice) -> bool:
        try:
            self.assert_matched(other)
        except GepaSliceMismatchError:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "slice_id": self.slice_id,
            "split": self.split,
            "dataset_id": self.dataset_id,
            "evaluator_digest": self.evaluator_digest,
            "input_digest": self.input_digest,
            "case_ids": list(self.case_ids),
            "seeds": list(self.seeds),
            "sample_count": len(self.case_ids) if self.case_ids else None,
            "signature_sha256": self.signature_sha256(),
        }


@dataclass(frozen=True, slots=True)
class VerifierReceiptLink:
    """Content-addressed SHA-256 link to a verifier, ledger, decision, or callback receipt."""

    role: str
    locator: str
    content_sha256: str
    verified: bool = True
    cursor: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "role", _require_non_empty(self.role, "verifier_receipt.role"))
        scrubbed_loc, _ = _scrub_string(self.locator)
        object.__setattr__(
            self, "locator", _require_non_empty(scrubbed_loc, "verifier_receipt.locator")
        )
        object.__setattr__(
            self,
            "content_sha256",
            _require_sha256(self.content_sha256, "verifier_receipt.content_sha256"),
        )
        if not isinstance(self.verified, bool):
            raise GepaEvidenceError("invalid_type", "verifier_receipt.verified must be bool")
        if self.cursor is not None:
            _require_non_neg_int(self.cursor, "verifier_receipt.cursor")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role,
            "locator": self.locator,
            "content_sha256": self.content_sha256,
            "verified": self.verified,
        }
        if self.cursor is not None:
            payload["cursor"] = self.cursor
        return payload


@dataclass(frozen=True, slots=True)
class PairedDeltaSummary:
    """Matched-slice paired delta comparison of candidate vs baseline."""

    baseline_candidate_id: str
    candidate_id: str
    split: str
    evaluation_slice: GepaEvalSlice
    baseline_mean: float | None
    candidate_mean: float | None
    mean_delta: float | None
    scored_pairs: int
    total_pairs: int
    improved_count: int
    regressed_count: int
    tied_count: int
    decision: str | None = None
    decision_sha256: str | None = None
    rationale: str | None = None
    first_failing_case_id: str | None = None
    first_failing_case_seed: int | None = None
    first_failing_case_delta: float | None = None
    first_failing_case_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "baseline_candidate_id",
            _require_non_empty(self.baseline_candidate_id, "baseline_candidate_id"),
        )
        object.__setattr__(self, "candidate_id", _require_non_empty(self.candidate_id, "candidate_id"))
        object.__setattr__(self, "split", _require_non_empty(self.split, "split"))
        if not isinstance(self.evaluation_slice, GepaEvalSlice):
            raise GepaEvidenceError("invalid_slice", "evaluation_slice must be a GepaEvalSlice")
        if self.baseline_mean is not None:
            object.__setattr__(
                self, "baseline_mean", _require_finite_float(self.baseline_mean, "baseline_mean")
            )
        if self.candidate_mean is not None:
            object.__setattr__(
                self, "candidate_mean", _require_finite_float(self.candidate_mean, "candidate_mean")
            )
        if self.mean_delta is not None:
            object.__setattr__(
                self, "mean_delta", _require_finite_float(self.mean_delta, "mean_delta")
            )
        for field_name in ("scored_pairs", "total_pairs", "improved_count", "regressed_count", "tied_count"):
            _require_non_neg_int(getattr(self, field_name), field_name)
        if self.decision_sha256 is not None:
            _require_sha256(self.decision_sha256, "decision_sha256")
        if self.rationale is not None:
            scrubbed, _ = _scrub_string(self.rationale)
            object.__setattr__(self, "rationale", _sanitize_single_line(scrubbed, max_chars=_MAX_REASON_CHARS))
        if self.first_failing_case_reason is not None:
            scrubbed_r, _ = _scrub_string(self.first_failing_case_reason)
            object.__setattr__(
                self,
                "first_failing_case_reason",
                _sanitize_single_line(scrubbed_r, max_chars=_MAX_REASON_CHARS),
            )

    def to_dict(self) -> dict[str, Any]:
        first_fail: dict[str, Any] | None = None
        if self.first_failing_case_id is not None:
            first_fail = {
                "case_id": self.first_failing_case_id,
                "seed": self.first_failing_case_seed,
                "delta": self.first_failing_case_delta,
                "reason": self.first_failing_case_reason,
            }
        return {
            "baseline_candidate_id": self.baseline_candidate_id,
            "candidate_id": self.candidate_id,
            "split": self.split,
            "evaluation_slice": self.evaluation_slice.to_dict(),
            "baseline_mean": self.baseline_mean,
            "candidate_mean": self.candidate_mean,
            "mean_delta": self.mean_delta,
            "scored_pairs": self.scored_pairs,
            "total_pairs": self.total_pairs,
            "improved_count": self.improved_count,
            "regressed_count": self.regressed_count,
            "tied_count": self.tied_count,
            "decision": self.decision,
            "decision_sha256": self.decision_sha256,
            "rationale": self.rationale,
            "first_failing_case": first_fail,
        }


@dataclass(frozen=True, slots=True)
class GepaCandidateIteration:
    """One candidate iteration in a gepa-ai optimization trajectory."""

    iteration: int
    candidate_id: str
    status: GepaCandidateStatus
    parent_id: str | None = None
    parent_ids: tuple[str, ...] = ()
    on_pareto_front: bool = False
    is_incumbent: bool = False
    split: str = "valset"
    evaluation_slice: GepaEvalSlice | None = None
    score: float | None = None
    parent_score: float | None = None
    delta_vs_baseline: float | None = None
    delta_vs_parent: float | None = None
    evaluated_examples: int | None = None
    total_examples: int | None = None
    status_reason: str | None = None
    verifier_receipt_sha256: str | None = None
    cursor: int | None = None
    diff_summary: tuple[str, ...] = ()
    feedback: tuple[str, ...] = ()
    scrubbed_categories: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_non_neg_int(self.iteration, "iteration")
        object.__setattr__(self, "candidate_id", _require_non_empty(self.candidate_id, "candidate_id"))
        if not isinstance(self.status, GepaCandidateStatus):
            object.__setattr__(self, "status", GepaCandidateStatus(str(self.status).lower()))
        object.__setattr__(self, "split", _require_non_empty(self.split, "split"))

        parents: list[str] = []
        if self.parent_ids:
            for pid in self.parent_ids:
                clean_p = _require_non_empty(str(pid), "parent_ids[]")
                if clean_p not in parents:
                    parents.append(clean_p)
        if self.parent_id is not None:
            clean_parent = _require_non_empty(self.parent_id, "parent_id")
            if clean_parent not in parents:
                parents.insert(0, clean_parent)
            object.__setattr__(self, "parent_id", clean_parent)
        elif parents:
            object.__setattr__(self, "parent_id", parents[0])
        object.__setattr__(self, "parent_ids", tuple(parents))

        if not isinstance(self.on_pareto_front, bool):
            raise GepaEvidenceError("invalid_type", "on_pareto_front must be bool")
        if not isinstance(self.is_incumbent, bool):
            raise GepaEvidenceError("invalid_type", "is_incumbent must be bool")
        if self.score is not None:
            object.__setattr__(self, "score", _require_finite_float(self.score, "score"))
        if self.parent_score is not None:
            object.__setattr__(
                self, "parent_score", _require_finite_float(self.parent_score, "parent_score")
            )
        if self.delta_vs_baseline is not None:
            object.__setattr__(
                self,
                "delta_vs_baseline",
                _require_finite_float(self.delta_vs_baseline, "delta_vs_baseline"),
            )
        if self.delta_vs_parent is not None:
            object.__setattr__(
                self,
                "delta_vs_parent",
                _require_finite_float(self.delta_vs_parent, "delta_vs_parent"),
            )
        if self.evaluated_examples is not None:
            _require_non_neg_int(self.evaluated_examples, "evaluated_examples")
        if self.total_examples is not None:
            _require_non_neg_int(self.total_examples, "total_examples")
        if self.verifier_receipt_sha256 is not None:
            _require_sha256(self.verifier_receipt_sha256, "verifier_receipt_sha256")
        if self.cursor is not None:
            _require_non_neg_int(self.cursor, "cursor")

        cats: list[str] = list(self.scrubbed_categories)
        if self.status_reason is not None:
            scrubbed_reason, rcats = _scrub_string(self.status_reason)
            cats.extend(rcats)
            object.__setattr__(
                self,
                "status_reason",
                _sanitize_single_line(scrubbed_reason, max_chars=_MAX_REASON_CHARS) or None,
            )

        clean_diffs: list[str] = []
        for line in self.diff_summary[:_MAX_DIFF_LINES]:
            scrubbed_line, dcats = _scrub_string(str(line))
            cats.extend(dcats)
            clean_diffs.append(_sanitize_single_line(scrubbed_line, max_chars=_MAX_DIFF_CHARS))
        object.__setattr__(self, "diff_summary", tuple(clean_diffs))

        clean_fb: list[str] = []
        for item in self.feedback[:_MAX_FEEDBACK_ITEMS]:
            scrubbed_item, fcats = _scrub_string(str(item))
            cats.extend(fcats)
            clean_fb.append(_sanitize_single_line(scrubbed_item, max_chars=_MAX_FEEDBACK_CHARS))
        object.__setattr__(self, "feedback", tuple(clean_fb))
        object.__setattr__(self, "scrubbed_categories", tuple(dict.fromkeys(cats)))

    @property
    def is_failed_or_skipped(self) -> bool:
        return self.status in _NON_EVALUATED_STATUSES

    @property
    def is_evaluated(self) -> bool:
        return self.status not in _NON_EVALUATED_STATUSES and self.score is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "candidate_id": self.candidate_id,
            "status": self.status.value,
            "parent_id": self.parent_id,
            "parent_ids": list(self.parent_ids),
            "on_pareto_front": self.on_pareto_front,
            "is_incumbent": self.is_incumbent,
            "split": self.split,
            "evaluation_slice": self.evaluation_slice.to_dict() if self.evaluation_slice else None,
            "score": self.score,
            "parent_score": self.parent_score,
            "delta_vs_baseline": self.delta_vs_baseline,
            "delta_vs_parent": self.delta_vs_parent,
            "evaluated_examples": self.evaluated_examples,
            "total_examples": self.total_examples,
            "status_reason": self.status_reason,
            "verifier_receipt_sha256": self.verifier_receipt_sha256,
            "cursor": self.cursor,
            "diff_summary": list(self.diff_summary),
            "feedback": list(self.feedback),
            "is_failed_or_skipped": self.is_failed_or_skipped,
        }


@dataclass(frozen=True, slots=True)
class GepaEvidenceSummary:
    """Complete, tamper-evident upstream gepa-ai evidence view model."""

    schema: str
    run_id: str
    lifecycle: str
    provenance: GepaProvenance
    evaluation_slice: GepaEvalSlice | None
    baseline_candidate_id: str | None
    baseline_score: float | None
    incumbent_candidate_id: str | None
    incumbent_score: float | None
    pareto_frontier_ids: tuple[str, ...]
    iterations: tuple[GepaCandidateIteration, ...]
    failed_or_skipped: tuple[GepaCandidateIteration, ...]
    paired_delta: PairedDeltaSummary | None
    verifier_receipts: tuple[VerifierReceiptLink, ...]
    metric_calls_used: int | None
    metric_calls_budget: int | None
    total_iterations: int
    total_proposals: int
    seed_count: int
    accepted_count: int
    rejected_count: int
    failed_count: int
    invalid_count: int
    skipped_count: int
    acceptance_rate: float | None
    completion_rate: float | None
    scrubbed_categories: tuple[str, ...]
    evidence_sha256: str

    @property
    def failed_or_skipped_count(self) -> int:
        return self.failed_count + self.invalid_count + self.skipped_count

    @property
    def denominator_transparent(self) -> bool:
        """True iff every candidate status (including failed/invalid/skipped) is in the denominator."""
        return (
            self.total_proposals
            == self.accepted_count
            + self.rejected_count
            + self.failed_count
            + self.invalid_count
            + self.skipped_count
            and self.total_iterations == self.seed_count + self.total_proposals
            and len(self.iterations) == self.total_iterations
            and len(self.failed_or_skipped) == self.failed_or_skipped_count
        )

    def _unsigned_dict(self, *, shareable: bool = False) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "lifecycle": self.lifecycle,
            "provenance": self.provenance.to_dict(shareable=shareable),
            "evaluation_slice": self.evaluation_slice.to_dict() if self.evaluation_slice else None,
            "baseline_candidate_id": self.baseline_candidate_id,
            "baseline_score": self.baseline_score,
            "incumbent_candidate_id": self.incumbent_candidate_id,
            "incumbent_score": self.incumbent_score,
            "pareto_frontier_ids": list(self.pareto_frontier_ids),
            "iterations": [item.to_dict() for item in self.iterations],
            "failed_or_skipped": [item.to_dict() for item in self.failed_or_skipped],
            "paired_delta": self.paired_delta.to_dict() if self.paired_delta else None,
            "verifier_receipts": [link.to_dict() for link in self.verifier_receipts],
            "metric_calls_used": self.metric_calls_used,
            "metric_calls_budget": self.metric_calls_budget,
            "denominator": {
                "total_iterations": self.total_iterations,
                "total_proposals": self.total_proposals,
                "seed_count": self.seed_count,
                "accepted_count": self.accepted_count,
                "rejected_count": self.rejected_count,
                "failed_count": self.failed_count,
                "invalid_count": self.invalid_count,
                "skipped_count": self.skipped_count,
                "failed_or_skipped_count": self.failed_or_skipped_count,
                "acceptance_rate": self.acceptance_rate,
                "completion_rate": self.completion_rate,
            },
            "scrubbed_categories": list(self.scrubbed_categories),
        }

    def to_dict(self, *, shareable: bool = False) -> dict[str, Any]:
        payload = self._unsigned_dict(shareable=shareable)
        payload["evidence_sha256"] = self.evidence_sha256
        return payload

    def to_json(self, *, shareable: bool = False) -> str:
        return json.dumps(
            self.to_dict(shareable=shareable),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )


# ---------------------------------------------------------------------------
# Internal adapters & folding helpers
# ---------------------------------------------------------------------------


def _map_mismatch_reason(reason: MismatchReason) -> SliceMismatchReason:
    mapping = {
        MismatchReason.EVALUATOR_DIGEST_MISMATCH: SliceMismatchReason.EVALUATOR_DIGEST_MISMATCH,
        MismatchReason.INPUT_DIGEST_MISMATCH: SliceMismatchReason.INPUT_DIGEST_MISMATCH,
        MismatchReason.SPLIT_MISMATCH: SliceMismatchReason.SPLIT_MISMATCH,
        MismatchReason.SEED_MISMATCH: SliceMismatchReason.SEED_SET_MISMATCH,
        MismatchReason.COHORT_SIZE_MISMATCH: SliceMismatchReason.COHORT_SIZE_MISMATCH,
        MismatchReason.CASE_ID_MISMATCH: SliceMismatchReason.CASE_SET_MISMATCH,
        MismatchReason.EMPTY_COHORT: SliceMismatchReason.EMPTY_COHORT,
    }
    return mapping.get(reason, SliceMismatchReason.MULTIPLE_MISMATCHES)


def _slice_from_eval_run(run: EvaluationRun) -> GepaEvalSlice:
    return GepaEvalSlice(
        slice_id=f"{run.split}:{run.input_digest[:12]}",
        split=run.split,
        evaluator_digest=run.evaluator_digest,
        input_digest=run.input_digest,
        case_ids=tuple(case.case_id for case in run.cases),
        seeds=run.seeds,
    )


def _slice_from_mapping(raw: Mapping[str, Any]) -> GepaEvalSlice:
    return GepaEvalSlice(
        slice_id=str(raw.get("slice_id") or f"{raw.get('split', 'valset')}:default"),
        split=str(raw.get("split") or "valset"),
        dataset_id=raw.get("dataset_id"),
        evaluator_digest=raw.get("evaluator_digest"),
        input_digest=raw.get("input_digest"),
        case_ids=tuple(raw.get("case_ids") or ()),
        seeds=tuple(raw.get("seeds") or ()),
    )


def _paired_summary_from_decision(
    decision: ComparisonDecision,
    *,
    baseline_label: str | None = None,
    candidate_label: str | None = None,
    evaluation_slice: GepaEvalSlice | None = None,
) -> tuple[PairedDeltaSummary, list[VerifierReceiptLink]]:
    verified = ComparisonDecision.from_dict(decision.to_dict())
    case_ids = tuple(dict.fromkeys(delta.case_id for delta in verified.case_deltas))
    seeds = tuple(dict.fromkeys(delta.seed for delta in verified.case_deltas))
    eval_slice = evaluation_slice or GepaEvalSlice(
        slice_id=f"{verified.split}:{verified.input_digest[:12]}",
        split=verified.split,
        evaluator_digest=verified.evaluator_digest,
        input_digest=verified.input_digest,
        case_ids=case_ids,
        seeds=seeds,
    )
    first = verified.first_failing_case
    summary = PairedDeltaSummary(
        baseline_candidate_id=baseline_label or verified.baseline_run_id,
        candidate_id=candidate_label or verified.candidate_run_id,
        split=verified.split,
        evaluation_slice=eval_slice,
        baseline_mean=verified.baseline_mean,
        candidate_mean=verified.candidate_mean,
        mean_delta=verified.mean_delta,
        scored_pairs=verified.scored_pairs,
        total_pairs=verified.cohort_size,
        improved_count=verified.improved_count,
        regressed_count=verified.regressed_count,
        tied_count=verified.tied_count,
        decision=verified.decision.value,
        decision_sha256=verified.decision_sha256,
        rationale=verified.rationale,
        first_failing_case_id=None if first is None else first.case_id,
        first_failing_case_seed=None if first is None else first.seed,
        first_failing_case_delta=None if first is None else first.delta,
        first_failing_case_reason=None if first is None else first.failure_reason,
    )
    links: list[VerifierReceiptLink] = [
        VerifierReceiptLink(
            role="paired_decision",
            locator=f"decision://{verified.baseline_run_id}..{verified.candidate_run_id}",
            content_sha256=verified.decision_sha256,
        )
    ]
    for citation in verified.citations:
        links.append(
            VerifierReceiptLink(
                role=citation.role,
                locator=citation.locator,
                content_sha256=citation.content_sha256,
            )
        )
    return summary, links


def _paired_summary_from_held_out(
    held: HeldOut | Mapping[str, Any],
    *,
    evaluation_slice: GepaEvalSlice | None = None,
) -> PairedDeltaSummary:
    if isinstance(held, HeldOut):
        best_idx = held.best_candidate_idx
        seed_scores = held.seed_scores
        best_scores = held.best_scores
        split = held.split
    elif isinstance(held, Mapping):
        if "seed_scores" not in held or "best_scores" not in held:
            raise GepaEvidenceError("invalid_held_out", "held_out must contain seed_scores and best_scores")
        best_idx = int(held.get("best_candidate_idx", 0))
        seed_scores = held["seed_scores"]
        best_scores = held["best_scores"]
        split = str(held.get("split") or "final_test")
        if not isinstance(seed_scores, Mapping) or not isinstance(best_scores, Mapping):
            raise GepaEvidenceError("invalid_held_out", "held_out scores must be mappings")
    else:
        raise GepaEvidenceError("invalid_held_out", f"Unsupported held_out type: {type(held).__name__}")

    seed_keys = set(seed_scores.keys())
    best_keys = set(best_scores.keys())
    if not seed_keys or not best_keys:
        raise GepaSliceMismatchError(
            SliceMismatchReason.EMPTY_COHORT,
            "held-out comparison requires non-empty paired case scores",
        )
    if seed_keys != best_keys:
        raise GepaSliceMismatchError(
            SliceMismatchReason.CASE_SET_MISMATCH,
            f"held-out baseline/candidate case sets differ ({len(seed_keys)} vs {len(best_keys)})",
            mismatched_fields=("case_ids",),
        )

    ordered_keys = sorted(seed_keys)
    base_vals: list[float] = []
    cand_vals: list[float] = []
    improved = 0
    regressed = 0
    tied = 0
    first_fail_id: str | None = None
    first_fail_delta: float | None = None
    first_fail_reason: str | None = None

    for key in ordered_keys:
        b = _require_finite_float(seed_scores[key], f"held_out.seed_scores[{key}]")
        c = _require_finite_float(best_scores[key], f"held_out.best_scores[{key}]")
        base_vals.append(b)
        cand_vals.append(c)
        d = c - b
        if d > _EPSILON:
            improved += 1
        elif d < -_EPSILON:
            regressed += 1
            if first_fail_id is None:
                first_fail_id = str(key)
                first_fail_delta = d
                first_fail_reason = f"score_regressed:{b:g}->{c:g} (delta={d:+.6g})"
        else:
            tied += 1

    base_mean = math.fsum(base_vals) / len(base_vals)
    cand_mean = math.fsum(cand_vals) / len(cand_vals)
    mean_delta = cand_mean - base_mean

    held_slice = evaluation_slice or GepaEvalSlice(
        slice_id=f"{split}:{canonical_sha256(ordered_keys)[:12]}",
        split=split,
        case_ids=tuple(str(k) for k in ordered_keys),
    )
    if (
        evaluation_slice is not None
        and evaluation_slice.case_ids
        and frozenset(evaluation_slice.case_ids) != frozenset(str(k) for k in ordered_keys)
    ):
        raise GepaSliceMismatchError(
            SliceMismatchReason.CASE_SET_MISMATCH,
            "held-out cases do not match the declared evaluation_slice case_ids",
            baseline_slice=evaluation_slice,
            candidate_slice=GepaEvalSlice(
                slice_id=evaluation_slice.slice_id,
                split=split,
                case_ids=tuple(str(k) for k in ordered_keys),
            ),
            mismatched_fields=("case_ids",),
        )

    return PairedDeltaSummary(
        baseline_candidate_id=candidate_key(0),
        candidate_id=candidate_key(best_idx),
        split=split,
        evaluation_slice=held_slice,
        baseline_mean=base_mean,
        candidate_mean=cand_mean,
        mean_delta=mean_delta,
        scored_pairs=len(ordered_keys),
        total_pairs=len(ordered_keys),
        improved_count=improved,
        regressed_count=regressed,
        tied_count=tied,
        first_failing_case_id=first_fail_id,
        first_failing_case_delta=first_fail_delta,
        first_failing_case_reason=first_fail_reason,
    )


def _receipt_from_any(raw: Receipt | Mapping[str, Any]) -> tuple[Receipt, tuple[str, ...]]:
    if isinstance(raw, Receipt):
        scrubbed_event, cats = scrub_gepa_payload(raw.event)
        return Receipt(raw.cursor, raw.callback, scrubbed_event, raw.dropped), cats
    if isinstance(raw, Mapping):
        scrubbed_raw, cats = scrub_gepa_payload(dict(raw))
        # Ensure shape compatibility with Receipt.from_json.
        cursor = scrubbed_raw.get("cursor")
        callback = scrubbed_raw.get("callback")
        event = scrubbed_raw.get("event")
        dropped = scrubbed_raw.get("dropped", [])
        receipt = Receipt.from_json(
            {
                "cursor": cursor,
                "callback": callback,
                "event": event if isinstance(event, dict) else {},
                "dropped": list(dropped) if isinstance(dropped, (list, tuple)) else [],
            }
        )
        return receipt, cats
    raise GepaEvidenceError("invalid_receipt", f"Expected Receipt or dict, got {type(raw).__name__}")


def _extract_prompt_text(candidate_obj: Any, lever: str | None) -> str | None:
    if isinstance(candidate_obj, str):
        return candidate_obj
    if isinstance(candidate_obj, Mapping):
        if lever and isinstance(candidate_obj.get(lever), str):
            return candidate_obj[lever]
        for val in candidate_obj.values():
            if isinstance(val, str):
                return val
    return None


def _fold_receipts_to_iterations(
    raw_receipts: Sequence[Receipt | Mapping[str, Any]],
    *,
    run_id: str,
    valset_ids: Sequence[str] = (),
    lever: str | None = None,
    declared_slice: GepaEvalSlice | None = None,
) -> dict[str, Any]:
    """Fold upstream gepa-ai callback receipts into candidate iterations & metadata."""
    scrubbed_cats: list[str] = []
    receipts: list[Receipt] = []
    for item in raw_receipts:
        receipt, cats = _receipt_from_any(item)
        scrubbed_cats.extend(cats)
        receipts.append(receipt)

    # Sort deterministically by cursor while verifying monotonic cursors.
    seen_cursors: set[int] = set()
    for receipt in receipts:
        if receipt.cursor in seen_cursors:
            raise GepaEvidenceError("duplicate_cursor", f"Duplicate receipt cursor {receipt.cursor}")
        seen_cursors.add(receipt.cursor)
    receipts.sort(key=lambda r: r.cursor)

    valset_tuple = tuple(str(v) for v in valset_ids)

    def _resolve_val_id(key: str) -> str:
        if valset_tuple:
            try:
                pos = int(key)
            except ValueError:
                return key
            if 0 <= pos < len(valset_tuple):
                return valset_tuple[pos]
        return key

    lifecycle = "running"
    selected_parent: dict[int, int] = {}
    proposals: dict[int, str] = {}
    feedback_by_iter: dict[int, list[str]] = {}
    open_evals: dict[int, int] = {}
    candidates_by_idx: dict[int, dict[str, Any]] = {}
    pareto_indices: tuple[int, ...] = ()
    metric_calls_used: int | None = None
    metric_calls_budget: int | None = None
    seed_case_ids: tuple[str, ...] = ()
    seed_score: float | None = None
    inferred_lever = lever
    iterations_raw: list[dict[str, Any]] = []
    receipt_links: list[VerifierReceiptLink] = []

    for receipt in receipts:
        ev = receipt.event
        receipt_sha = canonical_sha256(receipt.as_json())
        cb = receipt.callback

        if cb is Callback.OPTIMIZATION_START:
            seed_cand = ev.get("seed_candidate")
            if inferred_lever is None and isinstance(seed_cand, Mapping) and seed_cand:
                inferred_lever = str(next(iter(seed_cand.keys())))

        elif cb is Callback.CANDIDATE_SELECTED:
            it = ev.get("iteration")
            cidx = ev.get("candidate_idx")
            if type(it) is int and it >= 0 and type(cidx) is int and cidx >= 0:
                selected_parent[it] = cidx

        elif cb is Callback.REFLECTIVE_DATASET_BUILT:
            it = ev.get("iteration")
            dataset = ev.get("dataset")
            if type(it) is int and it >= 0 and isinstance(dataset, Mapping):
                raw_rows = dataset.get(inferred_lever) if inferred_lever else None
                if raw_rows is None and dataset:
                    raw_rows = next(iter(dataset.values()))
                fb = _extract_feedback_lines(raw_rows)
                if fb:
                    feedback_by_iter[it] = fb

        elif cb is Callback.PROPOSAL_END:
            it = ev.get("iteration")
            new_inst = ev.get("new_instructions")
            if type(it) is int and it >= 0:
                prompt = _extract_prompt_text(new_inst, inferred_lever)
                if prompt is not None:
                    proposals[it] = prompt

        elif cb is Callback.EVALUATION_START:
            it = ev.get("iteration")
            if type(it) is int and it >= 0:
                open_evals[it] = open_evals.get(it, 0) + 1

        elif cb is Callback.EVALUATION_END:
            it = ev.get("iteration")
            if type(it) is int and it >= 0:
                open_evals[it] = max(0, open_evals.get(it, 0) - 1)

        elif cb is Callback.PARETO_FRONT_UPDATED:
            front = ev.get("new_front")
            if isinstance(front, list):
                pareto_indices = tuple(idx for idx in front if type(idx) is int and idx >= 0)

        elif cb is Callback.BUDGET_UPDATED:
            used = ev.get("metric_calls_used")
            rem = ev.get("metric_calls_remaining")
            if type(used) is int and used >= 0:
                metric_calls_used = used
                if type(rem) is int and rem >= 0:
                    metric_calls_budget = used + rem

        elif cb is Callback.OPTIMIZATION_END:
            lifecycle = "completed"

        elif cb is Callback.VALSET_EVALUATED:
            cidx = int(ev.get("candidate_idx", 0))
            it = int(ev.get("iteration", 0))
            raw_parents = ev.get("parent_ids") or []
            parent_idxs = tuple(int(p) for p in raw_parents if type(p) is int and p >= 0)
            parent_keys = tuple(candidate_key(p) for p in parent_idxs)
            avg_score = _require_finite_float(ev["average_score"], "average_score")
            raw_scores = ev.get("scores_by_val_id") or {}
            scores_map = {
                _resolve_val_id(str(k)): _require_finite_float(v, f"scores_by_val_id[{k}]")
                for k, v in raw_scores.items()
            }
            case_ids = tuple(sorted(scores_map.keys()))
            eval_count = ev.get("num_examples_evaluated")
            total_count = ev.get("total_valset_size")
            prompt_text = _extract_prompt_text(ev.get("candidate"), inferred_lever)

            candidates_by_idx[cidx] = {
                "score": avg_score,
                "scores": scores_map,
                "case_ids": case_ids,
                "prompt": prompt_text,
                "parents": parent_idxs,
            }
            if cidx == 0 and not parent_idxs:
                seed_case_ids = case_ids
                seed_score = avg_score

            is_seed = cidx == 0 and not parent_idxs
            status = GepaCandidateStatus.SEED if is_seed else GepaCandidateStatus.ACCEPTED

            parent_obj = candidates_by_idx.get(parent_idxs[0]) if parent_idxs else None
            parent_score = parent_obj["score"] if parent_obj else None

            # Matched-slice check for delta_vs_baseline and delta_vs_parent.
            delta_vs_base: float | None = None
            if is_seed:
                delta_vs_base = 0.0
            elif seed_score is not None and seed_case_ids and case_ids == seed_case_ids:
                # Recompute matched paired delta directly over identical case IDs.
                base_scores = candidates_by_idx[0]["scores"]
                delta_vs_base = math.fsum(scores_map[k] - base_scores[k] for k in seed_case_ids) / len(
                    seed_case_ids
                )

            delta_vs_parent: float | None = None
            if parent_obj is not None and parent_obj["case_ids"] == case_ids and case_ids:
                p_scores = parent_obj["scores"]
                delta_vs_parent = math.fsum(scores_map[k] - p_scores[k] for k in case_ids) / len(case_ids)

            cand_slice = (
                declared_slice
                if declared_slice is not None and (not declared_slice.case_ids or set(declared_slice.case_ids) == set(case_ids))
                else GepaEvalSlice(
                    slice_id=f"valset:{canonical_sha256(list(case_ids))[:12]}" if case_ids else "valset:default",
                    split="valset",
                    case_ids=case_ids,
                )
            )
            diff_lines = _prompt_diff_lines(
                parent_obj["prompt"] if parent_obj else None, prompt_text
            )
            reason = (
                f"seed evaluated on {eval_count}/{total_count} valset cases"
                if is_seed and eval_count is not None and total_count is not None
                else f"accepted at iteration {it} ({eval_count}/{total_count} valset cases)"
                if eval_count is not None and total_count is not None
                else f"{status.value} at iteration {it}"
            )
            iterations_raw.append(
                {
                    "iteration": it,
                    "candidate_id": candidate_key(cidx),
                    "candidate_idx": cidx,
                    "status": status,
                    "parent_id": parent_keys[0] if parent_keys else None,
                    "parent_ids": parent_keys,
                    "split": "valset",
                    "evaluation_slice": cand_slice,
                    "score": avg_score,
                    "parent_score": parent_score,
                    "delta_vs_baseline": delta_vs_base,
                    "delta_vs_parent": delta_vs_parent,
                    "evaluated_examples": eval_count if type(eval_count) is int else len(case_ids) or None,
                    "total_examples": total_count if type(total_count) is int else len(case_ids) or None,
                    "status_reason": reason,
                    "verifier_receipt_sha256": receipt_sha,
                    "cursor": receipt.cursor,
                    "diff_summary": tuple(diff_lines),
                    "feedback": tuple(feedback_by_iter.get(it, ())),
                }
            )
            receipt_links.append(
                VerifierReceiptLink(
                    role="callback_receipt",
                    locator=f"receipt://{run_id}#cursor={receipt.cursor}",
                    content_sha256=receipt_sha,
                    cursor=receipt.cursor,
                )
            )

        elif cb is Callback.CANDIDATE_REJECTED:
            it = int(ev.get("iteration", 0))
            pidx = selected_parent.get(it)
            parent_key = candidate_key(pidx) if pidx is not None else None
            parent_obj = candidates_by_idx.get(pidx) if pidx is not None else None
            old_s = ev.get("old_score")
            new_s = ev.get("new_score")
            p_score = float(old_s) if isinstance(old_s, (int, float)) and not isinstance(old_s, bool) else None
            c_score = float(new_s) if isinstance(new_s, (int, float)) and not isinstance(new_s, bool) else None
            d_parent = (c_score - p_score) if (c_score is not None and p_score is not None) else None
            diff_lines = _prompt_diff_lines(
                parent_obj["prompt"] if parent_obj else None, proposals.get(it)
            )
            raw_reason = str(ev.get("reason") or "candidate_rejected")
            iterations_raw.append(
                {
                    "iteration": it,
                    "candidate_id": proposal_key(it),
                    "candidate_idx": None,
                    "status": GepaCandidateStatus.REJECTED,
                    "parent_id": parent_key,
                    "parent_ids": (parent_key,) if parent_key else (),
                    "split": "train_minibatch",
                    "evaluation_slice": None,
                    "score": c_score,
                    "parent_score": p_score,
                    # Never subtract train minibatch score from valset baseline!
                    "delta_vs_baseline": None,
                    "delta_vs_parent": d_parent,
                    "evaluated_examples": None,
                    "total_examples": None,
                    "status_reason": f"{raw_reason} (train_minibatch)",
                    "verifier_receipt_sha256": receipt_sha,
                    "cursor": receipt.cursor,
                    "diff_summary": tuple(diff_lines),
                    "feedback": tuple(feedback_by_iter.get(it, ())),
                }
            )
            receipt_links.append(
                VerifierReceiptLink(
                    role="callback_receipt",
                    locator=f"receipt://{run_id}#cursor={receipt.cursor}",
                    content_sha256=receipt_sha,
                    cursor=receipt.cursor,
                )
            )

        elif cb is Callback.EVALUATION_SKIPPED:
            it = int(ev.get("iteration", 0))
            cidx_raw = ev.get("candidate_idx")
            pidx = (
                cidx_raw
                if type(cidx_raw) is int and cidx_raw >= 0
                else selected_parent.get(it)
            )
            parent_key = candidate_key(pidx) if pidx is not None else None
            # Upstream emits candidate_idx for the selected parent when skipping reflection/eval
            # on an iteration (e.g. reason="all_scores_perfect"); name the skipped iteration by
            # its proposal key so it never collides with an accepted candidate in the archive.
            cand_id = proposal_key(it)
            raw_reason = str(ev.get("reason") or "evaluation_skipped")
            iterations_raw.append(
                {
                    "iteration": it,
                    "candidate_id": cand_id,
                    "candidate_idx": None,
                    "status": GepaCandidateStatus.SKIPPED,
                    "parent_id": parent_key,
                    "parent_ids": (parent_key,) if parent_key else (),
                    "split": str(ev.get("split") or "valset"),
                    "evaluation_slice": None,
                    "score": None,
                    "parent_score": None,
                    "delta_vs_baseline": None,
                    "delta_vs_parent": None,
                    "evaluated_examples": 0,
                    "total_examples": ev.get("total_examples") if type(ev.get("total_examples")) is int else None,
                    "status_reason": raw_reason,
                    "verifier_receipt_sha256": receipt_sha,
                    "cursor": receipt.cursor,
                    "diff_summary": (),
                    "feedback": tuple(feedback_by_iter.get(it, ())),
                }
            )
            receipt_links.append(
                VerifierReceiptLink(
                    role="callback_receipt",
                    locator=f"receipt://{run_id}#cursor={receipt.cursor}",
                    content_sha256=receipt_sha,
                    cursor=receipt.cursor,
                )
            )

        elif cb is Callback.MERGE_REJECTED:
            it = int(ev.get("iteration", 0))
            raw_parents = ev.get("parent_ids") or []
            parent_keys = tuple(candidate_key(int(p)) for p in raw_parents if type(p) is int and p >= 0)
            raw_reason = str(ev.get("reason") or "merge_rejected")
            iterations_raw.append(
                {
                    "iteration": it,
                    "candidate_id": f"merge-it{it}",
                    "candidate_idx": None,
                    "status": GepaCandidateStatus.REJECTED,
                    "parent_id": parent_keys[0] if parent_keys else None,
                    "parent_ids": parent_keys,
                    "split": "train_minibatch",
                    "evaluation_slice": None,
                    "score": None,
                    "parent_score": None,
                    "delta_vs_baseline": None,
                    "delta_vs_parent": None,
                    "evaluated_examples": None,
                    "total_examples": None,
                    "status_reason": raw_reason,
                    "verifier_receipt_sha256": receipt_sha,
                    "cursor": receipt.cursor,
                    "diff_summary": (),
                    "feedback": (),
                }
            )
            receipt_links.append(
                VerifierReceiptLink(
                    role="callback_receipt",
                    locator=f"receipt://{run_id}#cursor={receipt.cursor}",
                    content_sha256=receipt_sha,
                    cursor=receipt.cursor,
                )
            )

        elif cb is Callback.ERROR:
            it = int(ev.get("iteration", 0))
            pidx = selected_parent.get(it)
            parent_key = candidate_key(pidx) if pidx is not None else None
            parent_obj = candidates_by_idx.get(pidx) if pidx is not None else None
            exc_info = ev.get("exception")
            if isinstance(exc_info, Mapping):
                exc_type = str(exc_info.get("type") or "Error")
                exc_msg = str(exc_info.get("message") or "")
                detail = f"{exc_type}: {exc_msg}".strip(": ")
            else:
                detail = str(exc_info or "error")
            is_eval_open = open_evals.get(it, 0) > 0
            status = GepaCandidateStatus.INVALID if is_eval_open else GepaCandidateStatus.FAILED
            prefix = "invalid evaluation" if is_eval_open else "upstream error"
            diff_lines = _prompt_diff_lines(
                parent_obj["prompt"] if parent_obj else None, proposals.get(it)
            )
            iterations_raw.append(
                {
                    "iteration": it,
                    "candidate_id": proposal_key(it),
                    "candidate_idx": None,
                    "status": status,
                    "parent_id": parent_key,
                    "parent_ids": (parent_key,) if parent_key else (),
                    "split": "valset",
                    "evaluation_slice": None,
                    "score": None,
                    "parent_score": None,
                    "delta_vs_baseline": None,
                    "delta_vs_parent": None,
                    "evaluated_examples": 0,
                    "total_examples": len(seed_case_ids) or None,
                    "status_reason": f"{prefix}: {detail}",
                    "verifier_receipt_sha256": receipt_sha,
                    "cursor": receipt.cursor,
                    "diff_summary": tuple(diff_lines),
                    "feedback": tuple(feedback_by_iter.get(it, ())),
                }
            )
            receipt_links.append(
                VerifierReceiptLink(
                    role="callback_receipt",
                    locator=f"receipt://{run_id}#cursor={receipt.cursor}",
                    content_sha256=receipt_sha,
                    cursor=receipt.cursor,
                )
            )

    # Determine Pareto frontier IDs and incumbent.
    if pareto_indices:
        pareto_ids = tuple(candidate_key(idx) for idx in pareto_indices)
    else:
        # Derive non-dominated single-objective frontier from best valset score(s).
        evaluated_val = [
            row
            for row in iterations_raw
            if row["status"] in (GepaCandidateStatus.SEED, GepaCandidateStatus.ACCEPTED)
            and row["score"] is not None
        ]
        if evaluated_val:
            max_score = max(row["score"] for row in evaluated_val)
            pareto_ids = tuple(
                dict.fromkeys(
                    row["candidate_id"]
                    for row in evaluated_val
                    if abs(row["score"] - max_score) <= _EPSILON
                )
            )
        else:
            pareto_ids = ()

    pareto_set = set(pareto_ids)
    # Identify incumbent (highest valset score; tie-break lowest candidate_idx).
    best_row = max(
        (
            row
            for row in iterations_raw
            if row["status"] in (GepaCandidateStatus.SEED, GepaCandidateStatus.ACCEPTED)
            and row["score"] is not None
        ),
        key=lambda row: (row["score"], -(row["candidate_idx"] if row["candidate_idx"] is not None else 10**9)),
        default=None,
    )
    incumbent_id = best_row["candidate_id"] if best_row is not None else None

    iterations: list[GepaCandidateIteration] = []
    for row in iterations_raw:
        cid = row["candidate_id"]
        iterations.append(
            GepaCandidateIteration(
                iteration=row["iteration"],
                candidate_id=cid,
                status=row["status"],
                parent_id=row["parent_id"],
                parent_ids=row["parent_ids"],
                on_pareto_front=cid in pareto_set,
                is_incumbent=cid == incumbent_id,
                split=row["split"],
                evaluation_slice=row["evaluation_slice"],
                score=row["score"],
                parent_score=row["parent_score"],
                delta_vs_baseline=row["delta_vs_baseline"],
                delta_vs_parent=row["delta_vs_parent"],
                evaluated_examples=row["evaluated_examples"],
                total_examples=row["total_examples"],
                status_reason=row["status_reason"],
                verifier_receipt_sha256=row["verifier_receipt_sha256"],
                cursor=row["cursor"],
                diff_summary=row["diff_summary"],
                feedback=row["feedback"],
            )
        )

    base_slice = declared_slice
    if base_slice is None and seed_case_ids:
        base_slice = GepaEvalSlice(
            slice_id=f"valset:{canonical_sha256(list(seed_case_ids))[:12]}",
            split="valset",
            case_ids=seed_case_ids,
        )

    return {
        "lifecycle": lifecycle,
        "iterations": iterations,
        "pareto_frontier_ids": pareto_ids,
        "evaluation_slice": base_slice,
        "metric_calls_used": metric_calls_used,
        "metric_calls_budget": metric_calls_budget,
        "receipt_links": receipt_links,
        "lever": inferred_lever,
        "scrubbed_categories": tuple(dict.fromkeys(scrubbed_cats)),
    }


def _extract_from_fold(fold: GepaAiFold, *, declared_slice: GepaEvalSlice | None = None) -> dict[str, Any]:
    """Convert a ``GepaAiFold`` into candidate iterations and metadata."""
    pareto_ids = (
        tuple(candidate_key(idx) for idx in fold.pareto_front)
        if fold.pareto_front
        else ()
    )
    seed = fold.candidates.get(0)
    seed_case_ids = tuple(sorted(seed.val_scores.keys())) if seed is not None else tuple(fold.valset_ids)
    val_slice = declared_slice or GepaEvalSlice(
        slice_id=f"{fold.val_split}:{canonical_sha256(list(seed_case_ids))[:12]}" if seed_case_ids else f"{fold.val_split}:default",
        split=fold.val_split,
        case_ids=seed_case_ids,
    )
    best = max(fold.candidates.values(), key=lambda c: (c.val_mean, -c.index), default=None)
    incumbent_id = candidate_key(best.index) if best is not None else None
    if not pareto_ids and incumbent_id is not None:
        pareto_ids = (incumbent_id,)
    pareto_set = set(pareto_ids)

    iterations: list[GepaCandidateIteration] = []
    if seed is not None:
        iterations.append(
            GepaCandidateIteration(
                iteration=0,
                candidate_id=candidate_key(0),
                status=GepaCandidateStatus.SEED,
                parent_id=None,
                parent_ids=(),
                on_pareto_front=candidate_key(0) in pareto_set,
                is_incumbent=candidate_key(0) == incumbent_id,
                split=fold.val_split,
                evaluation_slice=val_slice,
                score=seed.val_mean,
                delta_vs_baseline=0.0,
                evaluated_examples=len(seed.val_scores) or None,
                total_examples=len(fold.valset_ids) or len(seed.val_scores) or None,
                status_reason="seed candidate",
            )
        )

    for idx, row in enumerate(fold.lineage, start=1):
        cid = str(row["candidate"])
        disp = str(row.get("disposition", "rejected")).lower()
        status = (
            GepaCandidateStatus.ACCEPTED
            if disp == "accepted"
            else GepaCandidateStatus.INVALID
            if disp == "invalid"
            else GepaCandidateStatus.SKIPPED
            if disp == "skipped"
            else GepaCandidateStatus.FAILED
            if disp == "failed"
            else GepaCandidateStatus.REJECTED
        )
        parent = row.get("parent")
        cand_score = row.get("candidate_score")
        parent_score = row.get("parent_score")
        split = fold.val_split if status is GepaCandidateStatus.ACCEPTED else fold.train_split
        d_base: float | None = None
        if status is GepaCandidateStatus.ACCEPTED and seed is not None and isinstance(cand_score, (int, float)):
            c_idx = int(cid[1:]) if cid.startswith("c") and cid[1:].isdigit() else None
            c_obj = fold.candidates.get(c_idx) if c_idx is not None else None
            if c_obj is not None and set(c_obj.val_scores.keys()) == set(seed.val_scores.keys()) and seed.val_scores:
                d_base = math.fsum(
                    c_obj.val_scores[k] - seed.val_scores[k] for k in seed.val_scores
                ) / len(seed.val_scores)
        d_parent = (
            float(cand_score) - float(parent_score)
            if isinstance(cand_score, (int, float)) and isinstance(parent_score, (int, float))
            else None
        )
        it_num = int(cid[2:]) if cid.startswith("it") and cid[2:].isdigit() else idx
        iterations.append(
            GepaCandidateIteration(
                iteration=it_num,
                candidate_id=cid,
                status=status,
                parent_id=str(parent) if parent else None,
                parent_ids=(str(parent),) if parent else (),
                on_pareto_front=cid in pareto_set,
                is_incumbent=cid == incumbent_id,
                split=split,
                evaluation_slice=val_slice if status is GepaCandidateStatus.ACCEPTED else None,
                score=float(cand_score) if isinstance(cand_score, (int, float)) else None,
                parent_score=float(parent_score) if isinstance(parent_score, (int, float)) else None,
                delta_vs_baseline=d_base,
                delta_vs_parent=d_parent,
                status_reason=str(row.get("reason") or ""),
                diff_summary=tuple(row.get("diff") or ()),
                feedback=tuple(row.get("feedback") or ()),
            )
        )

    return {
        "lifecycle": fold.phase,
        "iterations": iterations,
        "pareto_frontier_ids": pareto_ids,
        "evaluation_slice": val_slice,
        "metric_calls_used": fold.metric_calls,
        "metric_calls_budget": fold.metric_calls_budget,
        "held_out": fold.held_out,
        "lever": fold.lever,
        "receipt_links": [],
        "scrubbed_categories": (),
    }


def _extract_from_state_dict(
    state: Mapping[str, Any], *, declared_slice: GepaEvalSlice | None = None
) -> dict[str, Any]:
    """Convert a ``gepa-ai-state`` dict (from ``project_state``) into candidate iterations."""
    scrubbed_state, cats = scrub_gepa_payload(state)
    frontier_rows = scrubbed_state.get("frontier") or []
    pareto_ids = tuple(
        str(row["id"])
        for row in frontier_rows
        if isinstance(row, Mapping) and row.get("id")
    )
    pareto_set = set(pareto_ids)
    inc = scrubbed_state.get("incumbent")
    incumbent_id = str(inc["id"]) if isinstance(inc, Mapping) and inc.get("id") else None
    seed_score = scrubbed_state.get("seed_score")
    splits = scrubbed_state.get("splits") if isinstance(scrubbed_state.get("splits"), Mapping) else {}
    val_split = str(splits.get("validation") or "valset")
    train_split = str(splits.get("train") or "train_minibatch")
    val_slice = declared_slice or GepaEvalSlice(slice_id=f"{val_split}:state", split=val_split)

    iterations: list[GepaCandidateIteration] = []
    if seed_score is not None:
        iterations.append(
            GepaCandidateIteration(
                iteration=0,
                candidate_id="c0",
                status=GepaCandidateStatus.SEED,
                on_pareto_front="c0" in pareto_set,
                is_incumbent=incumbent_id == "c0",
                split=val_split,
                evaluation_slice=val_slice,
                score=float(seed_score),
                delta_vs_baseline=0.0,
                status_reason="seed candidate",
            )
        )

    seen_failed_ids: set[str] = set()
    for idx, row in enumerate(scrubbed_state.get("lineage") or (), start=1):
        if not isinstance(row, Mapping):
            continue
        cid = str(row.get("candidate") or f"it{idx}")
        disp = str(row.get("disposition") or "rejected").lower()
        status = (
            GepaCandidateStatus.ACCEPTED
            if disp == "accepted"
            else GepaCandidateStatus.INVALID
            if disp == "invalid"
            else GepaCandidateStatus.SKIPPED
            if disp == "skipped"
            else GepaCandidateStatus.FAILED
            if disp == "failed"
            else GepaCandidateStatus.REJECTED
        )
        if status in _NON_EVALUATED_STATUSES:
            seen_failed_ids.add(cid)
        c_score = row.get("candidate_score")
        p_score = row.get("parent_score")
        d_base = (
            float(c_score) - float(seed_score)
            if status is GepaCandidateStatus.ACCEPTED
            and isinstance(c_score, (int, float))
            and isinstance(seed_score, (int, float))
            else None
        )
        d_parent = (
            float(c_score) - float(p_score)
            if isinstance(c_score, (int, float)) and isinstance(p_score, (int, float))
            else None
        )
        it_num = int(cid[2:]) if cid.startswith("it") and cid[2:].isdigit() else idx
        iterations.append(
            GepaCandidateIteration(
                iteration=it_num,
                candidate_id=cid,
                status=status,
                parent_id=str(row["parent"]) if row.get("parent") else None,
                on_pareto_front=cid in pareto_set,
                is_incumbent=cid == incumbent_id,
                split=val_split if status is GepaCandidateStatus.ACCEPTED else train_split,
                evaluation_slice=val_slice if status is GepaCandidateStatus.ACCEPTED else None,
                score=float(c_score) if isinstance(c_score, (int, float)) else None,
                parent_score=float(p_score) if isinstance(p_score, (int, float)) else None,
                delta_vs_baseline=d_base,
                delta_vs_parent=d_parent,
                status_reason=str(row.get("reason") or ""),
                diff_summary=tuple(row.get("diff") or ()),
                feedback=tuple(row.get("feedback") or ()),
            )
        )

    for idx, fail in enumerate(scrubbed_state.get("failed_attempts") or (), start=1):
        if not isinstance(fail, Mapping):
            continue
        cid = str(fail.get("candidate") or f"failed-{idx}")
        if cid in seen_failed_ids:
            continue
        it_num = int(cid[2:]) if cid.startswith("it") and cid[2:].isdigit() else len(iterations)
        iterations.append(
            GepaCandidateIteration(
                iteration=it_num,
                candidate_id=cid,
                status=GepaCandidateStatus.FAILED,
                split=val_split,
                status_reason=str(fail.get("reason") or "failed_attempt"),
            )
        )

    eval_budget = scrubbed_state.get("eval_budget") if isinstance(scrubbed_state.get("eval_budget"), Mapping) else {}
    return {
        "lifecycle": str(scrubbed_state.get("phase") or "completed"),
        "iterations": iterations,
        "pareto_frontier_ids": pareto_ids,
        "evaluation_slice": val_slice,
        "metric_calls_used": eval_budget.get("used"),
        "metric_calls_budget": eval_budget.get("total"),
        "receipt_links": [],
        "scrubbed_categories": cats,
    }


def _coerce_iteration(
    item: GepaCandidateIteration | Mapping[str, Any],
) -> tuple[GepaCandidateIteration, tuple[str, ...]]:
    if isinstance(item, GepaCandidateIteration):
        return item, item.scrubbed_categories
    if isinstance(item, Mapping):
        scrubbed, cats = scrub_gepa_payload(dict(item))
        raw_slice = scrubbed.get("evaluation_slice")
        eval_slice = (
            raw_slice
            if isinstance(raw_slice, GepaEvalSlice)
            else _slice_from_mapping(raw_slice)
            if isinstance(raw_slice, Mapping)
            else None
        )
        raw_parents = scrubbed.get("parent_ids") or ()
        parent_ids = tuple(str(p) for p in raw_parents) if isinstance(raw_parents, (list, tuple)) else ()
        cand = GepaCandidateIteration(
            iteration=int(scrubbed["iteration"]),
            candidate_id=str(scrubbed["candidate_id"]),
            status=GepaCandidateStatus(str(scrubbed["status"]).lower()),
            parent_id=scrubbed.get("parent_id"),
            parent_ids=parent_ids,
            on_pareto_front=bool(scrubbed.get("on_pareto_front", False)),
            is_incumbent=bool(scrubbed.get("is_incumbent", False)),
            split=str(scrubbed.get("split") or (eval_slice.split if eval_slice else "valset")),
            evaluation_slice=eval_slice,
            score=scrubbed.get("score"),
            parent_score=scrubbed.get("parent_score"),
            delta_vs_baseline=scrubbed.get("delta_vs_baseline"),
            delta_vs_parent=scrubbed.get("delta_vs_parent"),
            evaluated_examples=scrubbed.get("evaluated_examples"),
            total_examples=scrubbed.get("total_examples"),
            status_reason=scrubbed.get("status_reason"),
            verifier_receipt_sha256=scrubbed.get("verifier_receipt_sha256"),
            cursor=scrubbed.get("cursor"),
            diff_summary=tuple(scrubbed.get("diff_summary") or ()),
            feedback=tuple(scrubbed.get("feedback") or ()),
            scrubbed_categories=cats,
        )
        return cand, tuple(dict.fromkeys((*cats, *cand.scrubbed_categories)))
    raise GepaEvidenceError(
        "invalid_iteration",
        f"Expected GepaCandidateIteration or dict, got {type(item).__name__}",
    )


def _coerce_receipt_link(
    item: VerifierReceiptLink | EvidenceCitation | Mapping[str, Any] | Any,
    *,
    default_role: str = "verifier_receipt",
) -> VerifierReceiptLink:
    if isinstance(item, VerifierReceiptLink):
        return item
    if isinstance(item, EvidenceCitation):
        return VerifierReceiptLink(
            role=item.role,
            locator=item.locator,
            content_sha256=item.content_sha256,
        )
    if hasattr(item, "locator") and hasattr(item, "content_sha256"):
        # Compatible with synth_code.local_index_readonly.IndexExcerpt from hillclimb_evidence.
        role = str(getattr(item, "role", None) or default_role)
        return VerifierReceiptLink(
            role=role,
            locator=str(item.locator),
            content_sha256=str(item.content_sha256),
        )
    if isinstance(item, Mapping):
        return VerifierReceiptLink(
            role=str(item.get("role") or default_role),
            locator=str(item["locator"]),
            content_sha256=str(item["content_sha256"]),
            verified=bool(item.get("verified", True)),
            cursor=item.get("cursor"),
        )
    raise GepaEvidenceError("invalid_receipt_link", f"Unsupported receipt link type: {type(item).__name__}")


# ---------------------------------------------------------------------------
# Public Builder: build_gepa_evidence_view
# ---------------------------------------------------------------------------


def build_gepa_evidence_view(
    source: (
        RedactedReceiptBundle
        | GepaAiFold
        | Sequence[Receipt | Mapping[str, Any] | GepaCandidateIteration]
        | Mapping[str, Any]
    ),
    *,
    run_id: str | None = None,
    provenance: GepaProvenance | UpstreamIdentity | Mapping[str, Any] | None = None,
    plugin_id: str = DEFAULT_PLUGIN_ID,
    plugin_version: str = DEFAULT_PLUGIN_VERSION,
    target: str | None = None,
    lever: str | None = None,
    valset_ids: Sequence[str] = (),
    evaluation_slice: GepaEvalSlice | None = None,
    paired_decision: ComparisonDecision | Mapping[str, Any] | None = None,
    baseline_run: EvaluationRun | None = None,
    candidate_run: EvaluationRun | None = None,
    held_out: HeldOut | Mapping[str, Any] | None = None,
    ledger_excerpts: Sequence[Any] = (),
    extra_receipts: Sequence[VerifierReceiptLink | EvidenceCitation | Mapping[str, Any]] = (),
    enforce_matched_slice: bool = True,
    strict_privacy: bool = False,
) -> GepaEvidenceSummary:
    """Build a polished, tamper-evident :class:`GepaEvidenceSummary` from upstream gepa-ai outputs.

    Accepts any standard upstream ``gepa-ai`` output shape:
    - :class:`~synth_code.gepa_ai_receipts.RedactedReceiptBundle` (or its JSON dict),
    - :class:`~synth_code.gepa_ai_glyph.GepaAiFold`,
    - sequence of :class:`~synth_code.gepa_ai_receipts.Receipt` (or receipt dicts),
    - upstream fixture / adapter dict (with ``receipts``, ``upstream``, ``splits``, ``heldout``),
    - ``gepa-ai-state`` snapshot dict (from ``project_state``),
    - sequence of :class:`GepaCandidateIteration` (or dicts).

    Enforces matched-slice / same-eval comparisons before computing any paired delta,
    retains failed/invalid/skipped candidates in the denominator, links all SHA-256
    verifier receipts, and scrubs nested credentials safely.
    """
    if strict_privacy:
        if isinstance(source, (Mapping, list, tuple)):
            assert_privacy_safe(source, shareable=False)
        elif isinstance(source, RedactedReceiptBundle):
            assert_privacy_safe(source.as_json(), shareable=False)

    scrubbed_cats: list[str] = []
    receipt_links: list[VerifierReceiptLink] = []
    inferred_run_id = run_id
    inferred_upstream: GepaProvenance | UpstreamIdentity | Mapping[str, Any] | None = provenance
    inferred_target = target
    inferred_lever = lever
    inferred_valset_ids = tuple(valset_ids)
    inferred_held_out = held_out
    inferred_decision = paired_decision
    inferred_slice = evaluation_slice
    inferred_plugin_id = plugin_id
    inferred_plugin_version = plugin_version

    iterations: list[GepaCandidateIteration] = []
    pareto_ids: tuple[str, ...] = ()
    lifecycle = "completed"
    metric_calls_used: int | None = None
    metric_calls_budget: int | None = None

    # 1. Dispatch & extract from the upstream source shape.
    if isinstance(source, RedactedReceiptBundle):
        inferred_run_id = inferred_run_id or source.run_id
        if inferred_upstream is None:
            inferred_upstream = source.upstream
        receipt_links.append(
            VerifierReceiptLink(
                role="receipt_bundle",
                locator=f"bundle://{inferred_run_id}",
                content_sha256=source.bundle_sha256,
            )
        )
        for citation in source.citations:
            receipt_links.append(_coerce_receipt_link(citation))
        if inferred_decision is None and source.decision is not None:
            inferred_decision = source.decision
        folded = _fold_receipts_to_iterations(
            source.receipts,
            run_id=inferred_run_id,
            valset_ids=inferred_valset_ids,
            lever=inferred_lever,
            declared_slice=inferred_slice,
        )
        lifecycle = folded["lifecycle"]
        iterations = folded["iterations"]
        pareto_ids = folded["pareto_frontier_ids"]
        inferred_slice = inferred_slice or folded["evaluation_slice"]
        metric_calls_used = folded["metric_calls_used"]
        metric_calls_budget = folded["metric_calls_budget"]
        inferred_lever = inferred_lever or folded["lever"]
        receipt_links.extend(folded["receipt_links"])
        scrubbed_cats.extend(folded["scrubbed_categories"])

    elif isinstance(source, GepaAiFold):
        inferred_run_id = inferred_run_id or "gepa-ai-run"
        extracted = _extract_from_fold(source, declared_slice=inferred_slice)
        lifecycle = extracted["lifecycle"]
        iterations = extracted["iterations"]
        pareto_ids = extracted["pareto_frontier_ids"]
        inferred_slice = inferred_slice or extracted["evaluation_slice"]
        metric_calls_used = extracted["metric_calls_used"]
        metric_calls_budget = extracted["metric_calls_budget"]
        inferred_lever = inferred_lever or extracted["lever"]
        if inferred_held_out is None:
            inferred_held_out = extracted["held_out"]

    elif isinstance(source, Mapping):
        if source.get("schema") == BUNDLE_SCHEMA:
            bundle = RedactedReceiptBundle.from_json(source)
            return build_gepa_evidence_view(
                bundle,
                run_id=run_id,
                provenance=provenance,
                plugin_id=plugin_id,
                plugin_version=plugin_version,
                target=target,
                lever=lever,
                valset_ids=valset_ids,
                evaluation_slice=evaluation_slice,
                paired_decision=paired_decision,
                baseline_run=baseline_run,
                candidate_run=candidate_run,
                held_out=held_out,
                ledger_excerpts=ledger_excerpts,
                extra_receipts=extra_receipts,
                enforce_matched_slice=enforce_matched_slice,
                strict_privacy=False,
            )

        inferred_run_id = inferred_run_id or str(source.get("run_id") or source.get("run") or "gepa-ai-run")
        inferred_target = inferred_target or (
            str(source["target"]) if isinstance(source.get("target"), str) else None
        )
        inferred_lever = inferred_lever or (
            str(source["lever"]) if isinstance(source.get("lever"), str) else None
        )
        raw_plugin = source.get("plugin")
        if isinstance(raw_plugin, Mapping):
            inferred_plugin_id = str(raw_plugin.get("id") or inferred_plugin_id)
            inferred_plugin_version = str(raw_plugin.get("version") or inferred_plugin_version)
        if inferred_upstream is None:
            inferred_upstream = source.get("provenance") or source.get("upstream")
        if inferred_slice is None and isinstance(source.get("evaluation_slice"), Mapping):
            inferred_slice = _slice_from_mapping(source["evaluation_slice"])
        if inferred_held_out is None:
            raw_ho = source.get("heldout") if "heldout" in source else source.get("held_out")
            if isinstance(raw_ho, (HeldOut, Mapping)) and "seed_scores" in raw_ho and "best_scores" in raw_ho:
                inferred_held_out = raw_ho
        if inferred_decision is None and (source.get("paired_decision") or source.get("decision")):
            inferred_decision = source.get("paired_decision") or source.get("decision")
        if not inferred_valset_ids and isinstance(source.get("splits"), Mapping):
            splits_map = source["splits"]
            for key in ("val_pareto", "valset", "validation"):
                val_list = splits_map.get(key)
                if isinstance(val_list, list) and val_list:
                    inferred_valset_ids = tuple(str(x) for x in val_list)
                    break

        if isinstance(source.get("verifier_receipts"), Sequence) and not isinstance(
            source.get("verifier_receipts"), (str, bytes)
        ):
            for link_item in source["verifier_receipts"]:
                receipt_links.append(_coerce_receipt_link(link_item))

        if "receipts" in source and isinstance(source["receipts"], Sequence):
            folded = _fold_receipts_to_iterations(
                source["receipts"],
                run_id=inferred_run_id,
                valset_ids=inferred_valset_ids,
                lever=inferred_lever,
                declared_slice=inferred_slice,
            )
            lifecycle = str(source.get("lifecycle") or folded["lifecycle"])
            iterations = folded["iterations"]
            pareto_ids = folded["pareto_frontier_ids"]
            inferred_slice = inferred_slice or folded["evaluation_slice"]
            metric_calls_used = folded["metric_calls_used"]
            metric_calls_budget = folded["metric_calls_budget"]
            inferred_lever = inferred_lever or folded["lever"]
            receipt_links.extend(folded["receipt_links"])
            scrubbed_cats.extend(folded["scrubbed_categories"])
        elif "iterations" in source or "candidates" in source:
            raw_items = source.get("iterations") if "iterations" in source else source.get("candidates")
            if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
                raise GepaEvidenceError("invalid_iterations", "iterations/candidates must be a sequence")
            for item in raw_items:
                coerced, icats = _coerce_iteration(item)
                scrubbed_cats.extend(icats)
                iterations.append(coerced)
            lifecycle = str(source.get("lifecycle") or "completed")
            if isinstance(source.get("pareto_frontier_ids"), Sequence):
                pareto_ids = tuple(str(x) for x in source["pareto_frontier_ids"])
            metric_calls_used = source.get("metric_calls_used")
            metric_calls_budget = source.get("metric_calls_budget")
        else:
            extracted = _extract_from_state_dict(source, declared_slice=inferred_slice)
            lifecycle = extracted["lifecycle"]
            iterations = extracted["iterations"]
            pareto_ids = extracted["pareto_frontier_ids"]
            inferred_slice = inferred_slice or extracted["evaluation_slice"]
            metric_calls_used = extracted["metric_calls_used"]
            metric_calls_budget = extracted["metric_calls_budget"]
            scrubbed_cats.extend(extracted["scrubbed_categories"])

    elif isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
        inferred_run_id = inferred_run_id or "gepa-ai-run"
        items = list(source)
        if not items:
            iterations = []
            lifecycle = "running"
        elif isinstance(items[0], Receipt) or (
            isinstance(items[0], Mapping) and "callback" in items[0] and "event" in items[0]
        ):
            folded = _fold_receipts_to_iterations(
                items,
                run_id=inferred_run_id,
                valset_ids=inferred_valset_ids,
                lever=inferred_lever,
                declared_slice=inferred_slice,
            )
            lifecycle = folded["lifecycle"]
            iterations = folded["iterations"]
            pareto_ids = folded["pareto_frontier_ids"]
            inferred_slice = inferred_slice or folded["evaluation_slice"]
            metric_calls_used = folded["metric_calls_used"]
            metric_calls_budget = folded["metric_calls_budget"]
            inferred_lever = inferred_lever or folded["lever"]
            receipt_links.extend(folded["receipt_links"])
            scrubbed_cats.extend(folded["scrubbed_categories"])
        else:
            for item in items:
                coerced, icats = _coerce_iteration(item)
                scrubbed_cats.extend(icats)
                iterations.append(coerced)
    else:
        raise GepaEvidenceError(
            "unsupported_source",
            f"Unsupported gepa-ai evidence source type: {type(source).__name__}",
        )

    final_run_id = _require_non_empty(inferred_run_id or "gepa-ai-run", "run_id")
    final_run_id, run_cats = _scrub_string(final_run_id)
    scrubbed_cats.extend(run_cats)

    # 2. Build provenance (exact upstream producer & plugin version).
    prov, prov_cats = GepaProvenance.from_upstream(
        inferred_upstream,
        plugin_id=inferred_plugin_id,
        plugin_version=inferred_plugin_version,
        target=inferred_target,
        lever=inferred_lever,
    )
    scrubbed_cats.extend(prov_cats)

    # 3. Identify baseline, enforce matched-slice / same-eval comparisons across iterations.
    baseline_iter = next(
        (it for it in iterations if it.status is GepaCandidateStatus.SEED),
        None,
    )
    if baseline_iter is None:
        baseline_iter = next((it for it in iterations if it.is_evaluated), None)

    baseline_slice = inferred_slice or (baseline_iter.evaluation_slice if baseline_iter else None)
    baseline_id = baseline_iter.candidate_id if baseline_iter else None
    baseline_score = baseline_iter.score if baseline_iter else None

    normalized_iterations: list[GepaCandidateIteration] = []
    for it in iterations:
        scrubbed_cats.extend(it.scrubbed_categories)
        cand_slice = it.evaluation_slice
        delta_base = it.delta_vs_baseline

        if (
            enforce_matched_slice
            and baseline_slice is not None
            and cand_slice is not None
            and it.status in (GepaCandidateStatus.SEED, GepaCandidateStatus.ACCEPTED)
        ):
            baseline_slice.assert_matched(
                cand_slice,
                context=f"candidate {it.candidate_id!r} vs baseline {baseline_id!r}",
            )
            if delta_base is None and baseline_score is not None and it.score is not None:
                delta_base = it.score - baseline_score
        elif (
            enforce_matched_slice
            and baseline_slice is not None
            and cand_slice is not None
            and delta_base is not None
        ):
            baseline_slice.assert_matched(
                cand_slice,
                context=f"candidate {it.candidate_id!r} delta_vs_baseline",
            )
        elif (
            delta_base is None
            and baseline_score is not None
            and it.score is not None
            and it.status in (GepaCandidateStatus.SEED, GepaCandidateStatus.ACCEPTED)
            and baseline_iter is not None
            and it.split == baseline_iter.split
            and (baseline_slice is None or cand_slice is None or baseline_slice.is_matched(cand_slice))
        ):
            delta_base = it.score - baseline_score

        normalized_iterations.append(
            GepaCandidateIteration(
                iteration=it.iteration,
                candidate_id=it.candidate_id,
                status=it.status,
                parent_id=it.parent_id,
                parent_ids=it.parent_ids,
                on_pareto_front=it.on_pareto_front,
                is_incumbent=it.is_incumbent,
                split=it.split,
                evaluation_slice=cand_slice,
                score=it.score,
                parent_score=it.parent_score,
                delta_vs_baseline=delta_base,
                delta_vs_parent=it.delta_vs_parent,
                evaluated_examples=it.evaluated_examples,
                total_examples=it.total_examples,
                status_reason=it.status_reason,
                verifier_receipt_sha256=it.verifier_receipt_sha256,
                cursor=it.cursor,
                diff_summary=it.diff_summary,
                feedback=it.feedback,
                scrubbed_categories=it.scrubbed_categories,
            )
        )

    # Determine incumbent & Pareto frontier if not explicitly flagged.
    evaluated_primary = [
        it
        for it in normalized_iterations
        if it.status in (GepaCandidateStatus.SEED, GepaCandidateStatus.ACCEPTED)
        and it.score is not None
    ]
    incumbent_iter = next((it for it in normalized_iterations if it.is_incumbent), None)
    if incumbent_iter is None and evaluated_primary:
        incumbent_iter = max(evaluated_primary, key=lambda it: (it.score if it.score is not None else -math.inf, -it.iteration))
    incumbent_id = incumbent_iter.candidate_id if incumbent_iter else None
    incumbent_score = incumbent_iter.score if incumbent_iter else None

    if not pareto_ids:
        explicit_pareto = tuple(
            dict.fromkeys(it.candidate_id for it in normalized_iterations if it.on_pareto_front)
        )
        if explicit_pareto:
            pareto_ids = explicit_pareto
        elif incumbent_id is not None and incumbent_score is not None:
            pareto_ids = tuple(
                dict.fromkeys(
                    it.candidate_id
                    for it in evaluated_primary
                    if it.score is not None and abs(it.score - incumbent_score) <= _EPSILON
                )
            )
    pareto_set = set(pareto_ids)

    final_iterations = tuple(
        GepaCandidateIteration(
            iteration=it.iteration,
            candidate_id=it.candidate_id,
            status=it.status,
            parent_id=it.parent_id,
            parent_ids=it.parent_ids,
            on_pareto_front=it.on_pareto_front or (it.candidate_id in pareto_set),
            is_incumbent=it.candidate_id == incumbent_id,
            split=it.split,
            evaluation_slice=it.evaluation_slice,
            score=it.score,
            parent_score=it.parent_score,
            delta_vs_baseline=it.delta_vs_baseline,
            delta_vs_parent=it.delta_vs_parent,
            evaluated_examples=it.evaluated_examples,
            total_examples=it.total_examples,
            status_reason=it.status_reason,
            verifier_receipt_sha256=it.verifier_receipt_sha256,
            cursor=it.cursor,
            diff_summary=it.diff_summary,
            feedback=it.feedback,
            scrubbed_categories=it.scrubbed_categories,
        )
        for it in normalized_iterations
    )

    # 4. Matched-slice paired delta comparison (strict fail-closed parity!).
    paired_delta: PairedDeltaSummary | None = None
    if baseline_run is not None or candidate_run is not None:
        if baseline_run is None or candidate_run is None:
            raise GepaEvidenceError(
                "incomplete_paired_runs",
                "baseline_run and candidate_run must both be supplied together",
            )
        try:
            validate_cohort_parity(baseline_run, candidate_run)
            computed_decision = compare_paired_runs(baseline_run, candidate_run)
        except CohortMismatchError as exc:
            raise GepaSliceMismatchError(
                _map_mismatch_reason(exc.reason),
                exc.detail,
                baseline_slice=_slice_from_eval_run(baseline_run),
                candidate_slice=_slice_from_eval_run(candidate_run),
                mismatched_fields=(exc.reason.value,),
            ) from exc
        paired_delta, decision_links = _paired_summary_from_decision(
            computed_decision,
            baseline_label=baseline_run.label,
            candidate_label=candidate_run.label,
            evaluation_slice=_slice_from_eval_run(baseline_run),
        )
        receipt_links.extend(decision_links)
    elif inferred_decision is not None:
        if isinstance(inferred_decision, ComparisonDecision):
            paired_delta, decision_links = _paired_summary_from_decision(inferred_decision)
            receipt_links.extend(decision_links)
        elif isinstance(inferred_decision, Mapping) and inferred_decision.get("schema") == "synth.paired-comparison-decision.v1":
            if "case_deltas" in inferred_decision and "spend" in inferred_decision:
                parsed_dec = ComparisonDecision.from_dict(inferred_decision)
                paired_delta, decision_links = _paired_summary_from_decision(parsed_dec)
                receipt_links.extend(decision_links)
            else:
                # RedactedReceiptBundle compact decision summary dict.
                dec_sha = inferred_decision.get("decision_sha256")
                dec_split = str(inferred_decision.get("split") or "final_test")
                dec_slice = GepaEvalSlice(
                    slice_id=f"{dec_split}:decision",
                    split=dec_split,
                )
                first = inferred_decision.get("first_failing_case")
                paired_delta = PairedDeltaSummary(
                    baseline_candidate_id=str(inferred_decision.get("baseline_run_id") or baseline_id or "c0"),
                    candidate_id=str(inferred_decision.get("candidate_run_id") or incumbent_id or "c1"),
                    split=dec_split,
                    evaluation_slice=dec_slice,
                    baseline_mean=inferred_decision.get("baseline_mean"),
                    candidate_mean=inferred_decision.get("candidate_mean"),
                    mean_delta=inferred_decision.get("mean_delta"),
                    scored_pairs=int(inferred_decision.get("scored_pairs") or 0),
                    total_pairs=int(inferred_decision.get("scored_pairs") or 0),
                    improved_count=int(inferred_decision.get("improved_count") or 0),
                    regressed_count=int(inferred_decision.get("regressed_count") or 0),
                    tied_count=int(inferred_decision.get("tied_count") or 0),
                    decision=inferred_decision.get("decision"),
                    decision_sha256=dec_sha if isinstance(dec_sha, str) else None,
                    rationale=inferred_decision.get("rationale"),
                    first_failing_case_id=first.get("case_id") if isinstance(first, Mapping) else None,
                    first_failing_case_seed=first.get("seed") if isinstance(first, Mapping) else None,
                    first_failing_case_delta=first.get("delta") if isinstance(first, Mapping) else None,
                    first_failing_case_reason=first.get("failure_reason") if isinstance(first, Mapping) else None,
                )
                if isinstance(dec_sha, str) and is_valid_sha256(dec_sha):
                    receipt_links.append(
                        VerifierReceiptLink(
                            role="paired_decision",
                            locator=f"decision://{paired_delta.baseline_candidate_id}..{paired_delta.candidate_id}",
                            content_sha256=dec_sha,
                        )
                    )
    elif inferred_held_out is not None:
        paired_delta = _paired_summary_from_held_out(inferred_held_out)
    elif (
        baseline_iter is not None
        and incumbent_iter is not None
        and baseline_score is not None
        and incumbent_score is not None
        and baseline_slice is not None
    ):
        # Valset matched-slice summary between baseline seed and incumbent.
        mean_d = incumbent_score - baseline_score
        paired_delta = PairedDeltaSummary(
            baseline_candidate_id=baseline_iter.candidate_id,
            candidate_id=incumbent_iter.candidate_id,
            split=baseline_slice.split,
            evaluation_slice=baseline_slice,
            baseline_mean=baseline_score,
            candidate_mean=incumbent_score,
            mean_delta=mean_d,
            scored_pairs=len(baseline_slice.case_ids) if baseline_slice.case_ids else 1,
            total_pairs=len(baseline_slice.case_ids) if baseline_slice.case_ids else 1,
            improved_count=1 if mean_d > _EPSILON else 0,
            regressed_count=1 if mean_d < -_EPSILON else 0,
            tied_count=1 if abs(mean_d) <= _EPSILON else 0,
        )

    # 5. Collect ledger excerpts and extra verifier receipt links (deduplicated).
    for excerpt in ledger_excerpts:
        receipt_links.append(_coerce_receipt_link(excerpt, default_role="ledger_excerpt"))
    for extra in extra_receipts:
        receipt_links.append(_coerce_receipt_link(extra))
    for it in final_iterations:
        if it.verifier_receipt_sha256 is not None:
            has_link = any(
                link.content_sha256 == it.verifier_receipt_sha256 for link in receipt_links
            )
            if not has_link:
                receipt_links.append(
                    VerifierReceiptLink(
                        role="candidate_receipt",
                        locator=f"candidate://{final_run_id}/{it.candidate_id}",
                        content_sha256=it.verifier_receipt_sha256,
                        cursor=it.cursor,
                    )
                )

    dedup_links: list[VerifierReceiptLink] = []
    seen_links: set[tuple[str, str, str]] = set()
    for link in receipt_links:
        key = (link.role, link.locator, link.content_sha256)
        if key not in seen_links:
            seen_links.add(key)
            dedup_links.append(link)

    # 6. Transparent denominator accounting (failed/invalid/skipped NEVER hidden!).
    seed_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.SEED)
    accepted_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.ACCEPTED)
    rejected_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.REJECTED)
    failed_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.FAILED)
    invalid_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.INVALID)
    skipped_count = sum(1 for it in final_iterations if it.status is GepaCandidateStatus.SKIPPED)

    total_proposals = accepted_count + rejected_count + failed_count + invalid_count + skipped_count
    total_iterations = len(final_iterations)
    evaluated_count = sum(1 for it in final_iterations if it.is_evaluated)
    failed_or_skipped = tuple(it for it in final_iterations if it.is_failed_or_skipped)

    acceptance_rate = (accepted_count / total_proposals) if total_proposals > 0 else None
    completion_rate = (evaluated_count / total_iterations) if total_iterations > 0 else None

    unique_cats = tuple(dict.fromkeys(scrubbed_cats))

    unsigned_summary = GepaEvidenceSummary(
        schema=GEPA_EVIDENCE_SCHEMA,
        run_id=final_run_id,
        lifecycle=lifecycle,
        provenance=prov,
        evaluation_slice=baseline_slice,
        baseline_candidate_id=baseline_id,
        baseline_score=baseline_score,
        incumbent_candidate_id=incumbent_id,
        incumbent_score=incumbent_score,
        pareto_frontier_ids=pareto_ids,
        iterations=final_iterations,
        failed_or_skipped=failed_or_skipped,
        paired_delta=paired_delta,
        verifier_receipts=tuple(dedup_links),
        metric_calls_used=metric_calls_used,
        metric_calls_budget=metric_calls_budget,
        total_iterations=total_iterations,
        total_proposals=total_proposals,
        seed_count=seed_count,
        accepted_count=accepted_count,
        rejected_count=rejected_count,
        failed_count=failed_count,
        invalid_count=invalid_count,
        skipped_count=skipped_count,
        acceptance_rate=acceptance_rate,
        completion_rate=completion_rate,
        scrubbed_categories=unique_cats,
        evidence_sha256="0" * 64,
    )
    digest = canonical_sha256(unsigned_summary._unsigned_dict(shareable=False))

    return GepaEvidenceSummary(
        schema=unsigned_summary.schema,
        run_id=unsigned_summary.run_id,
        lifecycle=unsigned_summary.lifecycle,
        provenance=unsigned_summary.provenance,
        evaluation_slice=unsigned_summary.evaluation_slice,
        baseline_candidate_id=unsigned_summary.baseline_candidate_id,
        baseline_score=unsigned_summary.baseline_score,
        incumbent_candidate_id=unsigned_summary.incumbent_candidate_id,
        incumbent_score=unsigned_summary.incumbent_score,
        pareto_frontier_ids=unsigned_summary.pareto_frontier_ids,
        iterations=unsigned_summary.iterations,
        failed_or_skipped=unsigned_summary.failed_or_skipped,
        paired_delta=unsigned_summary.paired_delta,
        verifier_receipts=unsigned_summary.verifier_receipts,
        metric_calls_used=unsigned_summary.metric_calls_used,
        metric_calls_budget=unsigned_summary.metric_calls_budget,
        total_iterations=unsigned_summary.total_iterations,
        total_proposals=unsigned_summary.total_proposals,
        seed_count=unsigned_summary.seed_count,
        accepted_count=unsigned_summary.accepted_count,
        rejected_count=unsigned_summary.rejected_count,
        failed_count=unsigned_summary.failed_count,
        invalid_count=unsigned_summary.invalid_count,
        skipped_count=unsigned_summary.skipped_count,
        acceptance_rate=unsigned_summary.acceptance_rate,
        completion_rate=unsigned_summary.completion_rate,
        scrubbed_categories=unsigned_summary.scrubbed_categories,
        evidence_sha256=digest,
    )


# ---------------------------------------------------------------------------
# Public Renderer: render_gepa_evidence_tui
# ---------------------------------------------------------------------------


def render_gepa_evidence_tui(
    summary: GepaEvidenceSummary,
    *,
    width: int = 80,
    max_iterations: int = 20,
    max_receipts: int = 12,
    include_diffs: bool = False,
    shareable: bool = True,
) -> str:
    """Render a compact, width-aware TUI summary of a :class:`GepaEvidenceSummary`."""
    if not isinstance(summary, GepaEvidenceSummary):
        raise GepaEvidenceError("invalid_type", "summary must be a GepaEvidenceSummary")
    cols = max(_MIN_TUI_WIDTH, int(width))
    _require_non_neg_int(max_iterations, "max_iterations")
    _require_non_neg_int(max_receipts, "max_receipts")

    lines: list[str] = []
    rule = "-" * cols
    prov = summary.provenance
    prov_dict = prov.to_dict(shareable=shareable)

    # 1. Header & exact upstream producer + plugin version provenance.
    target_part = f" | target={prov.target}" if prov.target else ""
    lever_part = f" lever={prov.lever}" if prov.lever else ""
    lines.append(
        _truncate_line(
            f"GEPA-AI EVIDENCE | run={summary.run_id} | {summary.lifecycle.upper()}{target_part}{lever_part}",
            cols,
        )
    )
    lines.append(rule)
    lines.extend(
        _wrap_block(
            f"Producer: {prov.producer} | upstream={prov.upstream_package}=={prov.upstream_version} "
            f"commit={_short_digest(prov.upstream_commit, 12)} source={prov_dict['upstream_source']}",
            cols,
        )
    )
    lines.extend(
        _wrap_block(
            f"Plugin: {prov.plugin_id}@{prov.plugin_version} (synth_api={prov.synth_api}) "
            f"| adapter={prov.adapter} | ev={_short_digest(summary.evidence_sha256)}",
            cols,
        )
    )

    # 2. Evaluation slice, baseline vs incumbent, Pareto frontier, and paired delta.
    lines.append(rule)
    if summary.evaluation_slice is not None:
        sl = summary.evaluation_slice
        eval_part = f" eval={_short_digest(sl.evaluator_digest)}" if sl.evaluator_digest else ""
        cases_part = f" cases={len(sl.case_ids)}" if sl.case_ids else ""
        seeds_part = f" seeds={list(sl.seeds)}" if sl.seeds else ""
        lines.extend(
            _wrap_block(
                f"Eval Slice: {sl.slice_id} split={sl.split}{eval_part}{cases_part}{seeds_part}",
                cols,
            )
        )
    else:
        lines.append(_truncate_line("Eval Slice: unavailable", cols))

    frontier_str = ", ".join(summary.pareto_frontier_ids) if summary.pareto_frontier_ids else "none"
    lines.extend(
        _wrap_block(
            f"Baseline: {summary.baseline_candidate_id or 'none'}={_fmt_float(summary.baseline_score)} "
            f"-> Incumbent: {summary.incumbent_candidate_id or 'none'}={_fmt_float(summary.incumbent_score)} "
            f"| Pareto: [{frontier_str}]",
            cols,
        )
    )

    if summary.paired_delta is not None:
        pd = summary.paired_delta
        dec_part = f" | decision={pd.decision.upper()}" if pd.decision else ""
        sha_part = f" sha={_short_digest(pd.decision_sha256)}" if pd.decision_sha256 else ""
        lines.extend(
            _wrap_block(
                f"Paired Delta ({pd.split}): {_fmt_float(pd.mean_delta, signed=True)} "
                f"({pd.baseline_candidate_id} {_fmt_float(pd.baseline_mean)} -> "
                f"{pd.candidate_id} {_fmt_float(pd.candidate_mean)}) | "
                f"pairs={pd.scored_pairs}/{pd.total_pairs} "
                f"(+{pd.improved_count} ={pd.tied_count} -{pd.regressed_count}){dec_part}{sha_part}",
                cols,
            )
        )
        if pd.first_failing_case_id is not None:
            seed_txt = f"#seed={pd.first_failing_case_seed}" if pd.first_failing_case_seed is not None else ""
            reason_txt = f" ({pd.first_failing_case_reason})" if pd.first_failing_case_reason else ""
            lines.extend(
                _wrap_block(
                    f"First Failing/Regressed Case: {pd.first_failing_case_id}{seed_txt} "
                    f"delta={_fmt_float(pd.first_failing_case_delta, signed=True)}{reason_txt}",
                    cols,
                    indent="  ",
                )
            )
    else:
        lines.append(_truncate_line("Paired Delta: unavailable", cols))

    # 3. Transparent denominator accounting (failed/invalid/skipped always visible).
    lines.append(rule)
    acc_pct = f"{summary.acceptance_rate * 100:.1f}%" if summary.acceptance_rate is not None else "n/a"
    comp_pct = f"{summary.completion_rate * 100:.1f}%" if summary.completion_rate is not None else "n/a"
    lines.extend(
        _wrap_block(
            f"Denominator: total={summary.total_iterations} "
            f"(seed={summary.seed_count} accepted={summary.accepted_count} "
            f"rejected={summary.rejected_count} failed={summary.failed_count} "
            f"invalid={summary.invalid_count} skipped={summary.skipped_count})",
            cols,
        )
    )
    budget_part = ""
    if summary.metric_calls_used is not None:
        if summary.metric_calls_budget is not None:
            budget_part = f" | metric_calls={summary.metric_calls_used}/{summary.metric_calls_budget}"
        else:
            budget_part = f" | metric_calls={summary.metric_calls_used}"
    lines.extend(
        _wrap_block(
            f"Rates: accepted={summary.accepted_count}/{summary.total_proposals} ({acc_pct}) "
            f"| evaluated={summary.total_iterations - summary.failed_or_skipped_count}/{summary.total_iterations} ({comp_pct}) "
            f"| failed/skipped={summary.failed_or_skipped_count}/{summary.total_iterations}{budget_part}",
            cols,
        )
    )

    # 4. Candidate iteration progression & lineage.
    lines.append(rule)
    lines.append(_truncate_line(f"Candidate Iterations ({summary.total_iterations}):", cols))
    if not summary.iterations:
        lines.append(_truncate_line("  (no candidate iterations recorded)", cols))
    else:
        shown = summary.iterations[:max_iterations]
        for it in shown:
            parent_str = ",".join(it.parent_ids) if it.parent_ids else "root"
            flags: list[str] = []
            if it.on_pareto_front:
                flags.append("PARETO")
            if it.is_incumbent:
                flags.append("INCUMBENT")
            flag_str = f" [{' '.join(flags)}]" if flags else ""
            d_base_str = (
                f" d_base={_fmt_float(it.delta_vs_baseline, signed=True)}"
                if it.delta_vs_baseline is not None
                else ""
            )
            sha_str = f" sha={_short_digest(it.verifier_receipt_sha256, 8)}" if it.verifier_receipt_sha256 else ""
            row = (
                f"  it{it.iteration} {it.candidate_id} [{it.status.value.upper()}] "
                f"{parent_str}->{it.candidate_id} ({it.split}) "
                f"score={_fmt_float(it.score)}{d_base_str}{flag_str}{sha_str}"
            )
            lines.append(_truncate_line(row, cols))
            if include_diffs and it.diff_summary:
                for diff_line in it.diff_summary[:4]:
                    lines.append(_truncate_line(f"    diff: {diff_line}", cols))
        if len(summary.iterations) > max_iterations:
            lines.append(
                _truncate_line(
                    f"  ... {len(summary.iterations) - max_iterations} more iteration(s)",
                    cols,
                )
            )

    # 5. Failed / Skipped / Invalid candidate transparency section.
    lines.append(rule)
    lines.append(
        _truncate_line(
            f"Failed/Skipped Candidates ({summary.failed_or_skipped_count}/{summary.total_iterations}):",
            cols,
        )
    )
    if not summary.failed_or_skipped:
        lines.append(_truncate_line("  none", cols))
    else:
        for item in summary.failed_or_skipped[:max_iterations]:
            parent_str = item.parent_id or "none"
            reason = item.status_reason or item.status.value
            lines.extend(
                _wrap_block(
                    f"it{item.iteration} {item.candidate_id} [{item.status.value.upper()}] "
                    f"parent={parent_str}: {reason}",
                    cols,
                    indent="  ",
                )
            )

    # 6. Verifier receipt SHA-256 links.
    lines.append(rule)
    lines.append(_truncate_line(f"Verifier Receipts ({len(summary.verifier_receipts)}):", cols))
    if not summary.verifier_receipts:
        lines.append(_truncate_line("  (no verifier receipts attached)", cols))
    else:
        for link in summary.verifier_receipts[:max_receipts]:
            status_tag = "ok" if link.verified else "unverified"
            lines.append(
                _truncate_line(
                    f"  [{link.role}:{status_tag}] {link.locator} sha256={_short_digest(link.content_sha256, 12)}",
                    cols,
                )
            )
        if len(summary.verifier_receipts) > max_receipts:
            lines.append(
                _truncate_line(
                    f"  ... {len(summary.verifier_receipts) - max_receipts} more receipt(s)",
                    cols,
                )
            )

    # 7. Privacy scrubbing disclosure.
    if summary.scrubbed_categories:
        lines.append(rule)
        cats_str = ", ".join(summary.scrubbed_categories)
        lines.extend(
            _wrap_block(
                f"Privacy Scrubbed: {cats_str} (0 raw credentials retained)",
                cols,
            )
        )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public Glyph Payload Builder: build_gepa_glyph_payload
# ---------------------------------------------------------------------------


def build_gepa_glyph_payload(
    summary: GepaEvidenceSummary,
    *,
    shareable: bool = True,
    stale_after_ms: int = 30_000,
) -> dict[str, Any]:
    """Build a deterministic, PrivacyError-safe JSON/Glyph payload for a gepa-ai run.

    When ``shareable=True`` (the default), scrubs hostnames/URLs (preserving VCS repo
    identities as ``vcs:<org>/<repo>``) and verifies that the final payload passes
    strict privacy checks with zero nested credentials or secrets before sealing
    ``payload_sha256``.
    """
    if not isinstance(summary, GepaEvidenceSummary):
        raise GepaEvidenceError("invalid_type", "summary must be a GepaEvidenceSummary")
    _require_non_neg_int(stale_after_ms, "stale_after_ms")

    # Build score progression series (matched-slice evaluated points + explicit failed/skipped markers).
    progression_points = [
        {
            "iteration": it.iteration,
            "candidate_id": it.candidate_id,
            "parent_id": it.parent_id,
            "status": it.status.value,
            "split": it.split,
            "score": it.score,
            "delta_vs_baseline": it.delta_vs_baseline,
            "on_pareto_front": it.on_pareto_front,
            "is_incumbent": it.is_incumbent,
            "is_failed_or_skipped": it.is_failed_or_skipped,
            "verifier_receipt_sha256": it.verifier_receipt_sha256,
        }
        for it in summary.iterations
    ]
    pareto_rows = [
        {
            "candidate_id": it.candidate_id,
            "iteration": it.iteration,
            "parent_id": it.parent_id,
            "parent_ids": list(it.parent_ids),
            "score": it.score,
            "delta_vs_baseline": it.delta_vs_baseline,
            "is_incumbent": it.is_incumbent,
            "verifier_receipt_sha256": it.verifier_receipt_sha256,
        }
        for it in summary.iterations
        if it.on_pareto_front
    ]

    raw_body: dict[str, Any] = {
        "schema_version": GEPA_GLYPH_SCHEMA,
        "view": GEPA_GLYPH_VIEW_ID,
        "stale_after_ms": stale_after_ms,
        "run_id": summary.run_id,
        "lifecycle": summary.lifecycle,
        "provenance": summary.provenance.to_dict(shareable=shareable),
        "evaluation_slice": summary.evaluation_slice.to_dict() if summary.evaluation_slice else None,
        "summary": {
            "baseline_candidate_id": summary.baseline_candidate_id,
            "baseline_score": summary.baseline_score,
            "incumbent_candidate_id": summary.incumbent_candidate_id,
            "incumbent_score": summary.incumbent_score,
            "pareto_frontier_ids": list(summary.pareto_frontier_ids),
            "metric_calls_used": summary.metric_calls_used,
            "metric_calls_budget": summary.metric_calls_budget,
            "total_iterations": summary.total_iterations,
            "total_proposals": summary.total_proposals,
            "seed_count": summary.seed_count,
            "accepted_count": summary.accepted_count,
            "rejected_count": summary.rejected_count,
            "failed_count": summary.failed_count,
            "invalid_count": summary.invalid_count,
            "skipped_count": summary.skipped_count,
            "failed_or_skipped_count": summary.failed_or_skipped_count,
            "acceptance_rate": summary.acceptance_rate,
            "completion_rate": summary.completion_rate,
            "denominator_transparent": summary.denominator_transparent,
            "evidence_sha256": summary.evidence_sha256,
        },
        "paired_delta": summary.paired_delta.to_dict() if summary.paired_delta else None,
        "pareto_frontier": pareto_rows,
        "iterations": [it.to_dict() for it in summary.iterations],
        "failed_or_skipped": [it.to_dict() for it in summary.failed_or_skipped],
        "verifier_receipts": [link.to_dict() for link in summary.verifier_receipts],
        "charts": [
            {
                "id": "gepa-iteration-progression",
                "title": "GEPA Candidate Iteration Progression",
                "kind": "iteration_series",
                "baseline_score": summary.baseline_score,
                "points": progression_points,
            },
            {
                "id": "gepa-pareto-frontier",
                "title": "GEPA Pareto Frontier vs Baseline",
                "kind": "frontier_table",
                "baseline_candidate_id": summary.baseline_candidate_id,
                "baseline_score": summary.baseline_score,
                "rows": pareto_rows,
            },
        ],
    }

    scrubbed_body, extra_cats = scrub_gepa_payload(raw_body, scrub_hosts=shareable)
    all_cats = list(dict.fromkeys((*summary.scrubbed_categories, *extra_cats)))
    scrubbed_body["privacy"] = {
        "shareable": shareable,
        "scrubbed_categories": all_cats,
        "raw_credentials_retained": 0,
    }
    # Fail-closed post-condition: guarantee zero credentials/secrets escape.
    assert_privacy_safe(scrubbed_body, shareable=shareable)
    scrubbed_body["payload_sha256"] = canonical_sha256(scrubbed_body)
    return scrubbed_body
