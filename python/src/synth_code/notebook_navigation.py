"""Local owner navigation and idempotent capture (SUB-872, SUB-1018)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import stat
from collections.abc import Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

from . import notebook_chautauqua_cli as chautauqua_cli
from . import notebook_provider_cli as provider_cli
from . import notebook_workflow_cli as workflow_cli
from .limits import LIMITS
from .notebook_commands import DOORS, dispatch_door, local_parsers, parsers
from .notebook_key_folders import folder_in_force
from .notebook_limited import cut_text
from .notebook_links import NotebookLinks
from .notebook_outline import block_metadata, today_title
from .notebook_project import Block, NotebookProject, Page, ProjectError
from .notebook_runtime import ensure_private_dir

__all__ = [
    "SELECTION_COMMANDS",
    "CommandGroup",
    "CommandIntent",
    "ExternalResult",
    "NavigationError",
    "ResearchActionSpec",
    "SelectionCommand",
    "handle",
    "parsers",
    "resolve_command",
    "run_cli",
    "run_slash",
]
_INDEX_COMMANDS = ("ask-index", "index-account", "index-pins", "index-sources")
_KINDS = {"threads", "agents", "experiments", "figures", "lean", "manuscript", "evidence", "files"}


class CommandGroup(StrEnum):
    """Category of a revision-fenced block selection command."""

    CORE = "core"
    RESEARCH = "research"


class CommandIntent(StrEnum):
    """Declared action intent carried across preview and composer handoff."""

    ANSWER = "answer"
    PROPOSE = "propose"


@dataclass(frozen=True, slots=True)
class SelectionCommand:
    """Single authoritative spec for a revision-fenced block selection command."""

    id: str
    title: str
    group: CommandGroup
    intent: CommandIntent
    prompt_template: str = ""
    summary: str = ""

    def __post_init__(self) -> None:
        if not self.id or not self.id.strip() or self.id != self.id.strip():
            raise ValueError("invalid_command_id")
        if not self.title or not self.title.strip():
            raise ValueError("invalid_command_title")
        if not isinstance(self.group, CommandGroup):
            raise TypeError("invalid_command_group")
        if not isinstance(self.intent, CommandIntent):
            raise TypeError("invalid_command_intent")
        if self.group is CommandGroup.RESEARCH and not self.prompt_template.strip():
            raise ValueError("missing_prompt_template")


ResearchActionSpec = SelectionCommand

SELECTION_COMMANDS: tuple[SelectionCommand, ...] = (
    SelectionCommand(
        id="ask",
        title="Ask",
        group=CommandGroup.CORE,
        intent=CommandIntent.ANSWER,
    ),
    SelectionCommand(
        id="fork",
        title="Fork",
        group=CommandGroup.CORE,
        intent=CommandIntent.ANSWER,
    ),
    SelectionCommand(
        id="pin",
        title="Pin",
        group=CommandGroup.CORE,
        intent=CommandIntent.ANSWER,
    ),
    SelectionCommand(
        id="review",
        title="Review",
        group=CommandGroup.CORE,
        intent=CommandIntent.PROPOSE,
    ),
    SelectionCommand(
        id="find_counterexample",
        title="Find counterexample",
        group=CommandGroup.RESEARCH,
        intent=CommandIntent.ANSWER,
        summary="Assumptions, edge cases, failure modes",
        prompt_template=(
            "Probe the selected claim for counterexamples, hidden assumptions, edge cases, "
            "and failure modes. State explicitly what assumptions each counterexample requires "
            "and what remains unverified."
        ),
    ),
    SelectionCommand(
        id="formalize_in_lean",
        title="Formalize in Lean",
        group=CommandGroup.RESEARCH,
        intent=CommandIntent.PROPOSE,
        summary="Scoped Lean 4 declaration sketch",
        prompt_template=(
            "Draft a scoped Lean 4 declaration or theorem sketch linked to the selected claim "
            "and its stated assumptions. List unformalized preconditions and note explicitly "
            "that correspondence stays unverified until type-checked by Lean."
        ),
    ),
    SelectionCommand(
        id="design_experiment",
        title="Design experiment",
        group=CommandGroup.RESEARCH,
        intent=CommandIntent.ANSWER,
        summary="Bounded local experiment plan",
        prompt_template=(
            "Propose a bounded, reproducible local experiment testing the selected block or "
            "question. Specify inputs, matched controls, primary metric, and failure controls "
            "without claiming any run has been executed."
        ),
    ),
    SelectionCommand(
        id="explain_result",
        title="Explain result",
        group=CommandGroup.RESEARCH,
        intent=CommandIntent.ANSWER,
        summary="Finding, stated limits, assumptions",
        prompt_template=(
            "Explain the selected finding, number, or output grounded strictly in the excerpt. "
            "Identify stated assumptions, scope limitations, and what cannot be inferred "
            "without overclaiming."
        ),
    ),
    SelectionCommand(
        id="draft_manuscript_section",
        title="Draft manuscript section",
        group=CommandGroup.RESEARCH,
        intent=CommandIntent.PROPOSE,
        summary="Scoped LaTeX paragraph draft",
        prompt_template=(
            "Draft a concise LaTeX scientific prose paragraph grounded strictly in the selected "
            "block and its current revision. Keep claims scoped to stated evidence and return "
            "draft text for conversation or proposal review without writing files directly."
        ),
    ),
)


def _build_command_index(commands: Sequence[SelectionCommand]) -> dict[str, SelectionCommand]:
    index: dict[str, SelectionCommand] = {}
    for spec in commands:
        for key in (spec.id, spec.title):
            if key in index:
                raise RuntimeError(f"duplicate_selection_command:{key}")
            index[key] = spec
    return index


_COMMAND_INDEX = _build_command_index(SELECTION_COMMANDS)


def resolve_command(name_or_id: str) -> SelectionCommand | None:
    """Resolve an exact selection command ID or title without fuzzy coercion."""
    if not isinstance(name_or_id, str):
        return None
    return _COMMAND_INDEX.get(name_or_id)


class NavigationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExternalResult:
    """A resource authorized independently by the caller for this request."""

    project_id: str
    resource_id: str
    revision: str
    kind: str
    title: str
    excerpt: str
    recent: bool = False


def _required(params, key, maximum=1024):
    value = params.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise NavigationError("invalid_" + key)
    return value


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _connect(owner, root):
    owner = owner.absolute()
    root = root.resolve(strict=True)
    if (
        owner.resolve(strict=True) != owner
        or owner.is_relative_to(root)
        or root.is_relative_to(owner)
    ):
        raise NavigationError("invalid_owner_directory")
    info = owner.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise NavigationError("invalid_owner_directory")
    database = owner / "notebook-navigation.sqlite"
    if database.exists() or database.is_symlink():
        info = database.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise NavigationError("invalid_owner_database")
    connection = sqlite3.connect(database, timeout=LIMITS.notebook_database_wait_seconds)
    try:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS captures (
              project_id TEXT, capture_id TEXT, digest TEXT, receipt TEXT,
              PRIMARY KEY (project_id,capture_id)
            );
            CREATE TABLE IF NOT EXISTS navigation (
              project_id TEXT PRIMARY KEY, request TEXT NOT NULL
            );
        """)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def handle(
    project: NotebookProject,
    owner: Path,
    action: str,
    params: dict,
    *,
    resources: Sequence[ExternalResult] = (),
) -> dict:
    """Operate only on the explicitly authorized project, with no compute or network."""
    try:
        current = project.read()
        if params.get("project_id") != current.project_id:
            raise NavigationError("wrong_project")
        if action in {"palette", "search"}:
            return _search(
                current,
                params,
                resources if action == "palette" else (),
                commands=action == "palette",
            )
        if action == "preview":
            return _preview(current, params)
        if action == "open":
            result = _open(project, current, params)
            if result["desktop"] == "requested":
                with closing(_connect(owner, project.root)) as conn, conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO navigation VALUES (?,?)",
                        (current.project_id, _json(result)),
                    )
            return result
        if action in {"capture", "pending_open", "ack_open"}:
            with closing(_connect(owner, project.root)) as conn:
                if action == "capture":
                    return _capture(project, conn, current, params)
                with conn:
                    if action == "ack_open":
                        conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT request FROM navigation WHERE project_id=?", (current.project_id,)
                    ).fetchone()
                    pending = json.loads(row[0]) if row else None
                    if action == "pending_open":
                        if pending and pending["anchor"]["revision"] is None:
                            old = pending["anchor"]
                            target = old["block_id"] or old["page_id"]
                            try:
                                refreshed = _open(
                                    project,
                                    current,
                                    {"target_id": target, "beside": pending["beside"]},
                                )
                            except NavigationError as error:
                                return {
                                    "pending": None,
                                    "error": str(error),
                                    "request_id": pending["request_id"],
                                }
                            pending = {**refreshed, "request_id": pending["request_id"]}
                        return {"pending": pending}
                    if not pending or pending["request_id"] != params.get("request_id"):
                        raise NavigationError("stale_navigation")
                    conn.execute("DELETE FROM navigation WHERE project_id=?", (current.project_id,))
                    return {"acknowledged": True}
        raise NavigationError("unknown_action")
    except NavigationError as error:
        return {"error": str(error)}
    except ProjectError as error:
        return {"error": str(error.code)}
    except (OSError, sqlite3.Error):
        return {"error": "local_state_unavailable"}


