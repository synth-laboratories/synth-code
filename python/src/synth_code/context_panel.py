"""`/context`: what the next turns read, docked above the composer (the transcript stays put).

`gather` collects one `ContextModel` when the command runs; `render` lays it out for the pane
width on every frame. Sources, each labelled where it is shown:
- the owner view (`owner_view`): the docs each role's latest turn was built from
  (`context_docs`), the journal documents a turn reads now (`context_documents`: skill pins,
  Tanha standards, Pressure preferences, research notes), each side agent's effective
  `[temper.roles.*]` settings (`side_agents`) and the core's last provider usage;
- the owner view's `subagents` (core's delegation limits) and `nodes` (this run's subagents);
- the owner view's `plugins` (each bundled pack's real activation state) and `guides` (the
  runtime's compiled guide catalog, with which guides `read_guide` delivered this run). A core
  turn carries the guide index; a read guide arrives once as a tool result, so its tokens count
  under Conversation, never again under Skills;
- the workspace and Synth Code home on disk: `AGENTS.md` files discovered from the workspace up
  through ancestors (stopping at `$HOME`, capped at 32 KiB per file by the Rust runtime on a run's
  first core turn, displaying the nearest rows with an explicit truncation count when more exist
  and status derived from recorded `context_docs`) and, where the edition ships memory, the memory
  index and stores.

An older runtime's owner view lacks the newer fields; those sections then say the runtime
does not report them rather than claiming nothing was read. Token counts for docs are
estimates (bytes / 4) and are marked `~`; provider counts are exact.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .cells import cell_width, fit_cells, wrap_cells
from .edition import Feature, feature_available
from .instruction_history import CHANGE_WORDS, InstructionChange, changes
from .labels import code_words, event_words
from .limits import LIMITS
from .terminal_dock import (  # noqa: F401 - preserve the context panel dock API
    CLOSE_HINT,
    SCROLL_HINT,
    TRANSCRIPT_ROWS_MIN,
    DockScroll,
    Line,
    Segment,
    fit,
    fit_below_transcript,
)

if TYPE_CHECKING:
    from .context_transparency import (
        McpServerView,
        MemoryTransparencyView,
        RolesSummaryView,
        SkillSourceView,
    )


def __getattr__(name: str):
    if name in (
        "CONTEXT_TRANSPARENCY_SCHEMA",
        "McpServerView",
        "MemoryTransparencyView",
        "RolesSummaryView",
        "SkillSourceView",
        "discover_skill_sources",
        "gather_mcp_servers",
        "gather_memory_transparency",
        "gather_roles_summary",
        "is_plugin_enabled",
        "plugin_tier",
        "read_role_settings",
        "read_workspace_toml",
        "redact_text",
        "short_digest",
        "workspace_relative_path",
    ):
        from . import context_transparency

        value = getattr(context_transparency, name)
        globals()[name] = value
        return value
    if name == "project_file":
        from . import project_file

        globals()[name] = project_file
        return project_file
    if name == "skills":
        from . import skills

        globals()[name] = skills
        return skills
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

INSTRUCTIONS_FILE = "AGENTS.md"
PREFERENCES_FILE = "SECURITY.md"
# AGENTS.md files listed, nearest the workspace first.
_INSTRUCTION_FILES_MAX = 3
# Cells in the usage bar at full width.
_BAR_CELLS = 48
# Bytes per token for the doc estimates (marked `~` wherever shown).
_BYTES_PER_TOKEN = 4
_LABEL_CELLS = 14
_TOKEN_CELLS = 7
_NAME_CELLS = 12
_UNREPORTED = "this runtime does not report it · update Synth Code"
# Whose copy of its instructions an agent reads. A project's copy takes the place of the shipped one.
_COPIES = {"workspace": "this project's", "pack": "shipped"}
# In Menlo and in every Mac fallback font; `⛁` is in one font for formulas and drew an empty box.
CATEGORY_MARK = "■"
# Doc states whose body reached the turn; `truncated` is read but capped (AGENTS.md at 32 KiB).
_READ_STATES = ("used", "truncated")


@dataclass(frozen=True, slots=True)
class Category:
    """One slice of the core request: its colour, name, estimated tokens and detail."""

    label: str
    style: str
    tokens: int | None
    detail: str
    absent: bool = False


@dataclass(frozen=True, slots=True)
class SideAgentView:
    name: str
    settings: Mapping | None
    docs: tuple[Mapping, ...]


@dataclass(frozen=True, slots=True)
class InstructionFile:
    path: str
    lines: int
    size: int
    loaded: bool = False
    # Why the file was not read: the runtime's recorded code, or this terminal's own read failure.
    error: str | None = None
    # Content SHA-256 hex digest read freshly from disk so edits are unambiguously observable.
    sha256: str | None = None
    # Workspace-relative path when inside the bound workspace, else home-relative.
    workspace_path: str | None = None
    # `workspace` when inside the active workspace, `ancestor` when inherited from a parent folder.
    scope: str = "workspace"
    # Machine-readable effective status (`loaded`, `truncated`, `pending_first_turn`, `not_loaded`, ...).
    status: str = ""
    # Against the last session that read this file, from the digests the runtime recorded.
    change: InstructionChange = InstructionChange.NO_RECORD


@dataclass(frozen=True, slots=True)
class MemoryView:
    index: str
    index_bytes: int | None
    stores: tuple[str, ...]
    # `/memory` rows for this project: `Units · …` and `Recall · …`, same wording as `/memory`.
    project_rows: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ContextModel:
    run: str
    cursor: int
    core_model: str
    report: Mapping | None
    categories: tuple[Category, ...]
    side_reported: bool
    side_agents: tuple[SideAgentView, ...]
    skills_available: tuple[str, ...]
    skills_pinned: tuple[str, ...]
    memory: MemoryView | None
    instruction_files: tuple[InstructionFile, ...]
    subagents: SubagentsView | None = None
    plugins: tuple[PluginView, ...] = ()
    # Whether the runtime reports turn-context documents (`context_docs`) or recorded `agents_md` entries.
    loads_agents_md: bool = False
    # Bundled guides written for the owner (`skills.operator_guides`): listed, never given to core.
    skills_operator: tuple[str, ...] = ()
    # Total `AGENTS.md` files discovered before applying `_INSTRUCTION_FILES_MAX` display truncation.
    instruction_files_total: int | None = None
    # True when `view["context_docs"]` already contains at least one recorded core turn document.
    core_turn_recorded: bool = False
    # Effective-source transparency fields (SUB-248).
    workspace: str | None = None
    reserved_context_bytes: int | None = None
    skill_sources: tuple[SkillSourceView, ...] = ()
    memory_status: MemoryTransparencyView | None = None
    mcp_servers: tuple[McpServerView, ...] = ()
    roles: RolesSummaryView | None = None


# Category colours: styles every terminal theme defines (`terminal_layout.styles`).
_FAMILIES = (
    ("Skills", "approval", ("skill.pin",)),
    ("Standards", "side", ("tanha.constraint", "tanha.standard", "tanha.contract")),
    ("Feedback", "context-pink", ("pressure.correction", "pressure.decision")),
)
_RESEARCH = ("Research notes", "context-teal")
_GUIDE_INDEX = ("Guides", "task-running")
# The rest of the core request: messages, tool results and inline journal state.
_CONVERSATION = ("Conversation", "context-purple")


def _copy(origin: object) -> str:
    return _COPIES.get(str(origin), str(origin))


def _instructions(path: object, origin: object = None) -> str:
    """What an agent reads as its instructions. The shipped ones are no file that the person has."""
    if origin == "pack":
        return "shipped instructions"
    return f"{path} ({_copy(origin)})" if origin else str(path)


def _name_cells(names: Iterable[str]) -> int:
    """The width of a column of NAMES: two cells at least stay free before what follows a long one."""
    return max(_NAME_CELLS, *(cell_width(name) + 2 for name in names))


def _estimate(size: object) -> int | None:
    return -(-size // _BYTES_PER_TOKEN) if type(size) is int and size >= 0 else None


def _sum_estimates(docs: Sequence[Mapping]) -> int | None:
    """Sum estimated tokens across DOCS; returns None when DOCS is empty or any doc omits bytes."""
    if not docs:
        return None
    estimates = [_estimate(doc.get("bytes")) for doc in docs]
    if any(est is None for est in estimates):
        return None
    return sum(est for est in estimates if est is not None)


def _tokens(value: int | None) -> str:
    if value is None:
        return "—"
    return "~" + (f"{value / 1000:.1f}k" if value >= 1000 else str(value))


def _kib(size: object) -> str:
    if type(size) is not int or size < 0:
        return "size unknown"
    return f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"


def _home_relative(path: Path) -> str:
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


def _family(kind: str) -> tuple[str, str]:
    return next(((name, style) for name, style, kinds in _FAMILIES if kind in kinds), _RESEARCH)


def _preferences(docs: Iterable[Mapping]) -> list[Category]:
    """The SECURITY.md files of the last turns, with who got each, and those that could not be read."""
    readers: dict[tuple[str, str], list[str]] = {}
    core_docs: dict[str, Mapping] = {}
    for doc in docs:
        if doc.get("kind") == "security_md":
            path = str(doc.get("path"))
            readers.setdefault((path, str(doc.get("state"))), []).append(str(doc.get("role")))
            if doc.get("role") == "core" and doc.get("state") in _READ_STATES:
                core_docs[path] = doc
    read = [f"{_home_relative(Path(path))} ({', '.join(roles)})" for (path, state), roles in readers.items() if state in _READ_STATES]
    failed = []
    if any(state not in _READ_STATES for _, state in readers):
        from . import project_file

        failed = [f"✗ {_home_relative(Path(path))} ({project_file.refusal_words(state)})" for path, state in readers if state not in _READ_STATES]
    rows = []
    if read:
        rows.append(Category(PREFERENCES_FILE, "context-grey", _sum_estimates(list(core_docs.values())), " · ".join(read)))
    if failed:
        rows.append(Category(f"{PREFERENCES_FILE} not read", "error", None, " · ".join(failed), absent=True))
    return rows


def _categories(view: Mapping, memory: MemoryView | None) -> tuple[Category, ...]:
    reported_docs = "context_docs" in view
    core = [doc for doc in view.get("context_docs") or () if doc.get("role") == "core"]
    role_docs = [doc for doc in core if doc.get("kind") == "role_doc" and doc.get("state") == "used"]
    index = next((doc for doc in core if doc.get("kind") == "memory_index"), None)
    rows = [
        Category(
            "Synth Code",
            "code",
            _sum_estimates(role_docs),
            " · ".join(_instructions(doc.get("path"), doc.get("origin")) for doc in role_docs)
            or ("no core turn yet" if reported_docs else _UNREPORTED),
            absent=not role_docs,
        )
    ]
    agents_md = [doc for doc in core if doc.get("kind") == "agents_md" and doc.get("state") in _READ_STATES]
    if agents_md:
        rows.append(Category(
            INSTRUCTIONS_FILE,
            "context-grey",
            _sum_estimates(agents_md),
            " · ".join(
                _home_relative(Path(str(doc.get("path"))))
                + (" (capped at 32 KB)" if doc.get("state") == "truncated" else "")
                for doc in agents_md
            ),
        ))
    elif reported_docs and core:
        rows.append(Category(INSTRUCTIONS_FILE, "context-grey", None, "none read by the last core turn", absent=True))
    failed = [doc for doc in core if doc.get("kind") == "agents_md" and doc.get("state") not in _READ_STATES]
    if failed:
        from . import project_file

        detail = " · ".join(
            f"✗ {_home_relative(Path(str(doc.get('path'))))} ({project_file.refusal_words(str(doc.get('state')))})"
            for doc in failed
        )
        rows.append(Category(f"{INSTRUCTIONS_FILE} not read", "error", None, detail, absent=True))
    rows.extend(_preferences(view.get("context_docs") or ()))
    guide_index = next((doc for doc in core if doc.get("kind") == "guide_index" and doc.get("state") == "used"), None)
    if guide_index is not None:
        count = sum(_in_guide_index(guide) for guide in view.get("guides") or ())
        rows.append(Category(*_GUIDE_INDEX, _estimate(guide_index.get("bytes")), f"{count} guide{'' if count == 1 else 's'}"))
    if index is not None and index.get("state") == "used":
        rows.append(Category("Memory index", "task-done", _estimate(index.get("bytes")), str(index.get("path"))))
    elif memory is not None:
        detail = "not set up" if memory.index_bytes is None else "not read by the last turn"
        rows.append(Category("Memory index", "task-done", None, detail, absent=True))
    documents = view.get("context_documents")
    grouped: dict[tuple[str, str], list[Mapping]] = {}
    for document in documents or ():
        grouped.setdefault(_family(str(document.get("kind"))), []).append(document)
    for name, style, _ in _FAMILIES:
        if name != "Skills" and not feature_available(Feature.MEMORY):
            continue
        entries = grouped.get((name, style), [])
        if documents is None:
            detail = _UNREPORTED
        elif entries:
            detail = ", ".join(str(doc.get("id", "")).removeprefix("skill-") for doc in entries)
        else:
            detail = "none in context"
        tokens = _sum_estimates(entries)
        rows.append(Category(name, style, tokens, detail, absent=not entries))
    if research := grouped.get(_RESEARCH):
        tokens = _sum_estimates(research)
        rows.append(Category(_RESEARCH[0], _RESEARCH[1], tokens, f"{len(research)} notes"))
    rows.append(_checkpoint(view.get("checkpoint")))
    return tuple(rows)


def _checkpoint(checkpoint: Mapping | None) -> Category:
    """The latest context checkpoint, which every core turn carries inline."""
    if checkpoint is None:
        return Category("Checkpoint", "brand", None, "none · /compact records one", absent=True)
    summary = " ".join(str(checkpoint["summary"]).split())
    detail = f"{checkpoint['id']} · through #{checkpoint['through']} · {summary}"
    return Category("Checkpoint", "brand", _estimate(len(summary.encode())), detail)


def _memory(workspace: Path | None) -> MemoryView | None:
    if not feature_available(Feature.MEMORY):
        return None
    from .memory.index import INDEX_FILE, store_names
    from .memory.paths import memory_home

    home = memory_home(workspace)
    index = home.root / INDEX_FILE
    size = index.stat().st_size if index.is_file() else None
    return MemoryView(
        _home_relative(index), size, tuple(str(name) for name in store_names(home)), _project_memory_rows(workspace)
    )


def _project_memory_rows(workspace: Path | None) -> tuple[str, ...]:
    if workspace is None:
        return ()
    from .memory_command import MemoryCommandError, MemoryStores, run_memory_command
    from .session import project_id_for

    try:
        stores = replace(MemoryStores.from_home(), workspace=workspace)
        return run_memory_command("", project_id=project_id_for(workspace), client=None, stores=stores).rows
    except MemoryCommandError as error:
        return (str(error),)


def discover_instruction_files(workspace: Path | None) -> list[Path]:
    """All AGENTS.md files from `workspace` up through ancestors (stopping at `$HOME`), nearest first."""
    if workspace is None:
        return []
    home = Path.home()
    ceiling = home.parent if workspace.is_relative_to(home) else None
    found: list[Path] = []
    for folder in (workspace, *workspace.parents):
        if ceiling is not None and folder == ceiling:
            break
        candidate = folder / INSTRUCTIONS_FILE
        if candidate.is_file():
            found.append(candidate)
    return found


def instruction_files(workspace: Path | None) -> list[Path]:
    """Nearest AGENTS.md files up to `_INSTRUCTION_FILES_MAX` display rows."""
    return discover_instruction_files(workspace)[:_INSTRUCTION_FILES_MAX]


def _instruction_file(
    path: Path,
    *,
    workspace: Path | None = None,
    loaded: bool = False,
    error: str | None = None,
    doc_state: str | None = None,
    loads_agents_md: bool = False,
    core_turn_recorded: bool = False,
) -> InstructionFile:
    from . import project_file
    from .context_transparency import workspace_relative_path

    home_path = _home_relative(path)
    ws_path = workspace_relative_path(path, workspace)
    scope = "ancestor"
    if workspace is not None:
        try:
            path.resolve().relative_to(workspace.resolve())
            scope = "workspace"
        except (ValueError, OSError):
            scope = "ancestor"
    try:
        head = project_file.read_head(path.parent, path.name, limit=LIMITS.context_config_bytes)
    except project_file.ProjectFileRefused as refused:
        head, error = None, error or refused.code
    if head is None:
        err = error or project_file.ProjectFileRefusal.CHANGED
        return InstructionFile(
            home_path,
            0,
            0,
            loaded,
            err,
            sha256=None,
            workspace_path=ws_path,
            scope=scope,
            status=err,
        )
    body = head.data
    lines = body.count(b"\n") + (bool(body) and not body.endswith(b"\n"))
    digest = hashlib.sha256(body).hexdigest() if head.whole else None
    if error is not None:
        status = error
    elif doc_state == "truncated":
        status = "truncated"
    elif loaded:
        status = "loaded"
    elif core_turn_recorded:
        status = "not_loaded"
    elif loads_agents_md:
        status = "pending_first_turn"
    else:
        status = "not_loaded_by_runtime"
    return InstructionFile(
        home_path,
        lines,
        head.size,
        loaded,
        error,
        sha256=digest,
        workspace_path=ws_path,
        scope=scope,
        status=status,
    )


def _core_agents_md(view: Mapping) -> dict[str, str]:
    """The latest core turn's AGENTS.md rows, home-relative path (raw and resolved) to recorded state."""
    recorded: dict[str, str] = {}
    for doc in view.get("context_docs") or ():
        if doc.get("role") != "core" or doc.get("kind") != "agents_md":
            continue
        raw_path = Path(str(doc.get("path")))
        state = str(doc.get("state"))
        recorded[_home_relative(raw_path)] = state
        try:
            recorded[_home_relative(raw_path.resolve())] = state
        except OSError:
            pass
    return recorded


