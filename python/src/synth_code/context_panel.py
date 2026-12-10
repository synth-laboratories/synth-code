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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import skills
from .cells import cell_width, fit_cells, wrap_cells
from .edition import Feature, feature_available

INSTRUCTIONS_FILE = "AGENTS.md"
# AGENTS.md files listed, nearest the workspace first.
_INSTRUCTION_FILES_MAX = 3
CLOSE_HINT = "Esc to close"
# Transcript rows the dock always leaves on screen.
TRANSCRIPT_ROWS_MIN = 4
# Cells in the usage bar at full width.
_BAR_CELLS = 48
# Bytes per token for the doc estimates (marked `~` wherever shown).
_BYTES_PER_TOKEN = 4
_LABEL_CELLS = 14
_TOKEN_CELLS = 7
_NAME_CELLS = 12
_UNREPORTED = "this runtime does not report it · update Synth Code"
_FULL = "⛁"
# Doc states whose body reached the turn; `truncated` is read but capped (AGENTS.md at 32 KiB).
_READ_STATES = ("used", "truncated")


@dataclass(frozen=True, slots=True)
class Segment:
    text: str
    style: str = ""
    bold: bool = False


Line = tuple[Segment, ...]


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


@dataclass(frozen=True, slots=True)
class MemoryView:
    index: str
    index_bytes: int | None
    stores: tuple[str, ...]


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


# Category colours: styles every terminal theme defines (`terminal_layout.styles`).
_FAMILIES = (
    ("Skills", "approval", ("skill.pin",)),
    ("Tanha", "side", ("tanha.constraint", "tanha.standard", "tanha.contract")),
    ("Pressure", "context-pink", ("pressure.correction", "pressure.decision")),
)
_RESEARCH = ("Research notes", "context-teal")
_GUIDE_INDEX = ("Guide index", "task-running")
# The rest of the core request: messages, tool results and inline journal state.
_CONVERSATION = ("Conversation", "context-purple")