def _search(current, params, resources, *, commands):
    query, limit = params.get("query", ""), params.get("limit", 50)
    if not isinstance(query, str) or len(query) > 1024:
        raise NavigationError("invalid_query")
    if type(limit) is not int or not 1 <= limit <= 100 or len(resources) > 1024:
        raise NavigationError("invalid_limit")
    needle = query.casefold().strip()
    index = NotebookLinks(current)
    results = []
    recent_ids = params.get("recent", []) if commands else []
    if (
        not isinstance(recent_ids, list)
        or len(recent_ids) > 16
        or any(not isinstance(key, str) or len(key) > 2048 for key in recent_ids)
    ):
        raise NavigationError("invalid_recents")
    # Recency reorders only items admitted by the current, scoped search.
    order = {key: i for i, key in enumerate(recent_ids)}

    def hit(
        kind,
        title,
        excerpt,
        target_id,
        revision,
        *,
        recent=False,
        anchor=None,
        extra=None,
    ):
        if needle in (title + " " + excerpt).casefold():
            entry = {
                "kind": kind,
                "title": cut_text(title, LIMITS.notebook_title_chars),
                "excerpt": cut_text(excerpt, LIMITS.notebook_excerpt_chars),
                "project_id": current.project_id,
                "project": current.title,
                "target_id": target_id,
                "revision": revision,
                "recent": recent or target_id in order,
                "anchor": asdict(anchor) if anchor else None,
            }
            if extra:
                entry.update(extra)
            results.append(entry)

    for page in current.pages:
        hit(
            "pages", page.title, page.title, page.id, current.revision, anchor=index.locate(page.id)
        )
        for block in page.blocks:
            position = block.text.casefold().find(needle)
            if position >= 0:
                start = max(0, position - 50)
                hit(
                    "blocks",
                    block.text.split("\n", 1)[0],
                    block.text[start : start + 240],
                    block.id,
                    current.revision,
                    anchor=index.locate(block.id),
                )
    for item in resources:
        if item.project_id == current.project_id and item.kind in _KINDS:
            hit(
                item.kind,
                item.title,
                item.excerpt,
                item.resource_id,
                item.revision,
                recent=item.recent,
            )
    if commands:
        for spec in SELECTION_COMMANDS:
            hit(
                "commands",
                spec.title,
                spec.summary,
                spec.id,
                current.revision,
                extra={
                    "command_id": spec.id,
                    "command_group": str(spec.group),
                    "intent": str(spec.intent),
                    "prompt_template": spec.prompt_template,
                },
            )
    results.sort(
        key=lambda item: (
            item["title"].casefold() != needle,
            not item["recent"],
            order.get(item["target_id"], 16),
            not item["title"].casefold().startswith(needle),
            item["kind"],
            item.get("command_group") == CommandGroup.RESEARCH,
            item["title"].casefold(),
            item["target_id"],
        )
    )
    return {
        "project_id": current.project_id,
        "revision": current.revision,
        "results": results[:limit],
    }


