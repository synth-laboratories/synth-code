"""Zero-coupling client bridge for Lite Research plugins (Forge, Rhodes, Index)."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import index_target
from .fault_words import why
from .labels import code_label
from .lite_plugins.discovery import LITE_COMMANDS, LITE_PLUGINS, ResearchInstall, command_offered, discover_install
from .lite_plugins.following import followed_install
from .lite_plugins.installer import LiteInstallRefused
from .lite_plugins.setup import LITE_TITLES, PickerRow, install_for, picker
from .research_process import CallTimedOut, Finished, run_call
from .trial_answers import AnswersFrom, ExperimentRow, ExperimentsDisclosureProjection, model_line

__all__ = [
    "LITE_PLUGINS", "PLUGIN_TITLES", "RESEARCH_ORDER",
    "EvidenceState", "ExperimentRow", "ExperimentsDisclosureProjection", "ForgeInspection",
    "IndexHit", "IndexOpenResult", "IndexSearchResult", "IndexSearchSession",
    "ResearchInstall", "ResearchLiteClient", "ResearchLiteError",
    "ResearchPluginId", "ResearchRefusalCode", "ResearchSidebarEntry", "ResearchStatus",
    "command_offered", "discover_install", "dispatch_companion_rpc", "dispatch_owner_command", "dispatch_slash_command", "hillclimb_on",
]

# Protocol and display constants matching synth-research CLI contract.
RESEARCH_PAYLOAD_MAX_BYTES = 262_144
RESEARCH_CLI_TIMEOUT_SECONDS = 15.0
RESEARCH_EXCERPT_LIMIT = 240

RESEARCH_ORDER: tuple[str, ...] = ("forge", "rhodes", "index", "hillclimb")
PLUGIN_TITLES: Mapping[str, str] = {**LITE_TITLES, "hillclimb": "Hillclimb"}
_RPC_ACTIONS = frozenset({"research-status", "research-toggle", "research-call", "research-experiments"})


Runner = Callable[[list[str], Mapping[str, str], float], Finished]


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

    @property
    def label(self) -> str:
        return {
            "verified": "Verified", "none": "None", "no_match": "No match", "missing": "Unavailable",
            "changed": "Changed", "withdrawn": "Withdrawn", "inaccessible": "Inaccessible",
        }[self.value]


_HUMAN_LABELS: Mapping[str, str] = {
    "not_installed": "Not installed", "plugin_disabled": "Disabled",
    "workspace_required": "Workspace unavailable", "invalid_arguments": "Invalid arguments",
    "cli_failed": "Stopped with an error", "cli_timeout": "Timed out", "malformed_response": "Answer not readable",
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
    "artifact_changed": "Changed", "missing": "Unavailable", "changed": "Changed",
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


class ResearchLiteError(ValueError):
    """Typed refusal raised by the Lite Research client bridge."""

    def __init__(self, code: str, detail: str | None = None, *, plugin: str | None = None) -> None:
        self.code = code
        self.plugin = plugin
        self.status_label = _HUMAN_LABELS.get(code, "Unavailable")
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


def _encode_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _map_evidence_error(code: str) -> EvidenceState:
    return {
        "changed": EvidenceState.CHANGED, "artifact_changed": EvidenceState.CHANGED,
        "withdrawn": EvidenceState.WITHDRAWN, "withdrawn_or_missing": EvidenceState.WITHDRAWN,
        "missing": EvidenceState.MISSING, "artifact_missing": EvidenceState.MISSING,
        "inaccessible": EvidenceState.INACCESSIBLE, "denied": EvidenceState.INACCESSIBLE,
    }.get(code, EvidenceState.MISSING)


class ResearchLiteClient:
    """Workspace-scoped client delegating to the installed Lite Research CLI."""

    def __init__(self, workspace: Path | str, *, environ: Mapping[str, str] | None = None, timeout_seconds: float = RESEARCH_CLI_TIMEOUT_SECONDS, read_only: bool = False) -> None:
        raw = Path(workspace)
        if not raw.exists() or not raw.is_dir():
            raise ResearchLiteError(ResearchRefusalCode.WORKSPACE_REQUIRED)
        self.workspace = raw.resolve(strict=True)
        # A plugin reaches a model through this Synth Code, wherever it is installed, and not through an older one beside it.
        self._environ = {"SYNTH_CODE_PYTHON": sys.executable} | dict(os.environ if environ is None else environ)
        self._timeout = timeout_seconds
        self.install, self.update = followed_install(self._environ, read_only=read_only)

    @property
    def db_path(self) -> Path:
        return self.workspace / ".synth" / "research" / "local.sqlite"

    def invoke(self, plugin: str, operation: str, payload: Mapping[str, Any] | None = None, *, timeout_seconds: float | None = None, run: Runner = run_call) -> Any:
        if plugin not in LITE_COMMANDS:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
        lite_tag = plugin if plugin in LITE_PLUGINS else None
        if self.install.before_rename:
            raise ResearchLiteError(ResearchRefusalCode.COMMAND_RENAMED, plugin=lite_tag)
        if self.install.cli_path is None or (lite_tag and not self.install.has_plugin(plugin)):
            raise ResearchLiteError(ResearchRefusalCode.NOT_INSTALLED, plugin=lite_tag)
        encoded = _encode_json({} if payload is None else dict(payload))
        if len(encoded.encode("utf-8")) > RESEARCH_PAYLOAD_MAX_BYTES:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin=lite_tag)
        command = [str(self.install.cli_path), "--workspace", str(self.workspace), plugin, operation, encoded]
        try:
            finished = run(command, self._environ, self._timeout if timeout_seconds is None else timeout_seconds)
        except CallTimedOut as exc:
            raise ResearchLiteError(ResearchRefusalCode.CLI_TIMEOUT, plugin=lite_tag) from exc
        raw_out = finished.stdout.strip()
        if not raw_out:
            raise ResearchLiteError(ResearchRefusalCode.MALFORMED_RESPONSE, plugin=lite_tag)
        try:
            parsed = json.loads(raw_out)
        except ValueError as exc:
            raise ResearchLiteError(ResearchRefusalCode.MALFORMED_RESPONSE, plugin=lite_tag) from exc
        if finished.status != 0 or (isinstance(parsed, dict) and "error" in parsed and len(parsed) == 1):
            code = str(parsed.get("error", ResearchRefusalCode.CLI_FAILED)) if isinstance(parsed, dict) else ResearchRefusalCode.CLI_FAILED.value
            raise ResearchLiteError(code, plugin=lite_tag)
        return parsed

    def _list(self, plugin: str, op: str, payload: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        res = self.invoke(plugin, op, payload)
        return res if isinstance(res, list) else []

    def _dict(self, plugin: str, op: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return dict(self.invoke(plugin, op, payload))

    def status(self, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        grants: dict[str, bool] = {name: False for name in self.install.installed}
        if self.install.installed and self.db_path.is_file():
            raw = self.invoke("research", "list", {})
            if isinstance(raw, dict):
                for name in self.install.installed:
                    grants[name] = bool(raw.get(name, False))
        enabled_set = {name for name, active in grants.items() if active}
        if hillclimb_enabled:
            enabled_set.add("hillclimb")
        ordered = tuple(n for n in RESEARCH_ORDER if n in enabled_set)
        sidebar = tuple(ResearchSidebarEntry(n, PLUGIN_TITLES[n], PLUGIN_TITLES[n], n in LITE_PLUGINS) for n in ordered)
        return ResearchStatus(self.workspace, self.install.prefix, self.install.installed, ordered, sidebar, picker(self.install, frozenset(enabled_set), self.update))

    def set_enabled(self, plugin: str, enabled: bool, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        if plugin not in LITE_PLUGINS:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
        if not self.install.has_plugin(plugin):
            raise ResearchLiteError(ResearchRefusalCode.NOT_INSTALLED, plugin=plugin)
        self.invoke("research", "enable" if enabled else "disable", {"plugin": plugin})
        return self.status(hillclimb_enabled=hillclimb_enabled)

    def turn_on(self, plugin: str, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        """Turn PLUGIN on in this workspace, and install it from this package when it is not there."""
        if plugin in LITE_PLUGINS and not self.install.has_plugin(plugin):
            self.bring(frozenset({plugin}))
        return self.set_enabled(plugin, True, hillclimb_enabled=hillclimb_enabled)

    def bring(self, plugins: frozenset[str]) -> Path | None:
        """Install these plugins in this package's version, with the access it needs; return a kept old program."""
        try:
            kept = install_for(plugins, self.install, self._environ)
        except LiteInstallRefused as error:
            raise ResearchLiteError(error.code, str(error), plugin=min(plugins)) from error
        self.install, self.update = followed_install(self._environ)
        return kept

    def forge_list(self) -> list[dict[str, Any]]: return self._list("forge", "list")
    def forge_create(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._dict("forge", "create", payload)
    def forge_revise(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._dict("forge", "revise", payload)
    def forge_history(self, record_id: str) -> list[dict[str, Any]]: return self._list("forge", "history", {"id": record_id})
    def forge_graph(self) -> list[dict[str, Any]]: return self._list("forge", "graph")

    def forge_inspect(self, record_id: str, revision: int | None = None) -> ForgeInspection:
        args: dict[str, Any] = {"id": record_id, **({"revision": revision} if revision is not None else {})}
        history = tuple(self.forge_history(record_id))
        linked_from = tuple(self._dict("forge", "lineage", {"id": record_id})["linked_from"])
        try:
            record = self.invoke("forge", "open", args)
        except ResearchLiteError as exc:
            if exc.code not in ("artifact_changed", "artifact_missing", "denied", "inaccessible"):
                raise
            links = next((tuple(e["links"]) for e in self.forge_graph() if e.get("id") == record_id and isinstance(e.get("links"), list)), ())
            return ForgeInspection(record_id, None, history, links, _map_evidence_error(exc.code), linked_from=linked_from)
        artifact = record.get("artifact") if isinstance(record, dict) else None
        ev_state = EvidenceState.VERIFIED if isinstance(artifact, dict) else EvidenceState.NONE
        ev_path = str(artifact["path"]) if isinstance(artifact, dict) and "path" in artifact else None
        raw_links = record.get("links", []) if isinstance(record, dict) else []
        return ForgeInspection(record_id, record if isinstance(record, dict) else None, history, tuple(raw_links) if isinstance(raw_links, list) else (), ev_state, ev_path, linked_from)

    def rhodes_list(self) -> list[dict[str, Any]]: return self._list("rhodes", "list")
    def rhodes_submit(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._dict("rhodes", "submit", payload)
    def rhodes_status(self, trial_id: str) -> dict[str, Any]: return self._dict("rhodes", "status", {"id": trial_id})
    def rhodes_stream(self, after: int = 0) -> dict[str, Any]: return self._dict("rhodes", "stream", {"after": after})
    def rhodes_trace(self, trial_id: str) -> list[dict[str, Any]]: return self._list("rhodes", "trace", {"id": trial_id})
    def rhodes_cancel(self, trial_id: str) -> dict[str, Any]: return self._dict("rhodes", "cancel", {"id": trial_id})
    def rhodes_compare(self, trial_id: str, baseline_id: str) -> dict[str, Any]: return self._dict("rhodes", "compare", {"id": trial_id, "baseline": baseline_id})
    def rhodes_reconcile(self, trial_id: str) -> dict[str, Any]: return self._dict("rhodes", "reconcile", {"id": trial_id})
    def rhodes_export(self, trial_id: str) -> dict[str, Any]: return self._dict("rhodes", "export", {"id": trial_id})
    def rhodes_replay(self, trial_id: str) -> dict[str, Any]: return self._dict("rhodes", "replay", {"id": trial_id})

    def rhodes_orchestra_inspect(self, journal: str, descriptor: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"journal": journal, **({"descriptor": descriptor} if descriptor is not None else {})}
        return self._dict("rhodes", "orchestra_inspect", payload)

    def rhodes_orchestra_replay(self, journal: str, descriptor: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"journal": journal, **({"descriptor": descriptor} if descriptor is not None else {})}
        return self._dict("rhodes", "orchestra_replay", payload)

    def experiments_projection(self) -> ExperimentsDisclosureProjection:
        if "rhodes" not in self.status().enabled:
            return ExperimentsDisclosureProjection(enabled=False, rows=())
        rows = tuple(ExperimentRow.read(r) for r in self.rhodes_list() if isinstance(r, dict) and "id" in r)
        return ExperimentsDisclosureProjection(enabled=True, rows=rows)

    def index_add(self, path: str) -> list[dict[str, Any]]:
        self.invoke("index", "add", {"path": path})
        return self.index_list()
    def index_remove(self, path: str) -> list[dict[str, Any]]: return self._list("index", "remove", {"path": path})
    def index_list(self) -> list[dict[str, Any]]: return self._list("index", "list")
    def index_refresh(self) -> dict[str, Any]: return self._dict("index", "refresh")

    def index_search(self, query: str, source: str | None = None) -> IndexSearchResult:
        raw = self.invoke("index", "search", {"query": query, **({"source": source} if source is not None else {})})
        hits = tuple(
            IndexHit(str(r["ref"]), str(r["sha"]), str(r.get("excerpt", ""))[:RESEARCH_EXCERPT_LIMIT])
            for r in (raw if isinstance(raw, list) else []) if isinstance(r, dict) and "ref" in r and "sha" in r
        )
        return IndexSearchResult(query, source, hits, EvidenceState.VERIFIED if hits else EvidenceState.NO_MATCH)

    def index_open(self, ref: str, sha: str, *, offset: int = 0) -> IndexOpenResult:
        try:
            raw = self.invoke("index", "open", {"ref": ref, "sha": sha, "offset": offset})
        except ResearchLiteError as exc:
            if exc.code in ("changed", "missing", "withdrawn", "withdrawn_or_missing", "inaccessible", "denied"):
                return IndexOpenResult(ref, sha, _map_evidence_error(exc.code), offset=offset)
            raise
        return IndexOpenResult(
            str(raw.get("ref", ref)), str(raw.get("sha", sha)), EvidenceState.VERIFIED,
            str(raw.get("body", "")), int(raw.get("offset", offset)),
            str(raw["summary"]) if raw.get("summary") is not None else None,
        )


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _required(arg: str, usage: str) -> str:
    if not arg:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage)
    return arg


def _format_score(score: Any) -> str:
    return "Exact match —" if score is None else f"Exact match {round(float(score) * 100)}%"


def _parse_json_object(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Expected JSON object") from exc
    if not isinstance(parsed, dict):
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Expected JSON object")
    return parsed


def _session_for(owner: Any, workspace: Path) -> IndexSearchSession:
    store = getattr(owner, "_research_index_sessions", None)
    if not isinstance(store, dict):
        store = {}
        try:
            owner._research_index_sessions = store
        except (AttributeError, TypeError):
            pass
    return store.setdefault(workspace, IndexSearchSession())


def _format_status(st: ResearchStatus) -> str:
    enabled = ", ".join(item.label for item in st.sidebar) if st.sidebar else "None"
    return "\n".join(["Research", f"Enabled · {enabled}", *(row.line for row in st.picker)])


def _format_index_hits(query: str, hits: tuple[IndexHit, ...], selected_ref: str | None,
                       stale: Mapping[str, EvidenceState] = MappingProxyType({})) -> str:
    """The query, one line per result and the selected result's excerpt. A STALE result says so in place of its excerpt."""
    if not hits:
        return f"Index · {query}\nNo match"
    lines = [f"Index · {query}"]
    # The number is what `/index open` takes.
    for number, hit in enumerate(hits, 1):
        says = f" · {stale[hit.ref].label}" if hit.ref in stale else ""
        lines.append(f"{'›' if hit.ref == selected_ref else ' '} {number} · {index_target.shown_name(hit.ref)}{says}")
    # Long rows wrap to the edge, so the excerpt starts there too.
    lines.extend(" ".join(hit.excerpt.split()) for hit in hits if hit.ref == selected_ref and hit.excerpt and hit.ref not in stale)
    return "\n".join(lines)


def _sources(count: int) -> str:
    return f"Index · {_count(count, 'source')}"


def linked_from_lines(info: ForgeInspection) -> list[str]:
    """One line for each latest record that links to this one, and the revision it cites."""
    return [f"Linked from · {r['title']} · {r['relation']} v{r['to_revision']} · {r['id']}@v{r['revision']}" for r in info.linked_from]


def _handle_forge(client: ResearchLiteClient, rest: str) -> str:
    if not rest or rest == "list":
        rows = client.forge_list()
        return "\n".join(["Forge", *(f"{r['title']} · {code_label(str(r['kind']))} · v{r['revision']} · {r['id']}" for r in rows)]) if rows else "Forge · No records"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op in ("create", "revise"):
        rec = client.forge_create(_parse_json_object(arg)) if op == "create" else client.forge_revise(_parse_json_object(arg))
        return f"Forge · {rec['title']} · v{rec['revision']} · {rec['id']}"
    if op == "history":
        rows = client.forge_history(_required(arg, "Usage: /forge history ID"))
        return "\n".join([f"Forge · {arg}", *(f"v{r['revision']} · {r['title']}" for r in rows)]) if rows else f"Forge · {arg}\nNo revisions"
    if op == "graph":
        rows = client.forge_graph()
        return "\n".join(["Forge · Graph", *(f"{r['id']} · {_count(len(r.get('links', [])), 'link')}" for r in rows)]) if rows else "Forge · Graph empty"
    if op in ("inspect", "open"):
        tokens = shlex.split(arg)
        if not tokens or len(tokens) > 2:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /forge inspect ID [REV]")
        info = client.forge_inspect(tokens[0], int(tokens[1]) if len(tokens) == 2 else None)
        lines = [f"Forge · {info.record_id}"]
        if info.record is not None:
            lines.append(f"{info.record['title']} · {code_label(str(info.record['kind']))} · v{info.record['revision']}")
            if info.record.get("body"):
                lines.append(str(info.record["body"]))
        if info.evidence_state is not EvidenceState.NONE:
            lines.append(f"Evidence · {info.evidence_state.label}" + (f" · {info.evidence_path}" if info.evidence_path else ""))
        lines.extend(f"Link · {lnk['relation']} {lnk['id']}@v{lnk['revision']}" for lnk in info.links)
        lines.extend(linked_from_lines(info))
        if info.history:
            lines.append("History · " + ", ".join(f"v{h['revision']}" for h in info.history))
        return "\n".join(lines)
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /forge [list|create|revise|history|inspect|graph]")


def _split_tokens(raw: str, usage: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError as exc:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage) from exc


def _parse_nonneg_int(raw: Any, usage: str) -> int:
    if isinstance(raw, bool):
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage) from exc
    if value < 0:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage)
    return value


def _handle_rhodes(client: ResearchLiteClient, rest: str) -> str:
    if not rest or rest == "list":
        rows = client.rhodes_list()
        return "\n".join(["Rhodes", *(f"{r['id']} · {code_label(str(r['state']))} · {r['finished']}/{r['total']} rollouts · {_format_score(r.get('score'))}{AnswersFrom.read(r).said}" for r in rows)]) if rows else "Rhodes · No experiments"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op == "submit":
        t = client.rhodes_submit(_parse_json_object(arg))
        return f"Rhodes · {t['id']} · {code_label(str(t['state']))} · {t['finished']}/{t['total']} rollouts{AnswersFrom.read(t).said}"
    if op == "status":
        t = client.rhodes_status(_required(arg, "Usage: /rhodes status ID"))
        # A Rhodes that does not say who answered may still name a stand-in in its trace.
        trace = client.rhodes_trace(arg) if AnswersFrom.read(t) is AnswersFrom.NOT_SAID else ()
        return "\n".join([f"{t['id']} · {code_label(str(t['state']))}", model_line(t, trace), f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}"])
    if op == "stream":
        cursor = _parse_nonneg_int(arg, "Usage: /rhodes stream [CURSOR]") if arg else 0
        data = client.rhodes_stream(cursor)
        events = data.get("events", [])
        return "\n".join([f"Rhodes stream · cursor {data.get('cursor', 0)} · {_count(len(events), 'event')}", *(f"#{e['seq']} {code_label(str(e['kind']))} · {e['object']}" for e in events)])
    if op == "cancel":
        t = client.rhodes_cancel(_required(arg, "Usage: /rhodes cancel ID"))
        return f"{t['id']} · {code_label(str(t['state']))}"
    if op == "reconcile":
        t = client.rhodes_reconcile(_required(arg, "Usage: /rhodes reconcile ID"))
        because = f" · {said}" if (said := why(ValueError(str(t.get("reason") or "")))) else ""
        return f"{t['id']} · {code_label(str(t['state']))}{because}"
    if op == "trace":
        steps = client.rhodes_trace(_required(arg, "Usage: /rhodes trace ID"))
        if not steps:
            return f"Rhodes · {arg}\nNo rollouts"
        return "\n".join([
            # Each stored step names who answered it, and one trial has one source.
            f"Rhodes · {arg}{AnswersFrom.read(steps[0], 'provider').said}",
            *(f"Rollout {int(s['step']) + 1} · {'Passed' if s.get('matched') else 'Missed'} · {s.get('elapsed_ms', 0)} ms" for s in steps),
        ])
    if op == "compare":
        if arg.startswith("{"):
            parsed = _parse_json_object(arg)
            trial_id, baseline_id = str(parsed.get("id", "")), str(parsed.get("baseline", ""))
        else:
            tokens = _split_tokens(arg, "Usage: /rhodes compare ID BASELINE")
            if len(tokens) != 2:
                raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes compare ID BASELINE")
            trial_id, baseline_id = tokens[0], tokens[1]
        if not trial_id or not baseline_id:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes compare ID BASELINE")
        cmp = client.rhodes_compare(trial_id, baseline_id)
        delta_pct = round(float(cmp.get("delta", 0.0)) * 100)
        sign = "+" if delta_pct >= 0 else ""
        return f"Compare · {trial_id} vs {baseline_id}\nCandidate {_format_score(cmp.get('candidate'))} · Baseline {_format_score(cmp.get('baseline'))} · Delta {sign}{delta_pct}%{AnswersFrom.read(cmp, 'candidate_from').said}"
    if op == "export":
        data = client.rhodes_export(_required(arg, "Usage: /rhodes export ID"))
        t = data["trial"]
        lines = [f"{t['id']} · {code_label(str(t['state']))}", f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}{AnswersFrom.read(t).said}"]
        if isinstance(data.get("orchestra"), dict):
            orch = data["orchestra"]
            lines.append(f"Controller · {code_label(str(orch.get('decision', '')))} · #{orch.get('sequence', 0)}")
        lines.extend(f"Rollout {int(s['step']) + 1} · {'Passed' if s.get('matched') else 'Missed'} · {s.get('elapsed_ms', 0)} ms" for s in data.get("trace", []))
        return "\n".join(lines)
    if op == "replay":
        receipt = client.rhodes_replay(_required(arg, "Usage: /rhodes replay ID"))
        label = "Replay verified" if receipt.get("parity") is True else "Replay mismatch"
        return f"{label} · {str(receipt.get('decision', '')).capitalize()} · #{receipt.get('sequence', 0)}"
    if op in ("orchestra_inspect", "orchestra_replay"):
        if arg.startswith("{"):
            parsed = _parse_json_object(arg)
            journal_path = str(parsed.get("journal", ""))
            desc_raw = parsed.get("descriptor")
            descriptor_path = str(desc_raw) if desc_raw is not None else None
        else:
            tokens = _split_tokens(arg, f"Usage: /rhodes {op} JOURNAL [DESCRIPTOR]")
            if not tokens or len(tokens) > 2:
                raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, f"Usage: /rhodes {op} JOURNAL [DESCRIPTOR]")
            journal_path = tokens[0]
            descriptor_path = tokens[1] if len(tokens) == 2 else None
        if not journal_path:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, f"Usage: /rhodes {op} JOURNAL [DESCRIPTOR]")
        report = (
            client.rhodes_orchestra_inspect(journal_path, descriptor_path)
            if op == "orchestra_inspect"
            else client.rhodes_orchestra_replay(journal_path, descriptor_path)
        )
        if op == "orchestra_replay" and descriptor_path is None:
            status = "Replay verified" if report.get("parity") is True else "Replay mismatch"
            return f"Controller · {status} · {_count(int(report.get('external_calls', 0)), 'external call')}"
        summary = report.get("status") or report.get("decision") or report.get("schema", "verified")
        return f"Controller · {str(summary).capitalize()} · {journal_path}"
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes [list|submit|status|stream|trace|cancel|compare|reconcile|export|replay|orchestra_inspect|orchestra_replay]")