def _recorded_state(recorded: Mapping[str, str], path: Path) -> str | None:
    state = recorded.get(_home_relative(path))
    if state is not None:
        return state
    try:
        return recorded.get(_home_relative(path.resolve()))
    except OSError:
        return None


def gather(
    run: str, view: Mapping, workspace: Path | None, core_model: str, *, state: Path | None = None
) -> ContextModel:
    """Everything `/context` shows, read freshly from disk and the owner view when invoked.

    `state` is the runtime's state folder, which holds the person's own role settings.
    """
    # Honor the module's lazy exports, including injected readers.
    readers = sys.modules[__name__]
    workspace_toml, _, _ = readers.read_workspace_toml(workspace)
    memory_status = readers.gather_memory_transparency(workspace, view)
    memory = _memory(workspace) if memory_status.enabled else None
    docs_by_role: dict[str, list[Mapping]] = {}
    for doc in view.get("context_docs") or ():
        docs_by_role.setdefault(str(doc.get("role")), []).append(doc)
    settings = view.get("side_agents")
    names = [agent["name"] for agent in settings or ()]
    names += [role for role in docs_by_role if role not in ("core", "subagent", *names)]
    by_name = {agent["name"]: agent for agent in settings or ()}
    pinned = tuple(
        str(doc.get("id", "")).removeprefix("skill-")
        for doc in view.get("context_documents") or ()
        if doc.get("kind") == "skill.pin"
    )
    usage = view.get("context_usage") or {}
    context_docs_reported = "context_docs" in view
    recorded = _core_agents_md(view)
    loads_agents = bool(recorded) or context_docs_reported
    core_turn_recorded = bool(docs_by_role.get("core"))
    discovered = discover_instruction_files(workspace)
    visible = discovered[:_INSTRUCTION_FILES_MAX]
    rows = []
    for path in visible:
        doc_state = _recorded_state(recorded, path)
        rows.append(
            _instruction_file(
                path,
                workspace=workspace,
                loaded=doc_state in _READ_STATES,
                error=None if doc_state is None or doc_state in _READ_STATES else doc_state,
                doc_state=doc_state,
                loads_agents_md=loads_agents,
                core_turn_recorded=core_turn_recorded,
            )
        )
    history = changes(state, run, {path: row.sha256 for path, row in zip(visible, rows, strict=True)})
    rows = [replace(row, change=history[path]) for path, row in zip(visible, rows, strict=True)]
    available_bundled = readers.skills.available_skills()
    operator_bundled = readers.skills.operator_guides()
    skill_sources = readers.discover_skill_sources(
        workspace,
        pinned=pinned,
        guides_view=view.get("guides"),
        available_bundled=available_bundled,
        operator_bundled=operator_bundled,
    )
    mcp_servers = readers.gather_mcp_servers(workspace, workspace_toml=workspace_toml)
    safe_core_model = readers.redact_text(str(core_model))
    roles = readers.gather_roles_summary(workspace, view, safe_core_model, readers.read_role_settings(state))
    if safe_core_model == "unconfigured" and roles.roles and roles.roles[0].binding != "unconfigured":
        safe_core_model = roles.roles[0].binding
    effective_available = tuple(dict.fromkeys((*(s.name for s in skill_sources), *available_bundled)))
    effective_operator = tuple(
        dict.fromkeys((*(s.name for s in skill_sources if s.operator_only), *operator_bundled))
    )
    reserved = usage.get("reserved_context_bytes")
    return ContextModel(
        run=run,
        cursor=view["cursor"],
        core_model=safe_core_model,
        report=usage.get("last_report"),
        categories=_categories(view, memory),
        side_reported=settings is not None or context_docs_reported,
        side_agents=tuple(
            SideAgentView(name, by_name.get(name), tuple(docs_by_role.get(name, ()))) for name in names
        ),
        skills_available=effective_available,
        skills_pinned=pinned,
        memory=memory,
        instruction_files=tuple(rows),
        subagents=_subagents(view, docs_by_role.get("subagent", ())),
        plugins=_plugins(view, pinned),
        loads_agents_md=loads_agents,
        skills_operator=effective_operator,
        instruction_files_total=len(discovered),
        core_turn_recorded=core_turn_recorded,
        workspace=_home_relative(workspace) if workspace is not None else None,
        reserved_context_bytes=reserved if type(reserved) is int and reserved >= 0 else None,
        skill_sources=skill_sources,
        memory_status=memory_status,
        mcp_servers=mcp_servers,
        roles=roles,
    )


