"""Zero-coupling client bridge for Lite Research plugins (Forge, Rhodes, Index)."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from . import index_target
from .labels import code_label
from .research_index_text import about_hits, count, hit_details, mark
from .research_lite_types import (
    PLUGIN_TITLES,
    EvidenceState,
    ForgeInspection,
    IndexHit,
    IndexOpenResult,
    IndexSearchResult,
    IndexSearchSession,
    ResearchLiteError,
    ResearchPluginId,
    ResearchRefusalCode,
    ResearchSidebarEntry,
    ResearchStatus,
)
from .research_process import CallTimedOut, Finished, run_call
from .trial_answers import AnswersFrom, ExperimentRow, ExperimentsDisclosureProjection, cause_line, model_line

if TYPE_CHECKING:
    from .lite_plugins.discovery import LITE_PLUGINS, ResearchInstall, command_offered, discover_install

__all__ = [
    "LITE_PLUGINS", "PLUGIN_TITLES", "RESEARCH_ORDER",
    "EvidenceState", "ExperimentRow", "ExperimentsDisclosureProjection", "ForgeInspection",
    "IndexHit", "IndexOpenResult", "IndexSearchResult", "IndexSearchSession",
    "ResearchInstall", "ResearchLiteClient", "ResearchLiteError",
    "ResearchPluginId", "ResearchRefusalCode", "ResearchSidebarEntry", "ResearchStatus",
    "command_offered", "discover_install", "dispatch_companion_rpc", "dispatch_owner_command", "dispatch_slash_command", "hillclimb_on",
    "open_hit",
]


def __getattr__(name: str) -> Any:
    """Defer lite_plugins discovery/install modules until a Research command runs."""
    if name in {"LITE_COMMANDS", "LITE_PLUGINS", "ResearchInstall", "command_offered", "discover_install"}:
        from .lite_plugins import discovery

        return getattr(discovery, name)
    if name == "followed_install":
        from .lite_plugins.following import followed_install

        return followed_install
    if name == "LiteInstallRefused":
        from .lite_plugins.installer import LiteInstallRefused

        return LiteInstallRefused
    if name in {"install_for", "picker"}:
        from .lite_plugins import setup

        return getattr(setup, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Protocol and display constants matching synth-research CLI contract.
RESEARCH_PAYLOAD_MAX_BYTES = 262_144
RESEARCH_CLI_TIMEOUT_SECONDS = 15.0
RESEARCH_EXCERPT_LIMIT = 240

RESEARCH_ORDER: tuple[str, ...] = ("forge", "rhodes", "index", "hillclimb")
_RPC_ACTIONS = frozenset({"research-status", "research-toggle", "research-call", "research-experiments"})


Runner = Callable[[list[str], str, Mapping[str, str], float], Finished]


def _encode_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _map_evidence_error(code: str) -> EvidenceState:
    return {
        "changed": EvidenceState.CHANGED, "artifact_changed": EvidenceState.CHANGED, "moved": EvidenceState.MOVED,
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
        from .lite_plugins.following import followed_install

        self.install, self.update = followed_install(self._environ, read_only=read_only)

    @property
    def db_path(self) -> Path:
        return self.workspace / ".synth" / "research" / "local.sqlite"

    def invoke(self, plugin: str, operation: str, payload: Mapping[str, Any] | None = None, *, timeout_seconds: float | None = None, run: Runner = run_call) -> Any:
        from .lite_plugins.discovery import LITE_COMMANDS, LITE_PLUGINS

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
        command = [str(self.install.cli_path), "--workspace", str(self.workspace), plugin, operation, "-"]  # Any program can read another's arguments.
        try:
            finished = run(command, encoded, self._environ, self._timeout if timeout_seconds is None else timeout_seconds)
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
            line = parsed.get("line") if isinstance(parsed, dict) else None
            raise ResearchLiteError(code, plugin=lite_tag, line=line if type(line) is int else 0)
        return parsed

    def _list(self, plugin: str, op: str, payload: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        res = self.invoke(plugin, op, payload)
        return res if isinstance(res, list) else []

    def _dict(self, plugin: str, op: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return dict(self.invoke(plugin, op, payload))

    def status(self, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        from .lite_plugins.discovery import LITE_PLUGINS
        from .lite_plugins.setup import picker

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
        from .lite_plugins.discovery import LITE_PLUGINS

        if plugin not in LITE_PLUGINS:
            raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS)
        if not self.install.has_plugin(plugin):
            raise ResearchLiteError(ResearchRefusalCode.NOT_INSTALLED, plugin=plugin)
        self.invoke("research", "enable" if enabled else "disable", {"plugin": plugin})
        return self.status(hillclimb_enabled=hillclimb_enabled)

    def turn_on(self, plugin: str, *, hillclimb_enabled: bool = False) -> ResearchStatus:
        """Turn PLUGIN on in this workspace, and install it from this package when it is not there."""
        from .lite_plugins.discovery import LITE_PLUGINS

        if plugin in LITE_PLUGINS and not self.install.has_plugin(plugin):
            self.bring(frozenset({plugin}))
        return self.set_enabled(plugin, True, hillclimb_enabled=hillclimb_enabled)

    def bring(self, plugins: frozenset[str]) -> Path | None:
        """Install these plugins in this package's version, with the access it needs; return a kept old program."""
        from .lite_plugins.following import followed_install
        from .lite_plugins.installer import LiteInstallRefused
        from .lite_plugins.setup import install_for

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
            IndexHit(str(r["ref"]), str(r["sha"]), str(r.get("excerpt", ""))[:RESEARCH_EXCERPT_LIMIT],
                     int(r.get("offset", 0)), int(r.get("line", 0)), tuple(map(str, r.get("missing", ()))), r.get("weak") is True, str(r.get("shows") or ""))
            for r in (raw if isinstance(raw, list) else []) if isinstance(r, dict) and "ref" in r and "sha" in r
        )
        return IndexSearchResult(query, source, hits, EvidenceState.VERIFIED if hits else EvidenceState.NO_MATCH)

    def index_open(self, ref: str, sha: str, *, offset: int | None = None) -> IndexOpenResult:
        try:
            raw = self.invoke("index", "open", {"ref": ref, "sha": sha, **({} if offset is None else {"offset": offset})})
        except ResearchLiteError as exc:
            if exc.code in ("changed", "moved", "missing", "withdrawn", "withdrawn_or_missing", "inaccessible", "denied"):
                return IndexOpenResult(ref, sha, _map_evidence_error(exc.code), offset=offset or 0, moved_to=exc.line)
            raise
        return IndexOpenResult(
            str(raw.get("ref", ref)), str(raw.get("sha", sha)), EvidenceState.VERIFIED,
            str(raw.get("body", "")), int(raw.get("offset", 0)),
            str(raw["summary"]) if raw.get("summary") is not None else None,
        )


