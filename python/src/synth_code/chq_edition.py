"""CHQ06 public preview policy for untrusted tracker references."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Final

__all__ = ("PRODUCTION_BROWSER_HOST", "TRACKER_LABEL", "TRACKER_REFERENCE_RE", "RedactionReport", "is_tracker_metadata")

PRODUCTION_BROWSER_HOST: Final[str | None] = None

# Treat project keys and unrecognized application deep links as private. Local file
# URIs are counted separately by the path filter. Preserve research citations.
TRACKER_REFERENCE_RE: Final = re.compile(
    r"\b(?:(?!(?:UTF|SHA|ISO|RFC|COVID|GPT|BY)-)[A-Z]{2,16}-\d+\b|"
    r"(?!(?i:https?|chq|proof|doi|arxiv|file)://)"
    r"""[A-Za-z][A-Za-z0-9+.\-]{0,63}://[^\s"'<>\)\]]+)"""
)
TRACKER_LABEL: Final = "[stripped:tracker]"

# A vendor-specific URL field can disclose the tracker even if its value is opaque.
_PUBLIC_URL_FIELDS: Final = frozenset(
    {
        "arxiv_url",
        "author_url",
        "citation_url",
        "doi_url",
        "homepage_url",
        "license_url",
        "paper_url",
        "project_url",
        "proof_url",
        "public_url",
        "repository_url",
        "source_url",
    }
)


def is_tracker_metadata(key: str) -> bool:
    field = key.casefold()
    return field.endswith("issue_key") or (field.endswith("_url") and field not in _PUBLIC_URL_FIELDS)


@dataclass(frozen=True, slots=True)
class RedactionReport:
    tracker_references_stripped: int
    draft_items_stripped: int
    local_paths_stripped: int
    credentials_stripped: int

    @classmethod
    def from_counts(cls, counts: Mapping[str, int]) -> RedactionReport:
        return cls(
            tracker_references_stripped=counts["tracker"],
            draft_items_stripped=counts["drafts"],
            local_paths_stripped=counts["local_paths"],
            credentials_stripped=counts["credentials"],
        )

    @classmethod
    def from_wire(cls, raw: Mapping[str, Any]) -> RedactionReport:
        return cls(
            tracker_references_stripped=int(raw.get("tracker_references_stripped", 0)),
            draft_items_stripped=int(raw.get("draft_items_stripped", 0)),
            local_paths_stripped=int(raw.get("local_paths_stripped", 0)),
            credentials_stripped=int(raw.get("credentials_stripped", 0)),
        )

    def to_wire(self) -> dict[str, int]:
        return asdict(self)