@dataclass(frozen=True, slots=True)
class SubagentsView:
    """Core's delegation limits, the doc a subagent reads, and this run's subagents."""

    policy: Mapping | None
    docs: tuple[Mapping, ...]
    opened: int
    open_now: int


@dataclass(frozen=True, slots=True)
class PluginView:
    """A bundled plugin or runtime integration and the usage guidance an agent can get for it."""

    name: str
    # The owner view's `plugins[].state` (`ready`, `environment_missing`, `off`,
    # `edition_unavailable`, `not_enableable`), or `runtime` / `none` for an integration.
    state: str
    summary: str
    guide_bytes: int | None = None
    pinned: bool = False
    # `read_guide` delivered one of the pack's guides to a turn of this run.
    read: bool = False
    # The pack's own guide is written for the owner: never in core's index, never read by core.
    operator_only: bool = False
    # `standard`, `experimental`, `downloaded`, or `integration`.
    tier: str = "standard"


# Integrations that are not bundled plugins, and what an agent can learn about each.
_INTEGRATIONS = (
    ("temper", "runtime", "agent runtime · roles, limits, permissions, tool grants from [temper] in synth-code.toml"),
    ("gepa-ai", "none", "Glyph optimizer panels · approval unreported"),
)


def _subagents(view: Mapping, docs: Sequence[Mapping]) -> SubagentsView | None:
    if "subagents" not in view and "nodes" not in view:
        return None
    nodes = [node for node in view.get("nodes") or () if node.get("class") == "subagent"]
    return SubagentsView(
        policy=view.get("subagents"),
        docs=tuple(docs),
        opened=len(nodes),
        open_now=sum(node.get("state") == "open" for node in nodes),
    )