def open_hit(client: ResearchLiteClient, hit: IndexHit, found: IndexSearchSession) -> IndexOpenResult:
    """Open a result of the last search. If its file was edited since, say whether the same text is still in it, on another line.
    Index Lite says so itself until any search has read the new file. After that only this search still has the text."""
    opened = client.index_open(hit.ref, hit.sha, offset=hit.offset)
    if opened.state is not EvidenceState.CHANGED:
        return opened
    now = {again.line for again in client.index_search(found.query, source=found.source).hits if (again.ref, again.excerpt) == (hit.ref, hit.excerpt)}
    return replace(opened, state=EvidenceState.MOVED, moved_to=min(now)) if now and hit.line not in now else opened


def _required(arg: str, usage: str) -> str:
    if not arg:
        raise ResearchLiteError(ResearchRefusalCode.INVALID_ARGUMENTS, usage)
    return arg


def _format_score(score: Any) -> str:
    return "Exact match —" if score is None else f"Exact match {round(float(score) * 100)}%"


def _format_elapsed_ms(elapsed_ms: Any) -> str:
    if isinstance(elapsed_ms, bool) or not isinstance(elapsed_ms, (int, float)):
        return "—"
    return f"{elapsed_ms} ms"


def _format_delta(delta: Any) -> str:
    if delta is None or isinstance(delta, bool) or not isinstance(delta, (int, float)):
        return "Delta —"
    delta_pct = round(float(delta) * 100)
    sign = "+" if delta_pct >= 0 else ""
    return f"Delta {sign}{delta_pct}%"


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
    lines = [f"Index · {query}", *filter(None, [about_hits(hits)])]
    # The number is what `/index open` takes.
    for number, hit in enumerate(hits, 1):
        lines.append(" · ".join(filter(None, (f"{'›' if hit.ref == selected_ref else ' '} {number}", index_target.shown_name(hit.ref), mark(hit, stale)))))
    # Long rows wrap to the edge, so the excerpt starts there too.
    lines.extend(text for hit in hits if hit.ref == selected_ref and hit.ref not in stale for text in hit_details(hit))
    return "\n".join(lines)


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
        return "\n".join(["Forge · Graph", *(f"{r['id']} · {count(len(r.get('links', [])), 'link')}" for r in rows)]) if rows else "Forge · Graph empty"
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
        return "\n".join(filter(None, [f"{t['id']} · {code_label(str(t['state']))}", cause_line(t), model_line(t, trace), f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}"]))
    if op == "stream":
        cursor = _parse_nonneg_int(arg, "Usage: /rhodes stream [CURSOR]") if arg else 0
        data = client.rhodes_stream(cursor)
        events = data.get("events", [])
        return "\n".join([f"Rhodes stream · cursor {data.get('cursor', 0)} · {count(len(events), 'event')}", *(f"#{e['seq']} {code_label(str(e['kind']))} · {e['object']}" for e in events)])
    if op == "cancel":
        t = client.rhodes_cancel(_required(arg, "Usage: /rhodes cancel ID"))
        return f"{t['id']} · {code_label(str(t['state']))}"
    if op == "reconcile":
        t = client.rhodes_reconcile(_required(arg, "Usage: /rhodes reconcile ID"))
        return " · ".join(filter(None, (t["id"], code_label(str(t["state"])), cause_line(t))))
    if op == "trace":
        steps = client.rhodes_trace(_required(arg, "Usage: /rhodes trace ID"))
        if not steps:
            return f"Rhodes · {arg}\nNo rollouts"
        return "\n".join([
            # Each stored step names who answered it, and one trial has one source.
            f"Rhodes · {arg}{AnswersFrom.read(steps[0], 'provider').said}",
            *(f"Rollout {int(s['step']) + 1} · {'Passed' if s.get('matched') else 'Missed'} · {_format_elapsed_ms(s.get('elapsed_ms'))}" for s in steps),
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
        return f"Compare · {trial_id} vs {baseline_id}\nCandidate {_format_score(cmp.get('candidate'))} · Baseline {_format_score(cmp.get('baseline'))} · {_format_delta(cmp.get('delta'))}{AnswersFrom.read(cmp, 'candidate_from').said}"
    if op == "export":
        data = client.rhodes_export(_required(arg, "Usage: /rhodes export ID"))
        t = data["trial"]
        lines = [f"{t['id']} · {code_label(str(t['state']))}", *filter(None, [cause_line(t)]), f"{t['finished']}/{t['total']} rollouts · {_format_score(t.get('score'))}{AnswersFrom.read(t).said}"]
        if isinstance(data.get("orchestra"), dict):
            orch = data["orchestra"]
            lines.append(f"Controller · {code_label(str(orch.get('decision', '')))} · #{orch.get('sequence', 0)}")
        lines.extend(f"Rollout {int(s['step']) + 1} · {'Passed' if s.get('matched') else 'Missed'} · {_format_elapsed_ms(s.get('elapsed_ms'))}" for s in data.get("trace", []))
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
            return f"Controller · {status} · {count(int(report.get('external_calls', 0)), 'external call')}"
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
            hit = next((found for found in session.hits if (found.ref, found.sha) == (ref, sha)), None)
            opened = open_hit(client, hit, session) if hit else client.index_open(ref, sha)
    session.record_open(ref, opened)
    if opened.state is not EvidenceState.VERIFIED:
        now_at = f" · line {opened.moved_to}" if opened.moved_to else ""
        return f"Index · {index_target.shown_name(ref)}\n{opened.state.label}{now_at}"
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
            session.checked(shown.ref, open_hit(client, shown, session).state)
        return _format_index_hits(query, hits, selected, session.stale)
    if op == "add":
        return f"Index · {count(len(client.index_add(arg)), 'source')}"
    if op == "remove":
        return f"Index · {count(len(client.index_remove(arg)), 'source')}"
    if op == "refresh":
        return f"Index · {count(int(client.index_refresh().get('documents', 0)), 'document')}"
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
        offset = None if payload.get("offset") is None else _parse_nonneg_int(payload["offset"], "invalid_arguments")
        opened = client.index_open(str(payload["ref"]), str(payload["sha"]), offset=offset)
        _session_for(local, client.workspace).record_open(str(payload["ref"]), opened)
        return {"result": opened.to_dict()}
    return {"result": client.invoke(plugin, operation, payload)}