def _open(project, current, params):
    target = _required(params, "target_id")
    revision = params.get("revision")
    if revision is not None and not isinstance(revision, str):
        raise NavigationError("invalid_revision")
    snapshot = current if revision in (None, current.revision) else project.revision(revision)
    index = NotebookLinks(snapshot)
    anchor = index.locate(target)
    if anchor is None:
        raise NavigationError("missing_target")
    if revision is not None:
        anchor = replace(anchor, revision=snapshot.revision)
    item = index.resolve(anchor)
    assert item is not None
    text = item.text if isinstance(item, Block) else item.title
    result = {
        "project_id": current.project_id,
        "anchor": asdict(anchor),
        "revision": snapshot.revision,
        "excerpt": cut_text(text, LIMITS.notebook_excerpt_chars),
        "ancestors": [asdict(a) for a in index.ancestors(target)],
        "beside": params.get("beside") is True,
        "desktop": "requested" if params.get("desktop_available", True) is True else "unavailable",
    }
    return {**result, "request_id": _digest(result)}


def _preview(current, params):
    if params.get("revision") != current.revision:
        raise NavigationError("stale_project_revision")
    command = _required(params, "command")
    spec = resolve_command(command)
    if spec is None:
        raise NavigationError("unknown_command")
    index = NotebookLinks(current)
    anchor = index.locate(_required(params, "target_id"))
    if anchor is None:
        raise NavigationError("missing_target")
    item = index.resolve(anchor)
    text = item.text if isinstance(item, Block) else item.title
    selection = params.get("selection")
    if selection is not None:
        if (
            not isinstance(selection, (list, tuple))
            or len(selection) != 2
            or any(type(x) is not int for x in selection)
            or not 0 <= selection[0] <= selection[1] <= len(text)
        ):
            raise NavigationError("invalid_selection")
        text = text[selection[0] : selection[1]]
    expected_excerpt = params.get("expected_excerpt")
    if expected_excerpt is not None:
        if not isinstance(expected_excerpt, str):
            raise NavigationError("invalid_selection")
        if text != expected_excerpt:
            raise NavigationError("selection_mismatch")
    return {
        "command": spec.title,
        "command_id": spec.id,
        "command_group": str(spec.group),
        "intent": str(spec.intent),
        "prompt_template": spec.prompt_template,
        "scope": "local_selection",
        "anchor": asdict(anchor),
        "project_id": current.project_id,
        "revision": current.revision,
        "selection": selection,
        "excerpt": cut_text(text, LIMITS.notebook_excerpt_chars),
        "requires_confirmation": True,
        "effect": "preview",
    }