def _in_guide_index(guide: Mapping) -> bool:
    """Whether core's guide index lists `guide`: an agent guide. A runtime that reports no
    `audience` predates it and listed every guide; a reported `null` is undeclared (operator-only)."""
    return "audience" not in guide or guide.get("audience") == "agent"


def _plugins(view: Mapping, pinned: Sequence[str]) -> tuple[PluginView, ...]:
    """Bundled packs from the owner view's `plugins` and `guides`: the runtime's own state and catalog."""
    from . import downloaded_packs
    from .context_transparency import plugin_tier
    from .extension_downloads import DownloadRefused

    try:
        downloaded = frozenset(downloaded_packs.installed())
    except (DownloadRefused, OSError):
        downloaded = frozenset()
    if "plugins" not in view:
        integrations = tuple(
            PluginView(name, state, summary, tier=plugin_tier(name, None, downloaded=downloaded))
            for name, state, summary in _INTEGRATIONS
        )
        return (PluginView("plugins", "none", _UNREPORTED, tier="integration"), *integrations)
    # A runtime-reported pack replaces its fallback row.
    reported = {str(plugin.get("name")) for plugin in view.get("plugins") or ()}
    integrations = tuple(
        PluginView(name, state, summary, tier=plugin_tier(name, None, downloaded=downloaded))
        for name, state, summary in _INTEGRATIONS
        if name not in reported
    )
    guides = {str(guide.get("name")): guide for guide in view.get("guides") or ()}
    rows = []
    for plugin in view.get("plugins") or ():
        name = str(plugin.get("name"))
        own = guides.get(str(plugin.get("guide")))
        shipped = [guides[guide] for guide in plugin.get("guides") or () if guide in guides]
        summary = str(own.get("description", "")) if own else "no agent guide"
        rows.append(PluginView(
            name,
            str(plugin.get("state")),
            summary,
            own.get("bytes") if own else None,
            name in pinned,
            any(guide.get("read") is True for guide in shipped if _in_guide_index(guide)),
            own is not None and not _in_guide_index(own),
            plugin_tier(name, plugin, downloaded=downloaded),
        ))
    return (*rows, *integrations)


# Rendering ------------------------------------------------------------------------------

_GRID_SIDE = 10
_CELL = 2  # a glyph and a space
_GRID_CELLS = _GRID_SIDE * _CELL
_GUTTER = 3
# Below this pane width the legend stacks under the grid instead of beside it.
_SIDE_BY_SIDE_MIN = _GRID_CELLS + _GUTTER + 34
_FREE = "⛶"
_BRANCH, _LAST, _STEM = "├ ", "└ ", "│ "


def _heading(text: str, detail: str = "") -> Line:
    return (Segment(text, bold=True), *((Segment(" · " + detail, "muted"),) if detail else ()))


