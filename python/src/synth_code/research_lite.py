"""Zero-coupling client bridge for Lite Research plugins (Forge, Rhodes, Index)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

__all__ = [
    "LITE_PLUGINS", "PLUGIN_TITLES", "RESEARCH_ORDER", "SIDEBAR_LABELS",
    "EvidenceState", "ExperimentRow", "ExperimentsDisclosureProjection", "ForgeInspection",
    "IndexHit", "IndexOpenResult", "IndexSearchResult", "IndexSearchSession",
    "ResearchInstall", "ResearchLiteClient", "ResearchLiteError", "ResearchPickerEntry",
    "ResearchPluginId", "ResearchRefusalCode", "ResearchSidebarEntry", "ResearchStatus",
    "discover_install", "dispatch_companion_rpc", "dispatch_slash_command",
]

# Protocol and display constants matching synth-research CLI contract.
RESEARCH_PAYLOAD_MAX_BYTES = 262_144
RESEARCH_CLI_TIMEOUT_SECONDS = 15.0
RESEARCH_DIGEST_WIDTH = 12
RESEARCH_EXCERPT_LIMIT = 240

LITE_PLUGINS: tuple[str, ...] = ("forge", "rhodes", "index")
RESEARCH_ORDER: tuple[str, ...] = ("forge", "rhodes", "index", "hillclimb")
PLUGIN_TITLES: Mapping[str, str] = {"forge": "Forge Lite", "rhodes": "Rhodes Lite", "index": "Index Lite", "hillclimb": "Hillclimb"}
SIDEBAR_LABELS: Mapping[str, str] = {"forge": "Forge", "rhodes": "Rhodes", "index": "Index", "hillclimb": "Hillclimb"}
_SUBCOMMANDS = frozenset({"research", "forge", "rhodes", "index"})
_RPC_ACTIONS = frozenset({"research-status", "research-toggle", "research-call", "research-experiments"})


class ResearchPluginId(StrEnum):
    FORGE, RHODES, INDEX, HILLCLIMB = "forge", "rhodes", "index", "hillclimb"


class ResearchRefusalCode(StrEnum):
    NOT_INSTALLED, PLUGIN_DISABLED = "not_installed", "plugin_disabled"
    WORKSPACE_REQUIRED, INVALID_ARGUMENTS = "workspace_required", "invalid_arguments"
    CLI_FAILED, CLI_TIMEOUT, MALFORMED_RESPONSE = "cli_failed", "cli_timeout", "malformed_response"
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
    "cli_failed": "Unavailable", "cli_timeout": "Timed out", "malformed_response": "Unavailable",
    "record_missing": "Unavailable", "revision_conflict": "Revision conflict", "trial_missing": "Unavailable",
    "trial_conflict": "Trial conflict", "workspace_busy": "Workspace busy", "artifact_missing": "Unavailable",
    "artifact_changed": "Changed", "missing": "Unavailable", "changed": "Changed",
    "withdrawn": "Withdrawn", "withdrawn_or_missing": "Withdrawn", "inaccessible": "Inaccessible",
    "denied": "Inaccessible", "no_match": "No match", "unknown_operation": "Unsupported operation",
    "not_comparable": "Not comparable", "orchestra_cli_unavailable": "Controller unavailable",
    "orchestra_diverged": "Replay mismatch", "orchestra_failed": "Controller failed",
    "orchestra_refused": "Controller refused", "orchestra_verification_refused": "Controller refused",
    "orchestra_verification_timeout": "Timed out", "orchestra_journal_missing": "Missing",
    "orchestra_descriptor_missing": "Missing", "invalid_orchestra_report": "Unavailable",
    "missing_or_duplicate_start": "Replay unavailable", "journal_conflict": "Journal conflict",
}


class ResearchLiteError(ValueError):
    """Typed refusal raised by the Lite Research client bridge."""

    def __init__(self, code: str, detail: str | None = None, *, plugin: str | None = None) -> None:
        self.code = code
        self.plugin = plugin
        self.status_label = _HUMAN_LABELS.get(code, "Unavailable")
        prefix = f"{PLUGIN_TITLES[plugin]} · " if plugin in PLUGIN_TITLES else ""
        super().__init__(detail if detail else f"{prefix}{self.status_label}")


@dataclass(frozen=True, slots=True)
class ResearchInstall:
    prefix: Path | None; cli_path: Path | None; installed: tuple[str, ...]; manifests: Mapping[str, Mapping[str, Any]]
    def has_plugin(self, plugin: str) -> bool: return plugin in self.installed

@dataclass(frozen=True, slots=True)
class ResearchSidebarEntry:
    id: str; label: str; title: str; is_lite: bool

@dataclass(frozen=True, slots=True)
class ResearchPickerEntry:
    id: str; title: str; installed: bool; enabled: bool; state_label: str


@dataclass(frozen=True, slots=True)
class ResearchStatus:
    workspace: Path
    prefix: Path | None
    installed: tuple[str, ...]
    enabled: tuple[str, ...]
    sidebar: tuple[ResearchSidebarEntry, ...]
    picker: tuple[ResearchPickerEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": str(self.workspace),
            "prefix": str(self.prefix) if self.prefix is not None else None,
            "installed": list(self.installed),
            "enabled": list(self.enabled),
            "sidebar": [asdict(item) for item in self.sidebar],
            "picker": [{"id": i.id, "title": i.title, "installed": i.installed, "enabled": i.enabled, "state": i.state_label} for i in self.picker],
        }


@dataclass(frozen=True, slots=True)
class ForgeInspection:
    record_id: str
    record: Mapping[str, Any] | None
    history: tuple[Mapping[str, Any], ...]
    links: tuple[Mapping[str, Any], ...]
    evidence_state: EvidenceState
    evidence_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.record_id, "record": dict(self.record) if self.record is not None else None,
            "history": [dict(r) for r in self.history], "links": [dict(r) for r in self.links],
            "evidence_state": self.evidence_state.value, "evidence_label": self.evidence_state.label,
            "evidence_path": self.evidence_path,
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


@dataclass(frozen=True, slots=True)
class ExperimentRow:
    id: str
    state: str
    state_label: str
    model: str
    finished: int
    total: int
    score: float | None
    active: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ExperimentsDisclosureProjection:
    enabled: bool
    rows: tuple[ExperimentRow, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "active_count": sum(1 for r in self.rows if r.active), "rows": [asdict(r) for r in self.rows]}


class IndexSearchSession:
    """Preserves Index query and selection across evidence open and return."""

    def __init__(self) -> None:
        self.query: str = ""
        self.source: str | None = None
        self.hits: tuple[IndexHit, ...] = ()
        self.selected_ref: str | None = None
        self.opened: IndexOpenResult | None = None

    def record_search(self, result: IndexSearchResult) -> None:
        self.query, self.source, self.hits, self.opened = result.query, result.source, result.hits, None
        if self.selected_ref not in {h.ref for h in result.hits}:
            self.selected_ref = result.hits[0].ref if result.hits else None

    def record_open(self, ref: str, result: IndexOpenResult) -> None:
        self.selected_ref, self.opened = ref, result

    def back_to_results(self) -> tuple[str, str | None, tuple[IndexHit, ...], str | None]:
        self.opened = None
        return self.query, self.source, self.hits, self.selected_ref


def _encode_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _inspect_prefix(prefix: Path) -> ResearchInstall | None:
    if not prefix.is_absolute() or not prefix.is_dir():
        return None
    resolved = prefix.resolve()
    cli_path = resolved / "bin" / "synth"
    if not cli_path.is_file() or not os.access(cli_path, os.X_OK):
        return ResearchInstall(resolved, None, (), {})
    installed: list[str] = []
    manifests: dict[str, Mapping[str, Any]] = {}
    for name in LITE_PLUGINS:
        mpath = resolved / "plugins" / f"{name}-lite" / "plugin.json"
        pypath = resolved / "packages" / f"{name}-lite" / f"{name}_lite.py"
        if not mpath.is_file() or not pypath.is_file():
            continue
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(manifest, dict) and manifest.get("id") == f"{name}-lite":
            installed.append(name)
            manifests[name] = manifest
    return ResearchInstall(resolved, cli_path, tuple(installed), manifests)


def discover_install(environ: Mapping[str, str] | None = None) -> ResearchInstall:
    """Discover independently installed Lite plugins under SYNTH_RESEARCH_HOME or standard user paths."""
    env = os.environ if environ is None else environ
    raw_home = env.get("SYNTH_RESEARCH_HOME", "").strip()
    if raw_home:
        found = _inspect_prefix(Path(raw_home))
        return found if found is not None else ResearchInstall(None, None, (), {})
    candidates: list[Path] = []
    user_home = env.get("HOME", "").strip()
    if user_home:
        home_path = Path(user_home)
        if home_path.is_absolute():
            candidates.append(home_path / ".local" / "share" / "synth-research")
            candidates.append(home_path / ".synth-code" / "research")
    raw_path = env.get("PATH", "").strip()
    if raw_path:
        which_synth = shutil.which("synth", path=raw_path)
        if which_synth:
            synth_path = Path(which_synth)
            if synth_path.is_absolute():
                candidates.append(synth_path.resolve().parent.parent)
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        found = _inspect_prefix(candidate)
        if found is not None and found.cli_path is not None and found.installed:
            return found
    return ResearchInstall(None, None, (), {})


def _map_evidence_error(code: str) -> EvidenceState:
    return {
        "changed": EvidenceState.CHANGED, "artifact_changed": EvidenceState.CHANGED,
        "withdrawn": EvidenceState.WITHDRAWN, "withdrawn_or_missing": EvidenceState.WITHDRAWN,
        "missing": EvidenceState.MISSING, "artifact_missing": EvidenceState.MISSING,
        "inaccessible": EvidenceState.INACCESSIBLE, "denied": EvidenceState.INACCESSIBLE,
    }.get(code, EvidenceState.MISSING)


class ResearchLiteClient:
    """Workspace-scoped client delegating to the installed Lite Research CLI."""

    def __init__(self, workspace: Path | str, *, environ: Mapping[str, str] | None = None, timeout_seconds: float = RESEARCH_CLI_TIMEOUT_SECONDS) -> None:
        raw = Path(workspace)
        if not raw.exists() or not raw.is_dir():
            raise ResearchLiteError(ResearchRefusalCode.WORKSPACE_REQUIRED)
        self.workspace = raw.resolve(strict=True)
        self._environ = dict(os.environ if environ is None else environ)
        self._timeout = timeout_seconds
        self.install = discover_install(self._environ)

    @property
    def db_path(self) -> Path:
        return self.workspace / ".synth" / "research" / "local.sqlite"

    def invoke(self, plugin: str, operation: str, payload: Mapping[str, Any] | None = None) -> Any:
        if plugin not in _SUBCOMMANDS:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
        lite_tag = plugin if plugin in LITE_PLUGINS else None
        if self.install.cli_path is None or (lite_tag and not self.install.has_plugin(plugin)):
            raise ResearchLiteError(ResearchRefusalCode.NOT_INSTALLED, plugin=lite_tag)
        encoded = _encode_json({} if payload is None else dict(payload))
        if len(encoded.encode("utf-8")) > RESEARCH_PAYLOAD_MAX_BYTES:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin=lite_tag)
        proc = subprocess.Popen(
            [str(self.install.cli_path), "--workspace", str(self.workspace), plugin, operation, encoded],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._environ, start_new_session=True, text=True,
        )
        try:
            stdout, _ = proc.communicate(timeout=self._timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise ResearchLiteError(ResearchRefusalCode.CLI_TIMEOUT, plugin=lite_tag) from exc
        raw_out = stdout.strip()
        if not raw_out:
            raise ResearchLiteError(ResearchRefusalCode.MALFORMED_RESPONSE, plugin=lite_tag)
        try:
            parsed = json.loads(raw_out)
        except ValueError as exc:
            raise ResearchLiteError(ResearchRefusalCode.MALFORMED_RESPONSE, plugin=lite_tag) from exc
        if proc.returncode != 0 or (isinstance(parsed, dict) and "error" in parsed and len(parsed) == 1):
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
        sidebar = tuple(ResearchSidebarEntry(n, SIDEBAR_LABELS[n], PLUGIN_TITLES[n], n in LITE_PLUGINS) for n in ordered)
        picker = tuple(ResearchPickerEntry(n, PLUGIN_TITLES[n], True, grants[n], "Enabled" if grants[n] else "Disabled") for n in LITE_PLUGINS if n in self.install.installed)
        return ResearchStatus(self.workspace, self.install.prefix, self.install.installed, ordered, sidebar, picker)

    def set_enabled(self, plugin: str, enabled: bool, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        if plugin not in LITE_PLUGINS:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
        if not self.install.has_plugin(plugin):
            raise ResearchLiteError(ResearchRefusalCode.NOT_INSTALLED, plugin=plugin)
        self.invoke("research", "enable" if enabled else "disable", {"plugin": plugin})
        return self.status(hillclimb_enabled=hillclimb_enabled)

    def forge_list(self) -> list[dict[str, Any]]: return self._list("forge", "list")
    def forge_create(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._dict("forge", "create", payload)
    def forge_revise(self, payload: Mapping[str, Any]) -> dict[str, Any]: return self._dict("forge", "revise", payload)
    def forge_history(self, record_id: str) -> list[dict[str, Any]]: return self._list("forge", "history", {"id": record_id})
    def forge_graph(self) -> list[dict[str, Any]]: return self._list("forge", "graph")

    def forge_inspect(self, record_id: str, revision: int | None = None) -> ForgeInspection:
        args: dict[str, Any] = {"id": record_id, **({"revision": revision} if revision is not None else {})}
        history = tuple(self.forge_history(record_id))
        try:
            record = self.invoke("forge", "open", args)
        except ResearchLiteError as exc:
            if exc.code not in ("artifact_changed", "artifact_missing", "denied", "inaccessible"):
                raise
            links = next((tuple(e["links"]) for e in self.forge_graph() if e.get("id") == record_id and isinstance(e.get("links"), list)), ())
            return ForgeInspection(record_id, None, history, links, _map_evidence_error(exc.code))
        artifact = record.get("artifact") if isinstance(record, dict) else None
        ev_state = EvidenceState.VERIFIED if isinstance(artifact, dict) else EvidenceState.NONE
        ev_path = str(artifact["path"]) if isinstance(artifact, dict) and "path" in artifact else None
        raw_links = record.get("links", []) if isinstance(record, dict) else []
        return ForgeInspection(record_id, record if isinstance(record, dict) else None, history, tuple(raw_links) if isinstance(raw_links, list) else (), ev_state, ev_path)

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
        rows = tuple(
            ExperimentRow(
                id=str(r["id"]), state=str(r.get("state", "unknown")), state_label=str(r.get("state", "unknown")).capitalize(),
                model=str(r.get("model", "")), finished=int(r.get("finished", 0)), total=int(r.get("total", 0)),
                score=float(r["score"]) if r.get("score") is not None else None, active=str(r.get("state", "")) == "running",
            )
            for r in self.rhodes_list() if isinstance(r, dict) and "id" in r
        )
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


def _short_digest(value: Any) -> str:
    return str(value or "")[:RESEARCH_DIGEST_WIDTH]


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
    rows = [f"{item.title} · {item.state_label}" for item in st.picker] or ["Lite plugins · Unavailable"]
    return "\n".join(["Research", f"Enabled · {enabled}", *rows])


def _format_index_hits(query: str, hits: tuple[IndexHit, ...], selected_ref: str | None) -> str:
    if not hits:
        return f"Index · {query}\nNo match"
    lines = [f"Index · {query}"]
    for hit in hits:
        lines.append(f"{'› ' if hit.ref == selected_ref else '  '}{hit.ref} · {_short_digest(hit.sha)}")
        if hit.excerpt:
            lines.append(f"    {hit.excerpt}")
    return "\n".join(lines)


def _handle_forge(client: ResearchLiteClient, rest: str) -> str:
    if not rest or rest == "list":
        rows = client.forge_list()
        return "\n".join(["Forge", *(f"{r['title']} · {r['kind']} · v{r['revision']} · {r['id']}" for r in rows)]) if rows else "Forge · No records"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op in ("create", "revise"):
        rec = client.forge_create(_parse_json_object(arg)) if op == "create" else client.forge_revise(_parse_json_object(arg))
        return f"Forge · {rec['title']} · v{rec['revision']} · {rec['id']}"
    if op == "history":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /forge history ID")
        rows = client.forge_history(arg)
        return "\n".join([f"Forge · {arg}", *(f"v{r['revision']} · {r['title']} · {_short_digest(r['digest'])}" for r in rows)]) if rows else f"Forge · {arg}\nNo revisions"
    if op == "graph":
        rows = client.forge_graph()
        return "\n".join(["Forge · Graph", *(f"{r['id']} · {len(r.get('links', []))} links" for r in rows)]) if rows else "Forge · Graph empty"
    if op in ("inspect", "open"):
        tokens = shlex.split(arg)
        if not tokens or len(tokens) > 2:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /forge inspect ID [REV]")
        info = client.forge_inspect(tokens[0], int(tokens[1]) if len(tokens) == 2 else None)
        lines = [f"Forge · {info.record_id}"]
        if info.record is not None:
            lines.append(f"{info.record['title']} · {info.record['kind']} · v{info.record['revision']}")
            if info.record.get("body"):
                lines.append(str(info.record["body"]))
        if info.evidence_state is not EvidenceState.NONE:
            lines.append(f"Evidence · {info.evidence_state.label}" + (f" · {info.evidence_path}" if info.evidence_path else ""))
        lines.extend(f"Link · {lnk['relation']} {lnk['id']}@v{lnk['revision']}" for lnk in info.links)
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
        return "\n".join(["Rhodes", *(f"{r['id']} · {str(r['state']).capitalize()} · {r['finished']}/{r['total']} rollouts · {_format_score(r.get('score'))}" for r in rows)]) if rows else "Rhodes · No experiments"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op == "submit":
        t = client.rhodes_submit(_parse_json_object(arg))
        return f"Rhodes · {t['id']} · {str(t['state']).capitalize()} · {t['finished']}/{t['total']} rollouts"
    if op == "status":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes status ID")
        t = client.rhodes_status(arg)
        return "\n".join([f"{t['id']}  ·  {str(t['state']).capitalize()}", f"Model · {t['model']}", f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}"])
    if op == "stream":
        cursor = _parse_nonneg_int(arg, "Usage: /rhodes stream [CURSOR]") if arg else 0
        data = client.rhodes_stream(cursor)
        events = data.get("events", [])
        return "\n".join([f"Rhodes stream · cursor {data.get('cursor', 0)} · {len(events)} events", *(f"#{e['seq']} {e['kind']} · {e['object']}" for e in events)])
    if op == "cancel":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes cancel ID")
        t = client.rhodes_cancel(arg)
        return f"{t['id']}  ·  {str(t['state']).capitalize()}"
    if op == "reconcile":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes reconcile ID")
        t = client.rhodes_reconcile(arg)
        reason = f" · {t['reason']}" if t.get("reason") else ""
        return f"{t['id']}  ·  {str(t['state']).capitalize()}{reason}"
    if op == "trace":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes trace ID")
        steps = client.rhodes_trace(arg)
        if not steps:
            return f"Rhodes · {arg}\nNo rollouts"
        return "\n".join([
            f"Rhodes · {arg}",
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
        return f"Compare · {trial_id} vs {baseline_id}\nCandidate {_format_score(cmp.get('candidate'))} · Baseline {_format_score(cmp.get('baseline'))} · Delta {sign}{delta_pct}%"
    if op == "export":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes export ID")
        data = client.rhodes_export(arg)
        t = data["trial"]
        lines = [f"{t['id']}  ·  {str(t['state']).capitalize()}", f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}"]
        if isinstance(data.get("orchestra"), dict):
            orch = data["orchestra"]
            lines.append(f"Controller · {str(orch.get('decision', '')).capitalize()} · #{orch.get('sequence', 0)}")
        lines.extend(f"Rollout {int(s['step']) + 1} · {'Passed' if s.get('matched') else 'Missed'} · {s.get('elapsed_ms', 0)} ms" for s in data.get("trace", []))
        return "\n".join(lines)
    if op == "replay":
        if not arg:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes replay ID")
        receipt = client.rhodes_replay(arg)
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
            return f"Controller · {status} · {report.get('external_calls', 0)} external calls"
        summary = report.get("status") or report.get("decision") or report.get("schema", "verified")
        return f"Controller · {str(summary).capitalize()} · {journal_path}"
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /rhodes [list|submit|status|stream|trace|cancel|compare|reconcile|export|replay|orchestra_inspect|orchestra_replay]")


def _handle_index(client: ResearchLiteClient, owner: Any, rest: str) -> str:
    session = _session_for(owner, client.workspace)
    if not rest or rest == "list":
        sources = client.index_list()
        return "\n".join(["Index · Sources", *(str(r["path"]) for r in sources)]) if sources else "Index · No sources"
    op, _, arg = rest.partition(" ")
    arg = arg.strip()
    if op == "back":
        query, _, hits, selected = session.back_to_results()
        return _format_index_hits(query, hits, selected) if query else "Index · No active search"
    if op == "add":
        return f"Index · {len(client.index_add(arg))} sources"
    if op == "remove":
        return f"Index · {len(client.index_remove(arg))} sources"
    if op == "refresh":
        return f"Index · {client.index_refresh().get('documents', 0)} documents"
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
        tokens = _split_tokens(arg, "Usage: /index open REF [SHA]")
        if not tokens:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /index open REF [SHA]")
        ref = tokens[0]
        sha = tokens[1] if len(tokens) > 1 else next((h.sha for h in session.hits if h.ref == ref), "")
        opened = client.index_open(ref, sha)
        session.record_open(ref, opened)
        if opened.state is not EvidenceState.VERIFIED:
            return f"Index · {ref}\n{opened.state.label}"
        return f"Index · {opened.ref} · {_short_digest(opened.sha)}\n{opened.summary or opened.body or ''}"
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /index [list|add|remove|refresh|search|open|back]")


def dispatch_slash_command(
    name: str, rest: str, workspace: Path, *, owner: Any = None, environ: Mapping[str, str] | None = None, hillclimb_enabled: bool = False,
) -> str:
    """Execute `/research`, `/forge`, `/rhodes`, or `/index` and return overlay text."""
    client = ResearchLiteClient(workspace, environ=environ)
    if name == "research":
        tokens = rest.split()
        if not tokens:
            return _format_status(client.status(hillclimb_enabled=hillclimb_enabled))
        if tokens[0] == "experiments":
            proj = client.experiments_projection()
            if not proj.enabled:
                return "Experiments · Disabled"
            return "\n".join(["Experiments", *(f"{r.id} · {r.state_label} · {r.finished}/{r.total}" for r in proj.rows)]) if proj.rows else "Experiments · None"
        if len(tokens) == 2 and tokens[0] in ("enable", "disable"):
            return _format_status(client.set_enabled(tokens[1], tokens[0] == "enable", hillclimb_enabled=hillclimb_enabled))
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, "Usage: /research [enable|disable PLUGIN | experiments]")
    if name == "forge":
        return _handle_forge(client, rest)
    if name == "rhodes":
        return _handle_rhodes(client, rest)
    if name == "index":
        return _handle_index(client, owner, rest)
    raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)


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
    hillclimb = bool(arguments.get("hillclimb_enabled", False))
    if action == "research-status":
        return client.status(hillclimb_enabled=hillclimb).to_dict()
    if action == "research-toggle":
        return client.set_enabled(str(arguments.get("plugin", "")), bool(arguments.get("enabled", False)), hillclimb_enabled=hillclimb).to_dict()
    if action == "research-experiments":
        return client.experiments_projection().to_dict()
    plugin, operation, payload = str(arguments.get("plugin", "")), str(arguments.get("operation", "")), arguments.get("payload", {})
    if not isinstance(payload, dict):
        raise ValueError("invalid_arguments")
    if plugin == "forge" and operation == "inspect":
        if not payload.get("id"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="forge")
        rev = _parse_nonneg_int(payload["revision"], "invalid_arguments") if payload.get("revision") is not None else None
        return {"result": client.forge_inspect(str(payload["id"]), rev).to_dict()}
    if plugin == "rhodes" and operation == "compare":
        if not payload.get("id") or not payload.get("baseline"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        return {"result": client.rhodes_compare(str(payload["id"]), str(payload["baseline"]))}
    if plugin == "rhodes" and operation == "reconcile":
        if not payload.get("id"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        return {"result": client.rhodes_reconcile(str(payload["id"]))}
    if plugin == "rhodes" and operation == "trace":
        if not payload.get("id"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="rhodes")
        return {"result": client.rhodes_trace(str(payload["id"]))}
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
    if plugin == "index" and operation == "search":
        if not payload.get("query"):
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="index")
        src = str(payload["source"]) if payload.get("source") is not None else None
        return {"result": client.index_search(str(payload["query"]), source=src).to_dict()}
    if plugin == "index" and operation == "open":
        if not payload.get("ref") or payload.get("sha") is None:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, plugin="index")
        offset = _parse_nonneg_int(payload.get("offset", 0), "invalid_arguments")
        return {"result": client.index_open(str(payload["ref"]), str(payload["sha"]), offset=offset).to_dict()}
    return {"result": client.invoke(plugin, operation, payload)}