def _estimate(size: object) -> int | None:
    return -(-size // _BYTES_PER_TOKEN) if type(size) is int and size >= 0 else None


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


def _categories(view: Mapping, memory: MemoryView | None) -> tuple[Category, ...]:
    reported_docs = "context_docs" in view
    core = [doc for doc in view.get("context_docs") or () if doc.get("role") == "core"]
    role_docs = [doc for doc in core if doc.get("kind") == "role_doc" and doc.get("state") == "used"]
    index = next((doc for doc in core if doc.get("kind") == "memory_index"), None)
    rows = [
        Category(
            "Instructions",
            "code",
            sum(_estimate(doc.get("bytes")) or 0 for doc in role_docs) if role_docs else None,
            " · ".join(f"{doc.get('path')} ({doc.get('origin')})" for doc in role_docs)
            or ("no core turn yet" if reported_docs else _UNREPORTED),
            absent=not role_docs,
        )
    ]
    agents_md = [doc for doc in core if doc.get("kind") == "agents_md" and doc.get("state") in _READ_STATES]
    if agents_md:
        rows.append(Category(
            INSTRUCTIONS_FILE,
            "context-grey",
            sum(_estimate(doc.get("bytes")) or 0 for doc in agents_md),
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
        detail = " · ".join(f"✗ {_home_relative(Path(str(doc.get('path'))))} ({doc.get('state')})" for doc in failed)
        rows.append(Category(f"{INSTRUCTIONS_FILE} not read", "error", None, detail, absent=True))
    guide_index = next((doc for doc in core if doc.get("kind") == "guide_index" and doc.get("state") == "used"), None)
    if guide_index is not None:
        count = sum(_in_guide_index(guide) for guide in view.get("guides") or ())
        rows.append(Category(*_GUIDE_INDEX, _estimate(guide_index.get("bytes")), f"{count} guides · read_guide NAME"))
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
        tokens = sum(_estimate(doc.get("bytes")) or 0 for doc in entries) if entries else None
        rows.append(Category(name, style, tokens, detail, absent=not entries))
    if research := grouped.get(_RESEARCH):
        tokens = sum(_estimate(doc.get("bytes")) or 0 for doc in research)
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
    return MemoryView(_home_relative(index), size, tuple(str(name) for name in store_names(home)))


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


def _instruction_file(path: Path, *, loaded: bool = False, error: str | None = None) -> InstructionFile:
    try:
        body = path.read_bytes()
    except OSError:
        return InstructionFile(_home_relative(path), 0, 0, loaded, error or "agents_md_unreadable")
    lines = body.count(b"\n") + (bool(body) and not body.endswith(b"\n"))
    return InstructionFile(_home_relative(path), lines, len(body), loaded, error)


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


def gather(run: str, view: Mapping, workspace: Path | None, core_model: str) -> ContextModel:
    """Everything `/context` shows, read once when the command runs."""
    memory = _memory(workspace)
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
    discovered = discover_instruction_files(workspace)
    visible = discovered[:_INSTRUCTION_FILES_MAX]
    rows = []
    for path in visible:
        doc_state = _recorded_state(recorded, path)
        rows.append(
            _instruction_file(
                path,
                loaded=doc_state in _READ_STATES,
                error=None if doc_state is None or doc_state in _READ_STATES else doc_state,
            )
        )
    core_turn_recorded = bool(docs_by_role.get("core"))
    return ContextModel(
        run=run,
        cursor=view["cursor"],
        core_model=core_model,
        report=usage.get("last_report"),
        categories=_categories(view, memory),
        side_reported=settings is not None or context_docs_reported,
        side_agents=tuple(
            SideAgentView(name, by_name.get(name), tuple(docs_by_role.get(name, ()))) for name in names
        ),
        skills_available=skills.available_skills(),
        skills_pinned=pinned,
        memory=memory,
        instruction_files=tuple(rows),
        subagents=_subagents(view, docs_by_role.get("subagent", ())),
        plugins=_plugins(view, pinned),
        loads_agents_md=bool(recorded) or context_docs_reported,
        skills_operator=skills.operator_guides(),
        instruction_files_total=len(discovered),
        core_turn_recorded=core_turn_recorded,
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


# Integrations that are not bundled plugins, and what an agent can learn about each.
_INTEGRATIONS = (
    ("temper", "runtime", "agent runtime · roles, limits, permissions, tool grants from [temper] in synth-code.toml"),
    ("gepa-ai", "none", "built-in beta plugin · runs show in Glyph optimizer panels"),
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
    if "plugins" not in view:
        integrations = tuple(PluginView(name, state, summary) for name, state, summary in _INTEGRATIONS)
        return (PluginView("plugins", "none", _UNREPORTED), *integrations)
    # A bundled pack the runtime reports (gepa-ai on beta) replaces its integration row.
    reported = {str(plugin.get("name")) for plugin in view.get("plugins") or ()}
    integrations = tuple(
        PluginView(name, state, summary) for name, state, summary in _INTEGRATIONS if name not in reported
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


def _total(model: ContextModel) -> int | None:
    total = model.report.get("input_tokens") if model.report else None
    return total if type(total) is int and total > 0 else None


def _slices(model: ContextModel) -> list[tuple[str, str, int]]:
    """(label, style, tokens) for every non-empty slice, conversation last."""
    slices = [(c.label, c.style, c.tokens) for c in model.categories if c.tokens]
    total = _total(model)
    known = sum(tokens for _, _, tokens in slices)
    if total is not None and total > known:
        slices.append((*_CONVERSATION, total - known))
    return slices


def _grid(model: ContextModel) -> list[Line]:
    """10×10 cells: the last core request split by category (largest remainder rounding)."""
    cells = _GRID_SIDE * _GRID_SIDE
    total = _total(model)
    styles: list[str] = []
    if total is not None:
        slices = _slices(model)
        exact = [cells * tokens / max(total, sum(t for _, _, t in slices)) for _, _, tokens in slices]
        counts = [max(1, int(share)) if share > 0 else 0 for share in exact]
        while sum(counts) > cells:
            counts[counts.index(max(counts))] -= 1
        order = sorted(range(len(exact)), key=lambda index: exact[index] - int(exact[index]), reverse=True)
        for index in order:
            if sum(counts) >= cells:
                break
            counts[index] += 1
        for (_, style, _), count in zip(slices, counts, strict=True):
            styles.extend([style] * count)
    if total is None:
        # Nothing to split yet: one row of free cells, not ten.
        return [tuple(Segment(_FREE + " ", "muted") for _ in range(_GRID_SIDE))]
    glyphs = [(_FULL, style) for style in styles] + [(_FREE, "muted")] * (cells - len(styles))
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
    total = _total(model)
    report = model.report or {}
    lines: list[Line] = [
        (Segment(model.core_model, bold=True),),
        (Segment(f"{model.run} · journal #{model.cursor}", "muted"),),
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
    for label, style, tokens in _slices(model):
        lines.append((
            Segment(_FULL + " ", style),
            Segment(label + ": "),
            Segment(_tokens(tokens) + _percent(tokens, total), "muted"),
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
        ((Segment(_FULL + " ", "muted" if c.absent else c.style), Segment(c.label + "  ", bold=not c.absent)),
         c.detail, "muted")
        for c in model.categories
    ]
    return [_heading("Core context", "what the next core turn reads"), *_tree(items, width)]


def _agent_docs(agent: SideAgentView) -> str:
    docs = []
    for doc in agent.docs:
        if doc.get("state") != "used":
            docs.append(f"{doc.get('path')} not read ({doc.get('state')})")
        elif doc.get("kind") == "playbook":
            revision = doc.get("revision")
            named = f"playbook r{revision}" if type(revision) is int else "playbook"
            docs.append(f"{named} {_tokens(_estimate(doc.get('bytes')))}")
        else:
            docs.append(f"{doc.get('path')} {_tokens(_estimate(doc.get('bytes')))}")
    if docs:
        return "read " + " · ".join(docs)
    settings = agent.settings or {}
    configured = [doc for doc in (settings.get("context_doc"), settings.get("playbook")) if doc]
    return " · ".join([*configured, "no turn yet"])


def _side_lines(model: ContextModel, width: int) -> list[Line]:
    if not model.side_reported:
        return [_heading("Side agents"), (Segment("  " + _UNREPORTED, "muted"),)]
    if not model.side_agents:
        return []
    items = []
    planned: set[str] = set()
    for agent in model.side_agents:
        settings = agent.settings or {}
        off = settings.get("enabled") is False
        parts = [str(settings["effort"]) + " effort"] if settings.get("effort") else []
        if settings.get("heartbeat"):
            parts.append(f"every {settings['heartbeat']}")
        if signals := settings.get("signals"):
            parts.append("wakes on " + ", ".join(signals))
        planned.update(settings.get("planned") or ())
        lead = (Segment(agent.name.ljust(_NAME_CELLS), "muted" if off else "side", bold=not off),)
        items.append((lead, " · ".join(parts) or "shipped defaults", ""))
        items.append(((Segment(" " * _NAME_CELLS),), _agent_docs(agent), "muted"))
    lines = [_heading("Side agents", f"{len(model.side_agents)} configured · F2 to view"), *_side_tree(items, width)]
    if planned:
        note = ", ".join(sorted(planned)) + " are configured but not enforced yet"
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
        reads = " · ".join(f"{doc.get('path')} {_tokens(_estimate(doc.get('bytes')))}" for doc in used)
    else:
        configured = (view.policy or {}).get("context_doc")
        reads = f"{configured} · no subagent turn yet" if configured else "no subagent turn yet"
    items.append(((Segment("reads   ", bold=True),), reads, "muted"))
    run = f"{view.opened} delegated · {view.open_now} open" if view.opened else "none delegated yet"
    items.append(((Segment("run     ", bold=True),), run, "muted"))
    guide = "subagent-delegation" in model.skills_pinned
    detail = "pinned" if guide else "/skills pin subagent-delegation to add the guide"
    items.append(((Segment("guide   ", bold=True),), detail, "approval" if guide else "muted"))
    return [_heading("Subagents", "core delegates with delegate_subagents"), *_tree(items, width)]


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


def _plugin_lines(model: ContextModel, width: int) -> list[Line]:
    if not model.plugins:
        return []
    items = []
    for plugin in model.plugins:
        mark, style = _PLUGIN_MARKS.get(plugin.state, ("?", "muted"))
        lead = (Segment(mark + " ", style), Segment(plugin.name.ljust(_NAME_CELLS), bold=plugin.state != "none"))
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
            else "operator-only, not given to core" + (" · a skill guide read this run" if plugin.read else "")
            if plugin.operator_only
            else "read this run"
            if plugin.read
            else "in the guide index"
        )
        state = _PLUGIN_STATES.get(plugin.state, plugin.state)
        items.append((lead, f"{state} · {where} · {plugin.summary}", "muted"))
    return [_heading("Plugins", "core reads a guide in full with read_guide NAME"), *_tree(items, width)]


def _skill_lines(model: ContextModel, width: int) -> list[Line]:
    lines = [_heading("Skills", "/skills pin NAME")]
    # Plugin guides are listed with their plugin, not again here.
    guides = {plugin.name for plugin in model.plugins if plugin.guide_bytes is not None}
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
        lines.append((Segment("  Operator-only, not given to core · /skills read NAME", "muted"),))
        lines.extend(_tree([((), ", ".join(operator), "")], width))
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
    for file in model.instruction_files:
        if file.error is not None:
            lead = (Segment("✗ ", "error"), Segment(f"{INSTRUCTIONS_FILE}  ", bold=True), Segment("not read  ", "error"))
            items.append((lead, f"{file.path} · {file.error}", "muted"))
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
        items.append((lead, f"{file.path} · {file.lines:,} lines · {_kib(file.size)}", "muted"))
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
    for section in (_core_lines, _side_lines, _subagent_lines, _plugin_lines, _skill_lines, _file_lines):
        if body := section(model, width):
            lines.extend(((), *body))
    return [_clip(line, width) for line in lines]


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


def fit(lines: Sequence[Line], room: int) -> list[Line]:
    """The dock in at most ``room`` rows; a clipped dock ends with how many rows it hid."""
    if room <= 0 or not lines:
        return []
    shown = list(lines)
    if len(shown) + 1 <= room:
        return [*shown, (Segment(CLOSE_HINT, "muted"),)]
    if room == 1:
        return [shown[0]]
    hidden = len(shown) - (room - 1)
    return [*shown[: room - 1], (Segment(f"+{hidden} more rows · {CLOSE_HINT}", "muted"),)]


def plain(lines: Sequence[Line]) -> str:
    """The dock as text, for tests and logs."""
    return "\n".join("".join(segment.text for segment in line) for line in lines)