def _word_wrap(text: str, width: int) -> list[str]:
    """Greedy word wrap by terminal cells; a word wider than the line breaks by cells."""
    lines: list[str] = []
    line = ""
    for word in text.split(" "):
        candidate = f"{line} {word}" if line else word
        if cell_width(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
        pieces = wrap_cells(word, width) or [""]
        lines.extend(pieces[:-1])
        line = pieces[-1]
    return [*lines, line]


def _wrapped(prefix: Sequence[Segment], text: str, style: str, width: int, *, hang: str = "") -> list[Line]:
    """``prefix`` then ``text`` word-wrapped; continuation lines start with ``hang`` and align."""
    indent = sum(cell_width(segment.text) for segment in prefix)
    lines = _word_wrap(text, max(8, width - indent))
    pad = hang + " " * max(0, indent - cell_width(hang))
    return [(*prefix, Segment(lines[0], style)), *((Segment(pad, "muted"), Segment(line, style)) for line in lines[1:])]


def total_tokens(model: ContextModel) -> int | None:
    total = model.report.get("input_tokens") if model.report else None
    return total if type(total) is int and total > 0 else None


def slices(model: ContextModel) -> list[tuple[str, str, int]]:
    """(label, style, tokens) for every non-empty slice, conversation last."""
    parts = [(c.label, c.style, c.tokens) for c in model.categories if c.tokens]
    total = total_tokens(model)
    known = sum(tokens for _, _, tokens in parts)
    if total is not None and total > known:
        parts.append((*_CONVERSATION, total - known))
    return parts


def _grid(model: ContextModel) -> list[Line]:
    """10×10 cells: the last core request split by category (largest remainder rounding)."""
    cells = _GRID_SIDE * _GRID_SIDE
    total = total_tokens(model)
    styles: list[str] = []
    if total is not None:
        parts = slices(model)
        exact = [cells * tokens / max(total, sum(t for _, _, t in parts)) for _, _, tokens in parts]
        counts = [max(1, int(share)) if share > 0 else 0 for share in exact]
        while sum(counts) > cells:
            counts[counts.index(max(counts))] -= 1
        order = sorted(range(len(exact)), key=lambda index: exact[index] - int(exact[index]), reverse=True)
        for index in order:
            if sum(counts) >= cells:
                break
            counts[index] += 1
        for (_, style, _), count in zip(parts, counts, strict=True):
            styles.extend([style] * count)
    if total is None:
        # Nothing to split yet: one row of free cells, not ten.
        return [tuple(Segment(_FREE + " ", "muted") for _ in range(_GRID_SIDE))]
    glyphs = [(CATEGORY_MARK, style) for style in styles] + [(_FREE, "muted")] * (cells - len(styles))
    return [
        tuple(Segment(glyph + " ", style) for glyph, style in glyphs[row * _GRID_SIDE : (row + 1) * _GRID_SIDE])
        for row in range(_GRID_SIDE)
    ]


def _percent(tokens: int, total: int | None) -> str:
    if not total:
        return ""
    share = 100 * tokens / total
    return f" ({share:.1f}%)" if share < 1 else f" ({share:.0f}%)"


def _legend(model: ContextModel) -> list[Line]:
    total = total_tokens(model)
    # Doc sizes are estimates: together they can exceed what the provider counted.
    whole = max(total or 0, sum(tokens for _, _, tokens in slices(model)))
    report = model.report or {}
    lines: list[Line] = [
        (Segment(model.core_model, bold=True),),
        (Segment(model.run, "muted"),),
    ]
    if total is None:
        lines.append((Segment("No core request yet", "muted"),))
    else:
        tail = [f"{report[key]:,} {name}" for key, name in (("cached_tokens", "cached"), ("output_tokens", "out"))
                if type(report.get(key)) is int]
        lines.append((Segment(f"{total:,} tokens"), Segment(" in the last request", "muted")))
        if tail:
            lines.append((Segment(" · ".join(tail), "muted"),))
    lines.extend([(), (Segment("Estimated tokens by category", "muted"),)])
    for label, style, tokens in slices(model):
        lines.append((
            Segment(CATEGORY_MARK + " ", style),
            Segment(label + ": "),
            Segment(_tokens(tokens) + _percent(tokens, whole), "muted"),
        ))
    for category in model.categories:
        if category.absent:
            lines.append((Segment(_FREE + " ", "muted"), Segment(f"{category.label}: {_absence(category)}", "muted")))
    return lines


def _absence(category: Category) -> str:
    """Why a category has no tokens, in a word or two."""
    if category.detail == _UNREPORTED:
        return "not reported"
    if category.detail.startswith("not set up"):
        return "not set up"
    return "none"


def _overview(model: ContextModel, width: int) -> list[Line]:
    grid, legend = _grid(model), _legend(model)
    if width < _SIDE_BY_SIDE_MIN:
        return [*grid, (), *legend]
    gap = Segment(" " * _GUTTER)
    blank = Segment(" " * _GRID_CELLS)
    rows = max(len(grid), len(legend))
    return [
        (*(grid[row] if row < len(grid) else (blank,)), gap, *(legend[row] if row < len(legend) else ()))
        for row in range(rows)
    ]


def _tree(items: Sequence[tuple[Sequence[Segment], str, str]], width: int) -> list[Line]:
    """One branch per item: its lead segments, then word-wrapped detail text in ``style``."""
    lines: list[Line] = []
    for index, (lead, detail, style) in enumerate(items):
        last = index == len(items) - 1
        prefix = (Segment("  " + (_LAST if last else _BRANCH), "muted"), *lead)
        lines.extend(_wrapped(prefix, detail, style, width, hang="  " + ("  " if last else _STEM)))
    return lines


def _core_lines(model: ContextModel, width: int) -> list[Line]:
    items = [
        ((Segment(CATEGORY_MARK + " ", "muted" if c.absent else c.style), Segment(c.label + "  ", bold=not c.absent)),
         c.detail, "muted")
        for c in model.categories
    ]
    return [_heading("Core context", "what the next core turn reads"), *_tree(items, width)]


def _agent_docs(agent: SideAgentView) -> str:
    docs = []
    for doc in agent.docs:
        if doc.get("state") != "used":
            from . import project_file

            named = "playbook" if doc.get("kind") == "playbook" else _instructions(doc.get("path"), doc.get("origin"))
            docs.append(f"{named} not read ({project_file.refusal_words(str(doc.get('state')))})")
        elif doc.get("kind") == "playbook":
            revision = doc.get("revision")
            named = f"playbook r{revision}" if type(revision) is int else "playbook"
            docs.append(f"{named} {_tokens(_estimate(doc.get('bytes')))}")
        else:
            docs.append(f"{_instructions(doc.get('path'), doc.get('origin'))} {_tokens(_estimate(doc.get('bytes')))}")
    return "read " + " · ".join(docs) if docs else "no turn yet"


# The settings of a side agent as the rows above them say them.
_SETTING_WORDS = {"budget_share": "budget", "enabled": "on or off", "heartbeat": "schedule", "signals": "wakes"}


def _side_lines(model: ContextModel, width: int) -> list[Line]:
    if not model.side_reported:
        return [_heading("Side agents"), (Segment("  " + _UNREPORTED, "muted"),)]
    if not model.side_agents:
        return []
    items = []
    planned: set[str] = set()
    name_cells = _name_cells(agent.name for agent in model.side_agents)
    for agent in model.side_agents:
        settings = agent.settings or {}
        off = settings.get("enabled") is False
        parts = [str(settings["effort"]) + " effort"] if settings.get("effort") else []
        if settings.get("heartbeat"):
            parts.append(f"every {settings['heartbeat']}")
        if signals := settings.get("signals"):
            parts.append("wakes on " + ", ".join(event_words(signal.replace(":", " ")) for signal in signals))
        planned.update(settings.get("planned") or ())
        lead = (Segment(agent.name.ljust(name_cells), "muted" if off else "side", bold=not off),)
        items.append((lead, " · ".join(parts) or "shipped defaults", ""))
        items.append(((Segment(" " * name_cells),), _agent_docs(agent), "muted"))
    lines = [_heading("Side agents", f"{len(model.side_agents)} configured"), *_side_tree(items, width)]
    if planned:
        note = "Not in effect yet · " + ", ".join(sorted(_SETTING_WORDS.get(name) or code_words(name) for name in planned))
        lines.extend(_wrapped((Segment("  "),), note, "muted", width))
    return lines


def _side_tree(items: list, width: int) -> list[Line]:
    """Agents as branches; each agent's docs line hangs under its settings line."""
    lines: list[Line] = []
    agents = len(items) // 2
    for index in range(agents):
        last = index == agents - 1
        (lead, settings, style), (pad, docs, docs_style) = items[2 * index], items[2 * index + 1]
        stem = "  " + ("  " if last else _STEM)
        lines.extend(_wrapped((Segment("  " + (_LAST if last else _BRANCH), "muted"), *lead), settings, style,
                              width, hang=stem))
        lines.extend(_wrapped((Segment(stem, "muted"), *pad), docs, docs_style, width, hang=stem))
    return lines


def _subagent_lines(model: ContextModel, width: int) -> list[Line]:
    view = model.subagents
    if view is None:
        return [_heading("Subagents"), (Segment("  " + _UNREPORTED, "muted"),)]
    items = []
    if (policy := view.policy) is not None:
        limits = [f"{policy.get('max_concurrent')} at once"]
        if policy.get("max_per_run") is not None:
            limits.append(f"{policy['max_per_run']} per run")
        if policy.get("max_turns") is not None:
            limits.append(f"{policy['max_turns']} turns each")
        limits.append("nested off" if not policy.get("nested_concurrent") else f"{policy['nested_concurrent']} nested")
        items.append(((Segment("limits  ", bold=True),), " · ".join(limits), ""))
    used = [doc for doc in view.docs if doc.get("state") == "used"]
    if used:
        reads = " · ".join(f"{_instructions(doc.get('path'), doc.get('origin'))} {_tokens(_estimate(doc.get('bytes')))}" for doc in used)
    else:
        reads = "no subagent turn yet"
    items.append(((Segment("reads   ", bold=True),), reads, "muted"))
    run = f"{view.opened} delegated · {view.open_now} open" if view.opened else "none delegated yet"
    items.append(((Segment("run     ", bold=True),), run, "muted"))
    guide = "subagent-delegation" in model.skills_pinned
    detail = "pinned" if guide else "not pinned"
    items.append(((Segment("guide   ", bold=True),), detail, "approval" if guide else "muted"))
    return [_heading("Subagents"), *_tree(items, width)]


_PLUGIN_MARKS = {
    "ready": ("●", "task-running"),
    "owner_approved": ("●", "task-running"),
    "environment_missing": ("◐", "error"),
    "off": ("○", "muted"),
    "edition_unavailable": ("·", "muted"),
    "not_enableable": ("◇", ""),
    "runtime": ("◆", "brand"),
    "none": ("·", "muted"),
}
_PLUGIN_STATES = {
    "ready": "on",
    "owner_approved": "on · owner approved",
    "environment_missing": "on · environment missing",
    "off": "off · needs approval",
    "edition_unavailable": "not in this edition",
    "not_enableable": "bundled",
}


def _role_lines(model: ContextModel, width: int) -> list[Line]:
    summary = model.roles
    if summary is None or not summary.roles:
        return []
    meta_parts = [f"source {summary.profile_source}"]
    if summary.profile_path:
        meta_parts.append(summary.profile_path)
    if summary.temper_config_path:
        meta_parts.append(summary.temper_config_path)
    items = []
    name_cells = _name_cells(role.label for role in summary.roles)
    for role in summary.roles:
        mark = Segment("● ", "task-running") if role.enabled else Segment("○ ", "muted")
        lead = (mark, Segment(role.label.ljust(name_cells), bold=role.enabled))
        parts = [role.binding]
        if role.effort:
            parts.append(f"{role.effort} effort")
        if role.context_doc:
            parts.append(_instructions(role.context_doc, role.context_doc_origin))
        if not role.enabled:
            parts.append("off")
        parts.append(role.source)
        items.append((lead, " · ".join(parts), "muted" if not role.enabled else ""))
    return [_heading("Role profiles", " · ".join(meta_parts)), *_tree(items, width)]


def _mcp_lines(model: ContextModel, width: int) -> list[Line]:
    if not model.mcp_servers:
        return []
    enabled_count = sum(1 for server in model.mcp_servers if server.enabled)
    name_cells = _name_cells(server.name for server in model.mcp_servers)
    items = []
    for server in model.mcp_servers:
        mark = Segment("● ", "task-running") if server.enabled else Segment("○ ", "muted")
        lead = (mark, Segment(server.name.ljust(name_cells), bold=server.enabled))
        if server.enabled:
            state = "enabled" if server.trusted is not False else "enabled in repo · not trusted"
        else:
            state = "off"
        parts = [state]
        if server.roles:
            parts.append("roles " + ", ".join(server.roles))
        if server.transport:
            parts.append(server.transport)
        parts.append(server.source)
        items.append((lead, " · ".join(parts), "muted"))
    subtitle = f"{enabled_count} enabled · {len(model.mcp_servers)} configured"
    return [_heading("MCP servers", subtitle), *_tree(items, width)]


def _memory_lines(model: ContextModel, width: int) -> list[Line]:
    mem = model.memory_status
    if mem is None:
        return []
    items = []
    if not mem.enabled:
        detail = f"off ({mem.opt_in_status}) · scope {mem.workspace_scope}"
        items.append(((Segment("○ ", "muted"), Segment("Status  ", bold=True)), detail, "muted"))
        return [_heading("Memory & research record", "disabled"), *_tree(items, width)]
    status_parts = [mem.opt_in_status, f"scope {mem.workspace_scope}"]
    if mem.index_exists and mem.index_bytes is not None:
        status_parts.append(
            f"index {_kib(mem.index_bytes)} / {_kib(mem.index_budget_bytes)} "
            f"({_tokens(mem.index_estimated_tokens)})"
        )
    else:
        status_parts.append("index not set up")
    items.append(((Segment("✓ ", "task-running"), Segment("Memory  ", bold=True)), " · ".join(status_parts), "muted"))
    rec = mem.research_record
    if rec is not None:
        if rec.error:
            items.append(
                ((Segment("✗ ", "error"), Segment("Research record  ", bold=True)), rec.error, "muted")
            )
        else:
            rec_parts = [
                f"{rec.selected_entries} selected / {rec.active_entries} active",
                f"{rec.omitted_entries} omitted",
                f"{_kib(rec.used_bytes)} / {_kib(rec.budget_bytes)} ({_tokens(rec.estimated_tokens)})",
            ]
            rec_mark = Segment("✓ ", "task-running") if rec.active_entries else Segment("○ ", "muted")
            items.append(((rec_mark, Segment("Research record  ", bold=True)), " · ".join(rec_parts), "muted"))
    return [_heading("Memory & research record", f"scope {mem.workspace_scope}"), *_tree(items, width)]


def _plugin_lines(model: ContextModel, width: int) -> list[Line]:
    if not model.plugins:
        return []
    items = []
    name_cells = _name_cells(plugin.name for plugin in model.plugins)
    for plugin in model.plugins:
        mark, style = _PLUGIN_MARKS.get(plugin.state, ("?", "muted"))
        lead = (Segment(mark + " ", style), Segment(plugin.name.ljust(name_cells), bold=plugin.state != "none"))
        if plugin.guide_bytes is None:
            items.append((lead, plugin.summary, "muted"))
            continue
        # A read guide arrived once as a tool result; a pin (a journal document) reaches a turn cut
        # to 600 characters (`documents::context`); the guide index lists every agent guide. An
        # operator guide reaches no core turn: it is for the owner's /skills read.
        where = f"guide {_kib(plugin.guide_bytes)} " + (
            # A pin made before the guide was marked operator still reaches core turns.
            "pinned, first ~600 characters in context"
            if plugin.pinned
            else "for you, not given to Core" + (" · a skill guide read this run" if plugin.read else "")
            if plugin.operator_only
            else "read this run"
            if plugin.read
            else "in the guide index"
        )
        state = _PLUGIN_STATES.get(plugin.state, plugin.state)
        tier_suffix = " · experimental" if plugin.tier == "experimental" else ""
        items.append((lead, f"{state} · {where} · {plugin.summary}{tier_suffix}", "muted"))
    return [_heading("Plugins"), *_tree(items, width)]


def _format_skill_tag(skill: SkillSourceView) -> str:
    """A skill as one name in a list; the heading above already says shipped ones and who they are for."""
    parts = [skill.scope] if skill.scope != "bundled" else []
    if skill.status not in ("available", "pinned", "operator_only"):
        parts.append(code_words(skill.status))
    return f"{skill.name} ({' · '.join(parts)})" if parts else skill.name


def _skill_lines(model: ContextModel, width: int) -> list[Line]:
    lines = [_heading("Skills")]
    # Plugin guides are listed with their plugin, not again here (unless overridden locally).
    guides = {plugin.name for plugin in model.plugins if plugin.guide_bytes is not None}
    if not model.skill_sources:
        names = [name for name in model.skills_available if name not in guides]
        pinned = [name for name in names if name in model.skills_pinned]
        available = [name for name in names if name not in model.skills_pinned and name not in model.skills_operator]
        operator = [name for name in names if name in model.skills_operator and name not in model.skills_pinned]
        if pinned:
            lines.append((Segment("  Pinned", "muted"),))
            lines.extend(_tree([((Segment(name, "approval", bold=True),), "", "") for name in pinned], width))
        if available:
            lines.append((Segment("  Available", "muted"),))
            lines.extend(_tree([((), ", ".join(available), "")], width))
        if operator:
            lines.append((Segment("  For you, not given to Core", "muted"),))
            lines.extend(_tree([((), ", ".join(operator), "")], width))
        return lines

    visible = [
        skill
        for skill in model.skill_sources
        if skill.scope != "bundled" or skill.name not in guides
    ]
    pinned_skills = [skill for skill in visible if skill.pinned]
    local_skills = [skill for skill in visible if not skill.pinned and not skill.operator_only and skill.scope != "bundled"]
    bundled_avail = [skill for skill in visible if not skill.pinned and not skill.operator_only and skill.scope == "bundled"]
    operator_skills = [skill for skill in visible if not skill.pinned and skill.operator_only]

    if pinned_skills:
        lines.append((Segment("  Pinned", "muted"),))
        pinned_items = []
        for skill in pinned_skills:
            pinned_items.append(((Segment(skill.name + "  ", "approval", bold=True),), skill.scope, "muted"))
        lines.extend(_tree(pinned_items, width))
    if local_skills:
        lines.append((Segment("  Workspace & user", "muted"),))
        local_items = []
        for skill in local_skills:
            parts = [skill.scope]
            if skill.path:
                parts.append(skill.path)
            if skill.status != "available":
                parts.append(code_words(skill.status))
            local_items.append(((Segment(skill.name + "  ", bold=True),), " · ".join(parts), "muted"))
        lines.extend(_tree(local_items, width))
    if bundled_avail:
        lines.append((Segment("  Available", "muted"),))
        lines.extend(_tree([((), ", ".join(_format_skill_tag(skill) for skill in bundled_avail), "")], width))
    if operator_skills:
        lines.append((Segment("  For you, not given to Core", "muted"),))
        lines.extend(_tree([((), ", ".join(_format_skill_tag(skill) for skill in operator_skills), "")], width))
    return lines


def _file_lines(model: ContextModel, width: int) -> list[Line]:
    items = []
    if (memory := model.memory) is not None:
        found = memory.index_bytes is not None
        mark = Segment("✓ ", "task-running") if found else Segment("○ ", "muted")
        detail = f"{memory.index} · " + (_kib(memory.index_bytes) if found else "not set up")
        items.append(((mark, Segment("MEMORY.md  ", bold=True)), detail, "muted"))
        stores = ", ".join(memory.stores) or "none yet"
        items.append(
            ((Segment("○ ", "muted"), Segment("Memory stores  ", bold=True)),
             f"{stores} · read on demand by the memory tool, not preloaded", "muted")
        )
        for row in memory.project_rows:
            label, _, detail = row.partition(" · ")
            items.append(((Segment("○ ", "muted"), Segment(f"{label}  ", bold=True)), detail, "muted"))
    for file in model.instruction_files:
        display_path = file.workspace_path or file.path
        if file.error is not None:
            from . import project_file

            lead = (Segment("✗ ", "error"), Segment(f"{INSTRUCTIONS_FILE}  ", bold=True), Segment("not read  ", "error"))
            items.append((lead, f"{display_path} · {project_file.refusal_words(file.error)}", "muted"))
            continue
        if file.loaded:
            state = Segment("loaded into core turns  ", "task-running")
            mark = Segment("✓ ", "task-running")
        elif model.core_turn_recorded:
            state, mark = Segment("not loaded  ", "muted"), Segment("○ ", "muted")
        elif model.loads_agents_md:
            state, mark = Segment("read at a run's first core turn  ", "muted"), Segment("○ ", "muted")
        else:
            state, mark = Segment("not loaded by this runtime  ", "error"), Segment("✗ ", "error")
        lead = (mark, Segment(f"{INSTRUCTIONS_FILE}  ", bold=True), state)
        changed = f" · {words.text()}" if (words := CHANGE_WORDS.get(file.change)) else ""
        items.append((lead, f"{display_path}{changed} · {file.lines:,} line{'' if file.lines == 1 else 's'} · {_kib(file.size)}", "muted"))
    total = len(model.instruction_files) if model.instruction_files_total is None else model.instruction_files_total
    hidden = max(0, total - len(model.instruction_files))
    if hidden:
        lead = (Segment("… ", "muted"), Segment(f"{INSTRUCTIONS_FILE}  ", bold=True), Segment("truncated  ", "muted"))
        items.append((lead, f"showing {len(model.instruction_files)} of {total} discovered (+{hidden} more)", "muted"))
    if not model.instruction_files:
        items.append(((Segment("○ ", "muted"),), f"{INSTRUCTIONS_FILE} · none found", "muted"))
    return [_heading("Files"), *_tree(items, width)]


def render(model: ContextModel, width: int) -> list[Line]:
    """The `/context` dock for a pane ``width`` cells wide, top to bottom."""
    width = max(24, width)
    lines: list[Line] = [
        (Segment("Context usage", bold=True), Segment(" · share of the last core request", "muted")),
        *_overview(model, width),
    ]
    for section in (
        _core_lines,
        _role_lines,
        _side_lines,
        _subagent_lines,
        _plugin_lines,
        _mcp_lines,
        _memory_lines,
        _skill_lines,
        _file_lines,
    ):
        if body := section(model, width):
            lines.extend(((), *body))
    return [_clip(line, width) for line in lines]


def to_payload(model: ContextModel) -> dict[str, Any]:
    """Deterministic, strictly redacted JSON-serializable snapshot of effective `/context` sources."""
    from .context_transparency import CONTEXT_TRANSPARENCY_SCHEMA, is_plugin_enabled, redact_text, short_digest

    total_instructions = (
        len(model.instruction_files)
        if model.instruction_files_total is None
        else model.instruction_files_total
    )
    instruction_rows = [
        {
            "path": file.workspace_path or file.path,
            "home_path": file.path,
            "scope": file.scope,
            "status": file.status or ("loaded" if file.loaded else (file.error or "not_loaded")),
            "loaded": file.loaded,
            "lines": file.lines,
            "bytes": file.size,
            "sha256": file.sha256,
            "sha256_short": short_digest(file.sha256),
            "change": file.change.value,
            "error": file.error,
        }
        for file in model.instruction_files
    ]
    skill_items = [skill.to_payload() for skill in model.skill_sources]
    skill_counts = {
        "total": len(model.skill_sources),
        "workspace": sum(1 for s in model.skill_sources if s.scope == "workspace"),
        "user": sum(1 for s in model.skill_sources if s.scope == "user"),
        "bundled": sum(1 for s in model.skill_sources if s.scope == "bundled"),
        "pinned": len(model.skills_pinned),
    }
    plugin_items = [
        {
            "name": plugin.name,
            "tier": plugin.tier,
            "enabled": is_plugin_enabled(plugin.state),
            "state": plugin.state,
            "summary": redact_text(plugin.summary),
            "guide_bytes": plugin.guide_bytes,
            "pinned": plugin.pinned,
            "read": plugin.read,
            "operator_only": plugin.operator_only,
        }
        for plugin in model.plugins
    ]
    report = model.report or {}
    return {
        "schema": CONTEXT_TRANSPARENCY_SCHEMA,
        "run": model.run,
        "cursor": model.cursor,
        "workspace": model.workspace,
        "core_model": redact_text(model.core_model),
        "usage": {
            "input_tokens": report.get("input_tokens"),
            "cached_tokens": report.get("cached_tokens"),
            "output_tokens": report.get("output_tokens"),
            "reserved_context_bytes": model.reserved_context_bytes,
        },
        "instructions": {
            "loads_agents_md": model.loads_agents_md,
            "core_turn_recorded": model.core_turn_recorded,
            "total_discovered": total_instructions,
            "truncated_count": max(0, total_instructions - len(model.instruction_files)),
            "files": instruction_rows,
        },
        "skills": {
            "pinned": list(model.skills_pinned),
            "counts": skill_counts,
            "items": skill_items,
        },
        "memory": None if model.memory_status is None else model.memory_status.to_payload(),
        "plugins": {
            "enabled_count": sum(1 for item in plugin_items if item["enabled"]),
            "available_count": len(plugin_items),
            "experimental_enabled_count": sum(
                1 for item in plugin_items if item["tier"] == "experimental" and item["enabled"]
            ),
            "items": plugin_items,
        },
        "mcp_servers": {
            "enabled_count": sum(1 for server in model.mcp_servers if server.enabled),
            "configured_count": len(model.mcp_servers),
            "items": [server.to_payload() for server in model.mcp_servers],
        },
        "roles": None if model.roles is None else model.roles.to_payload(),
    }


def to_json(model: ContextModel) -> str:
    """Format `to_payload(model)` as deterministic pretty-printed UTF-8 JSON."""
    return json.dumps(to_payload(model), indent=2, sort_keys=True, ensure_ascii=False)


def _clip(line: Line, width: int) -> Line:
    """``line`` cut to ``width`` cells across its segments."""
    clipped, room = [], width
    for segment in line:
        text = fit_cells(segment.text, room)
        if text:
            clipped.append(Segment(text, segment.style, segment.bold))
        room -= cell_width(text)
        if room <= 0:
            break
    return tuple(clipped)


def plain(lines: Sequence[Line]) -> str:
    """The dock as text, for tests and logs."""
    return "\n".join("".join(segment.text for segment in line) for line in lines)