def _capture(project, conn, current, params):
    capture_id = _required(params, "capture_id")
    thread_id = _required(params, "thread_id")
    text = _required(params, "text", 65536)
    base = _required(params, "revision")
    target, question = params.get("page_id"), params.get("question_id")
    digest = _digest([thread_id, text, base, target, question])
    block_id = "capture-" + _digest([current.project_id, capture_id])
    key = (current.project_id, capture_id)
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT digest,receipt FROM captures WHERE project_id=? AND capture_id=?", key
    ).fetchone()
    if row:
        if row[0] != digest:
            raise NavigationError("capture_conflict")
        if row[1] is not None:
            conn.commit()
            return json.loads(row[1])
    else:
        if current.revision != base:
            raise NavigationError("stale_project_revision")
        if NotebookLinks(current).locate(block_id) is not None:
            raise NavigationError("capture_conflict")
        conn.execute("INSERT INTO captures VALUES (?,?,?,NULL)", (*key, digest))
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    current = project.read()
    if current.project_id != key[0]:
        raise NavigationError("wrong_project")
    row = conn.execute(
        "SELECT receipt FROM captures WHERE project_id=? AND capture_id=?", key
    ).fetchone()
    if row[0] is not None:
        conn.commit()
        return json.loads(row[0])
    index = NotebookLinks(current)
    anchor = index.locate(block_id)
    if anchor is not None:
        block = index.resolve(anchor)
        if not isinstance(block, Block) or block_metadata(block).get("capture_digest") != digest:
            raise NavigationError("capture_conflict")
        saved = current
    else:
        if current.revision != base:
            raise NavigationError("capture_in_doubt")
        saved = _append(project, current, target, question, block_id, thread_id, text, digest)
        anchor = NotebookLinks(saved).locate(block_id)
    assert anchor is not None
    receipt = {
        "project_id": saved.project_id,
        "revision": saved.revision,
        "anchor": asdict(anchor),
        "capture_id": capture_id,
        "thread_id": thread_id,
    }
    conn.execute(
        "UPDATE captures SET receipt=? WHERE project_id=? AND capture_id=?", (_json(receipt), *key)
    )
    conn.commit()
    return receipt