def _open_index(client: ResearchLiteClient, session: IndexSearchSession, typed: str) -> str:
    usage = "Usage: /index open NAME [HASH] | HASH | ROW"
    words = _split_tokens(typed, usage)
    if not words:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage)
    found = index_target.resolve(words, session.hits, client.db_path)
    if isinstance(found, index_target.NotIndexed):
        client.index_refresh()  # A trial or a file from after the last search. An index that is off refuses here.
        found = index_target.resolve(words, session.hits, client.db_path)
    match found:
        case index_target.Several(refs):
            return "\n".join([f"Index · {typed}", "Several documents", *(f"  {index_target.shown_name(ref)}" for ref in refs)])
        case index_target.NotIndexed():
            return f"Index · {typed}\nNot in the index"
        case index_target.Target(ref, sha):
            opened = client.index_open(ref, sha)
    session.record_open(ref, opened)
    if opened.state is not EvidenceState.VERIFIED:
        return f"Index · {index_target.shown_name(ref)}\n{opened.state.label}"
    return f"Index · {index_target.shown_name(opened.ref)}\n{opened.summary or opened.body or ''}"


def _handle_index(client: ResearchLiteClient, owner: Any, rest: str) -> str:
    session = _session_for(owner, client.workspace)
    if not rest or rest == "list":
        sources = client.index_list()
        return "\n".join(["Index · Sources", *(str(r["path"]) for r in sources)]) if sources else "Index · No sources"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op == "back":
        query, _, hits, selected = session.back_to_results()
        if not query:
            return "Index · No active search"
        # The file may have changed since the search, and its excerpt is on screen again.
        shown = next((hit for hit in hits if hit.ref == selected), None)
        if shown is not None:
            session.checked(shown.ref, client.index_open(shown.ref, shown.sha).state)
        return _format_index_hits(query, hits, selected, session.stale)
    if op == "add":
        return _sources(len(client.index_add(arg)))
    if op == "remove":
        return _sources(len(client.index_remove(arg)))
    if op == "refresh":
        return f"Index · {_count(int(client.index_refresh().get('documents', 0)), 'document')}"
    if op == "search":
        source, query = None, arg
        if arg.startswith("{"):
            parsed = _parse_json_object(arg)
            query, source = str(parsed.get("query", "")), parsed.get("source")
        elif arg.startswith("--source "):
            tokens = arg.split(maxsplit=2)
            if len(tokens) < 3:
                raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /index search [--source SRC] QUERY")
            source, query = tokens[1], tokens[2]
        result = client.index_search(query, source=source)
        session.record_search(result)
        return _format_index_hits(result.query, result.hits, session.selected_ref)
    if op == "open":
        return _open_index(client, session, arg)
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /index [list|add|remove|refresh|search|open|back|ask|reader]")


