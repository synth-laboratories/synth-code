"""What the Lite Research plugins (Forge, Rhodes, Index) answer: their refusals, states and records.

``research_lite`` calls the plugins and gives these out. Nothing here starts a process or reads a file.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .lite_plugins.setup import PickerRow

__all__ = [
    "PLUGIN_TITLES", "EvidenceState", "ForgeInspection", "IndexHit", "IndexOpenResult", "IndexSearchResult",
    "IndexSearchSession", "ResearchLiteError", "ResearchPluginId", "ResearchRefusalCode", "ResearchSidebarEntry",
    "ResearchStatus", "research_status_label",
]

PLUGIN_TITLES: Mapping[str, str] = {"forge": "Forge", "rhodes": "Rhodes", "index": "Index", "hillclimb": "Hillclimb"}


def __getattr__(name: str) -> Any:
    """Preserve attribute access to deferred setup symbols without eager attach imports."""
    if name in {"LITE_TITLES", "PickerRow"}:
        from .lite_plugins import setup

        return getattr(setup, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ResearchPluginId(StrEnum):
    FORGE, RHODES, INDEX, HILLCLIMB = "forge", "rhodes", "index", "hillclimb"


class ResearchRefusalCode(StrEnum):
    NOT_INSTALLED, PLUGIN_DISABLED = "not_installed", "plugin_disabled"
    WORKSPACE_REQUIRED, INVALID_ARGUMENTS = "workspace_required", "invalid_arguments"
    CLI_FAILED, CLI_TIMEOUT, MALFORMED_RESPONSE = "cli_failed", "cli_timeout", "malformed_response"
    COMMAND_RENAMED, OTHER_WORKSPACE = "command_renamed", "other_workspace"
    RECORD_MISSING, REVISION_CONFLICT, TRIAL_MISSING = "record_missing", "revision_conflict", "trial_missing"
    ARTIFACT_MISSING, ARTIFACT_CHANGED = "artifact_missing", "artifact_changed"
    MISSING, CHANGED, WITHDRAWN, INACCESSIBLE, NO_MATCH = "missing", "changed", "withdrawn", "inaccessible", "no_match"


class EvidenceState(StrEnum):
    VERIFIED, NONE, NO_MATCH = "verified", "none", "no_match"
    MISSING, CHANGED, WITHDRAWN, INACCESSIBLE = "missing", "changed", "withdrawn", "inaccessible"
    MOVED = "moved"  # The file was edited, and the text that was found is on another line of it.

    @property
    def label(self) -> str:
        return {
            "verified": "Verified", "none": "None", "no_match": "No match", "missing": "Unavailable",
            "changed": "Changed", "moved": "Moved", "withdrawn": "Withdrawn", "inaccessible": "Inaccessible",
        }[self.value]


_HUMAN_LABELS: Mapping[str, str] = {
    "not_installed": "Not installed", "plugin_disabled": "Disabled",
    "workspace_required": "Workspace unavailable", "invalid_arguments": "Invalid arguments",
    "cli_failed": "Stopped with an error", "cli_timeout": "Timed out", "malformed_response": "Answer not readable",
    "read_failed": "Read failed", "trial_identity_mismatch": "Trial identity mismatch",
    "invalid_progress": "Invalid progress",
    "record_missing": "No such record", "revision_conflict": "Revision conflict", "trial_missing": "No such trial",
    "trial_conflict": "Trial conflict", "workspace_busy": "Workspace busy", "artifact_missing": "File no longer there",
    "invalid_artifact": "File not accepted", "invalid_body": "Body not accepted", "invalid_title": "Title not accepted",
    "invalid_kind": "Kind not accepted", "invalid_links": "Links not accepted", "invalid_decision": "Decision not accepted",
    "invalid_reference": "Reference not accepted", "invalid_spec": "Trial settings not accepted",
    "duplicate_record": "Record already there", "invalid_relation": "Relation not accepted", "invalid_id": "ID not accepted",
    "invalid_case": "Trial case not accepted", "invalid_cursor": "Page not accepted", "unsupported_spec": "Trial settings not supported",
    "dispatch_denied": "Trial not approved", "inference_not_enabled": "Model use is off",
    "workspace_moved": "Made in another project folder",
    "unsafe_database": "Research file not safe to open", "unsafe_journal": "Journal not safe to open",
    "unsafe_workspace": "Project folder not safe to open",
    "artifact_changed": "Changed", "missing": "Unavailable", "changed": "Changed", "moved": "Moved",
    "withdrawn": "Withdrawn", "withdrawn_or_missing": "Withdrawn", "inaccessible": "Inaccessible",
    "denied": "Inaccessible", "no_match": "No match", "unknown_operation": "Unsupported operation",
    "not_comparable": "Not comparable", "orchestra_cli_unavailable": "Controller unavailable",
    "orchestra_diverged": "Replay mismatch", "orchestra_failed": "Controller failed",
    "orchestra_refused": "Controller refused", "orchestra_verification_refused": "Controller refused",
    "orchestra_verification_timeout": "Timed out", "orchestra_journal_missing": "Journal missing",
    "orchestra_descriptor_missing": "Descriptor missing", "invalid_orchestra_report": "Controller report not readable",
    "invalid_source": "Source not accepted", "invalid_query": "Search words not accepted", "invalid_offset": "Position not accepted",
    "invalid_reader": "Reader not accepted", "no_reader": "No reader chosen", "unverified_answer": "Answer not verified",
    "missing_or_duplicate_start": "Replay unavailable", "journal_conflict": "Journal conflict",
    "command_renamed": "Reinstall", "other_workspace": "Other workspace",
    "synth_code_unavailable": "Provider unavailable", "stand_in_unavailable": "Stand-in unavailable",
    **{f"{role}_{state}": f"{role.capitalize()} {state}"
       for role in ("candidate", "baseline") for state in ("running", "failed", "cancelled", "unknown")},
}


# The command that shows what there is.
_WAYS_ON: Mapping[str, str] = {"record_missing": "/forge list", "trial_missing": "/rhodes list"}


def research_status_label(code: str) -> str:
    return _HUMAN_LABELS.get(code, "Unavailable")


class ResearchLiteError(ValueError):
    """Typed refusal raised by the Lite Research client bridge. LINE is where a found text is now, when the refusal says so."""

    def __init__(self, code: str, detail: str | None = None, *, plugin: str | None = None, line: int = 0) -> None:
        self.code, self.plugin, self.line = code, plugin, line
        self.status_label = research_status_label(code)
        if code in _WAYS_ON:  # The command names the plugin, and the line is cut at 80 columns.
            words = f"{self.status_label} · {_WAYS_ON[code]}"
        else:
            words = f"{PLUGIN_TITLES[plugin]} · {self.status_label}" if plugin in PLUGIN_TITLES else self.status_label
        super().__init__(detail if detail else words)


@dataclass(frozen=True, slots=True)
class ResearchSidebarEntry:
    id: str; label: str; title: str; is_lite: bool

@dataclass(frozen=True, slots=True)
class ResearchStatus:
    workspace: Path
    prefix: Path | None
    installed: tuple[str, ...]
    enabled: tuple[str, ...]
    sidebar: tuple[ResearchSidebarEntry, ...]
    picker: tuple[PickerRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": str(self.workspace),
            "prefix": str(self.prefix) if self.prefix is not None else None,
            "installed": list(self.installed),
            "enabled": list(self.enabled),
            "sidebar": [asdict(item) for item in self.sidebar],
            "picker": [row.to_dict() for row in self.picker],
        }


@dataclass(frozen=True, slots=True)
class ForgeInspection:
    record_id: str
    record: Mapping[str, Any] | None
    history: tuple[Mapping[str, Any], ...]
    links: tuple[Mapping[str, Any], ...]
    evidence_state: EvidenceState
    evidence_path: str | None = None
    linked_from: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.record_id, "record": dict(self.record) if self.record is not None else None,
            "history": [dict(r) for r in self.history], "links": [dict(r) for r in self.links],
            "evidence_state": self.evidence_state.value, "evidence_label": self.evidence_state.label,
            "evidence_path": self.evidence_path, "linked_from": [dict(r) for r in self.linked_from],
        }


@dataclass(frozen=True, slots=True)
class IndexHit:
    ref: str
    sha: str
    excerpt: str
    offset: int = 0
    line: int = 0
    missing: tuple[str, ...] = ()
    weak: bool = False
    shows: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class IndexSearchResult:
    query: str
    source: str | None
    hits: tuple[IndexHit, ...]
    state: EvidenceState

    def to_dict(self) -> dict[str, Any]:
        return {"query": self.query, "source": self.source, "hits": [asdict(h) for h in self.hits], "state": self.state.value, "state_label": self.state.label}


@dataclass(frozen=True, slots=True)
class IndexOpenResult:
    ref: str
    sha: str
    state: EvidenceState
    body: str | None = None
    offset: int = 0
    summary: str | None = None
    moved_to: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "sha": self.sha, "state": self.state.value, "state_label": self.state.label, "body": self.body, "offset": self.offset, "summary": self.summary}


class IndexSearchSession:
    """Preserves Index query and selection across evidence open and return."""

    def __init__(self) -> None:
        self.query: str = ""
        self.source: str | None = None
        self.hits: tuple[IndexHit, ...] = ()
        self.selected_ref: str | None = None
        self.opened: IndexOpenResult | None = None
        # Results whose file no longer holds what the search found, as the index said when one was opened.
        self.stale: dict[str, EvidenceState] = {}

    def record_search(self, result: IndexSearchResult) -> None:
        self.stale = {}
        self.query, self.source, self.hits, self.opened = result.query, result.source, result.hits, None
        if self.selected_ref not in {h.ref for h in result.hits}:
            self.selected_ref = result.hits[0].ref if result.hits else None

    def record_failure(self, query: str) -> None:
        self.query, self.hits, self.opened, self.selected_ref = query, (), None, None

    def record_open(self, ref: str, result: IndexOpenResult) -> None:
        self.selected_ref, self.opened = ref, result
        self.checked(ref, result.state)

    def checked(self, ref: str, state: EvidenceState) -> None:
        self.stale.pop(ref, None)
        if state is not EvidenceState.VERIFIED:
            self.stale[ref] = state

    def back_to_results(self) -> tuple[str, str | None, tuple[IndexHit, ...], str | None]:
        self.opened = None
        return self.query, self.source, self.hits, self.selected_ref

    def results(self) -> dict[str, Any]:
        """Close the opened source and give the app the search it came from."""
        query, source, hits, selected = self.back_to_results()
        return {"query": query, "source": source, "hits": [asdict(hit) for hit in hits], "selected_ref": selected}