def _append(project, current, target, question, block_id, thread_id, text, digest):
    pages = list(current.pages)
    if target is not None and not isinstance(target, str):
        raise NavigationError("invalid_page")
    if question is not None and not isinstance(question, str):
        raise NavigationError("invalid_question")
    if question is not None:
        index = NotebookLinks(current)
        anchor = index.locate(question)
        block = index.resolve(anchor) if anchor else None
        if not isinstance(block, Block) or "question" not in block_metadata(block):
            raise NavigationError("missing_question")
        if target is not None and target != anchor.page_id:
            raise NavigationError("wrong_page")
        target = anchor.page_id
    if target is None:
        title = today_title()
        today = [page for page in pages if page.title == title]
        if len(today) > 1:
            raise NavigationError("ambiguous_day")
        if today:
            target = today[0].id
        else:
            target = "day-" + _digest([current.project_id, title])
            pages.append(Page(target, title))
    for position, page in enumerate(pages):
        if page.id != target:
            continue
        insertion = len(page.blocks)
        if question is not None:
            parents = {question}
            insertion = next(i for i, block in enumerate(page.blocks) if block.id == question) + 1
            while insertion < len(page.blocks):
                block = page.blocks[insertion]
                if block_metadata(block).get("parent_id") not in parents:
                    break
                parents.add(block.id)
                insertion += 1
        block = Block(
            block_id,
            text,
            metadata=_json(
                {
                    "parent_id": question,
                    "thread_id": thread_id,
                    "capture_digest": digest,
                }
            ),
        )
        updated = replace(page, blocks=(*page.blocks[:insertion], block, *page.blocks[insertion:]))
        pages[position] = updated
        bound = NotebookLinks(replace(current, pages=tuple(pages))).bind(block_id)
        pages[position] = replace(
            updated,
            blocks=(
                *updated.blocks[:insertion],
                bound,
                *updated.blocks[insertion + 1 :],
            ),
        )
        return project.save(current.revision, title=current.title, pages=tuple(pages))
    raise NavigationError("missing_page")