def hillclimb_on(profile: object) -> bool:
    """Whether a session with PROFILE has Hillclimb: the one rule of F5, `/research` and the Mac app."""
    return isinstance(profile, Mapping) and "hillclimb" in (profile.get("plugins") or ())


def _session_has_hillclimb(client: Any) -> bool:
    """Read from the snapshot, as the terminal does: a viewer may read it too."""
    return client is not None and hillclimb_on(client.send("snapshot").get("profile"))


def dispatch_slash_command(name: str, rest: str, workspace: Path, *, owner: Any = None, environ: Mapping[str, str] | None = None) -> str:
    """Execute `/research`, `/forge`, `/rhodes`, or `/index` and return overlay text."""
    client = ResearchLiteClient(workspace, environ=environ, read_only=getattr(owner, "viewer", None) is not None)
    if name == "research":
        tokens = rest.split()
        if not tokens:
            return _format_status(client.status(hillclimb_enabled=_session_has_hillclimb(owner)))
        if tokens[0] == "experiments":
            proj = client.experiments_projection()
            if not proj.enabled:
                return "Experiments · Disabled"
            return "\n".join(["Experiments", *(f"{r.id} · {r.state_label} · {r.finished}/{r.total}{r.answers_from.said}" for r in proj.rows)]) if proj.rows else "Experiments · None"
        match tokens:
            case ["enable", plugin]:
                return _format_status(client.turn_on(plugin, hillclimb_enabled=_session_has_hillclimb(owner)))
            case ["disable", plugin]:
                return _format_status(client.set_enabled(plugin, False, hillclimb_enabled=_session_has_hillclimb(owner)))
            case ["update", *plugins] if plugins and all(client.install.has_plugin(plugin) for plugin in plugins):
                kept = client.bring(frozenset(plugins))
                shown = _format_status(client.status(hillclimb_enabled=_session_has_hillclimb(owner)))
                return shown if kept is None else f"{shown}\nOld program · {kept}"
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /research [enable|disable|update PLUGIN | experiments]")
    if name == "forge":
        return _handle_forge(client, rest)
    if name == "rhodes":
        return _handle_rhodes(client, rest)
    if name == "index":
        return _handle_index(client, owner, rest)
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)