def _owner(root: Path):
    configured = os.environ.get("SYNTH_NOTEBOOK_STATE")
    directory = (
        Path(configured)
        if configured
        else Path.home() / "Library/Application Support/Synth Code/Notebook"
    )
    directory = directory.absolute()
    if (
        directory.resolve() != directory
        or directory.is_relative_to(root)
        or root.is_relative_to(directory)
    ):
        raise NavigationError("invalid_owner_directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def _open_project(root):
    path = Path(root).absolute()
    if os.path.lexists(path / ".synth-notebook") or not os.environ.get("SYNTH_NOTEBOOK_STATE"):
        return NotebookProject.open(path)
    from .notebook_workspace import linked_notes

    if (project := linked_notes(path, _owner(path))) is None:
        raise NavigationError("missing_project")
    return project


def _index_command(args):
    try:
        # By name: a public build ships this file without the pack.
        commands = importlib.import_module("synth_code_plugins.synth_index.notebook_cli")
    except ModuleNotFoundError as error:
        if not (error.name or "").startswith("synth_code_plugins"):
            raise
        print("The Synth Index pack is not installed in this build. Nothing was sent.")
        return 1
    if args["notebook_action"] == "index-account":
        return commands.run_account(args)  # It is about the machine, not about a notebook.
    if args["notebook_action"] == "index-sources":
        return commands.run_sources(args)  # It is about the folder. An agent asks there without any notebook.
    try:
        project = _open_project(args["workspace"])
    except (ProjectError, NavigationError) as error:
        print(f"The notebook did not open: {error}. Nothing was sent.")
        return 1
    return commands.run(project, args)


def _run(root, action, params):
    try:
        project = _open_project(root)
        snapshot = project.read()
        owner_dir = _owner(project.root.resolve())
        if action == "chautauqua":
            return chautauqua_cli.dispatch(project, owner_dir, params)
        if action == "workflow":
            return workflow_cli.dispatch(project, owner_dir, params)
        if action in DOORS:
            return dispatch_door(project, owner_dir, action, params)
        return handle(project, owner_dir, action, {"project_id": snapshot.project_id, **params})
    except ProjectError as error:
        return {"error": str(error.code)}
    except NavigationError as error:
        return {"error": str(error)}
    except ValueError as error:
        return {"error": str(error) if action in {"chautauqua", "workflow", *DOORS} else "invalid_code_binding"}
    except OSError:
        return {"error": "local_state_unavailable"}


def run_cli(args):
    action = args["notebook_action"]
    if action in _INDEX_COMMANDS:
        return _index_command(args)
    if action == "providers":
        # The folder of `/login` and of the app: a terminal's own would hold keys that no screen shows.
        return provider_cli.run_provider_cli(ensure_private_dir(folder_in_force()), args)
    if action == "chautauqua":
        params = chautauqua_cli.extract_params(args)
    elif action == "workflow":
        params = workflow_cli.extract_params(args)
    elif action in DOORS:
        params = {"op": args.get("op"), "params": args.get("params", "{}")}
    else:
        params = {k: args[k] for k in ("query", "target_id", "revision", "beside", "text", "thread_id", "capture_id", "page_id", "question_id") if k in args}
        params["desktop_available"] = not args.get("text_only", False)
    result = _run(args["workspace"], action, params)
    if "error" in result:
        raise NavigationError(result["error"])
    print(json.dumps(result, ensure_ascii=True))
    return 0


def run_slash(root, thread_id, rest):
    import argparse
    import shlex

    class PrivateParser(argparse.ArgumentParser):
        def error(self, message):
            raise NavigationError("invalid_command")

    parser = PrivateParser(prog="/notebook", exit_on_error=False, add_help=False)
    local_parsers(parser)
    try:
        words = shlex.split(rest)
        if words and words[0] == "capture":
            words.extend(("--thread-id", thread_id))
        elif words and words[0] == "search":
            words = ["search", " ".join(words[1:])]
        args = vars(parser.parse_args(words))
    except (argparse.ArgumentError, ValueError, SystemExit):
        return "/notebook search TEXT\n/notebook open ID\n/notebook capture TEXT\n/notebook chautauqua|workflow|paper|lean|experiment|decisions|local-store [OP]"
    action = args.pop("notebook_action")
    args["desktop_available"] = not args.pop("text_only", False)
    report = _run(root, action, args)
    if "error" in report:
        raise NavigationError(report["error"])
    if action == "search":
        return (
            "\n".join(
                f"{hit['title']} ({hit['target_id']}) — {hit['excerpt']}"
                for hit in report["results"]
            )
            or "No local matches"
        )
    if action == "capture":
        return f"Captured {report['anchor']['block_id']}"
    if action == "chautauqua":
        return chautauqua_cli.format_slash(report)
    if action == "workflow":
        return workflow_cli.format_slash(report)
    if action in DOORS:
        return json.dumps(report, ensure_ascii=True, indent=2)
    return report["excerpt"]