def dispatch_owner_command(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """`side-angel research-*`: the app's operations, for the session's own workspace and install only."""
    if local.client.viewer is not None:
        raise ValueError("owner_required")
    # An app from before 0.0.8 still sends `hillclimb_enabled`. The session's own profile decides.
    if arguments.keys() - {"plugin", "enabled", "operation", "payload", "hillclimb_enabled", "workspace"}:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
    if Path(str(arguments.get("workspace", local.workspace))).resolve() != Path(local.workspace).resolve():
        raise ResearchLiteError(ResearchRefusalCode.OTHER_WORKSPACE)
    if action == "research-toggle" and type(arguments.get("enabled")) is not bool:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
    return dispatch_companion_rpc(local, action, arguments)


def dispatch_companion_rpc(local: Any, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Handle companion bridge RPCs for Mac Desktop Lite Research surfaces."""
    if action not in _RPC_ACTIONS:
        raise ValueError("app_request_refused")
    workspace_raw = arguments.get("workspace") or getattr(local, "workspace", None)
    if not workspace_raw:
        raise ValueError("workspace_required")
    environ = dict(os.environ)
    if isinstance(arguments.get("research_home"), str) and arguments["research_home"].strip():
        environ["SYNTH_RESEARCH_HOME"] = arguments["research_home"].strip()
    client = ResearchLiteClient(Path(str(workspace_raw)), environ=environ)
    if action == "research-status":
        return client.status(hillclimb_enabled=_session_has_hillclimb(local.client)).to_dict()
    if action == "research-toggle":
        plugin = str(arguments.get("plugin", ""))
        if arguments.get("enabled") is True:
            return client.turn_on(plugin, hillclimb_enabled=_session_has_hillclimb(local.client)).to_dict()
        return client.set_enabled(plugin, False, hillclimb_enabled=_session_has_hillclimb(local.client)).to_dict()
    if action == "research-experiments":
        return client.experiments_projection().to_dict()
    plugin, operation, payload = str(arguments.get("plugin", "")), str(arguments.get("operation", "")), arguments.get("payload", {})
    if not isinstance(payload, dict):
        raise ValueError("invalid_arguments")  # noqa: TRY004 - the caller maps a ValueError's code to its refusal
    if plugin == "forge" and operation == "inspect":
        if not payload.get("id"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="forge")
        rev = _parse_nonneg_int(payload["revision"], "invalid_arguments") if payload.get("revision") is not None else None
        return {"result": client.forge_inspect(str(payload["id"]), rev).to_dict()}
    if plugin == "rhodes" and operation == "compare":
        if not payload.get("id") or not payload.get("baseline"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        return {"result": client.rhodes_compare(str(payload["id"]), str(payload["baseline"]))}
    if plugin == "rhodes" and operation in ("reconcile", "trace"):
        if not payload.get("id"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        run = client.rhodes_reconcile if operation == "reconcile" else client.rhodes_trace
        return {"result": run(str(payload["id"]))}
    if plugin == "rhodes" and operation in ("orchestra_inspect", "orchestra_replay"):
        if not payload.get("journal"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        desc = str(payload["descriptor"]) if payload.get("descriptor") is not None else None
        res = (
            client.rhodes_orchestra_inspect(str(payload["journal"]), desc)
            if operation == "orchestra_inspect"
            else client.rhodes_orchestra_replay(str(payload["journal"]), desc)
        )
        return {"result": res}
    if plugin == "index" and operation == "ask":
        from .research_ask import ask_rpc

        return {"result": ask_rpc(client, payload)}
    if plugin == "index" and operation == "search":
        if not payload.get("query"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="index")
        src = str(payload["source"]) if payload.get("source") is not None else None
        found = client.index_search(str(payload["query"]), source=src)
        _session_for(local, client.workspace).record_search(found)
        return {"result": found.to_dict()}
    if plugin == "index" and operation == "back":
        return {"result": _session_for(local, client.workspace).results()}
    if plugin == "index" and operation == "open":
        if not payload.get("ref") or payload.get("sha") is None:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="index")
        offset = _parse_nonneg_int(payload.get("offset", 0), "invalid_arguments")
        opened = client.index_open(str(payload["ref"]), str(payload["sha"]), offset=offset)
        _session_for(local, client.workspace).record_open(str(payload["ref"]), opened)
        return {"result": opened.to_dict()}
    return {"result": client.invoke(plugin, operation, payload)}
