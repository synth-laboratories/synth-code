"""Owner-only notebook gateway. Project inputs never choose the interpreter or owner."""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from . import notebook_access as access
from . import notebook_agent as agent
from . import notebook_attention as attention
from . import notebook_bridges_rpc as bridges
from . import notebook_context_assembly as context_assembly
from . import notebook_evidence_ui as evidence
from . import notebook_examples as examples
from . import notebook_experiment as experiment
from . import notebook_files as files
from . import notebook_graph as graph
from . import notebook_handoff as handoff
from . import notebook_jobs as jobs
from . import notebook_keep_handoff as keep_question
from . import notebook_navigation as navigation
from . import notebook_neighborhood as neighborhood
from . import notebook_outbound_gate as outbound_gate
from . import notebook_outline_discussions as outline_discussions
from . import notebook_outline_ops as outline_ops
from . import notebook_paper as paper
from . import notebook_provider_transport as provider_transport
from . import notebook_question as question
from . import notebook_research_actions as research_actions
from . import notebook_review as review
from . import notebook_roam as roam
from . import notebook_runtime as runtime
from . import notebook_theory as theory
from . import notebook_threads as threads
from . import notebook_tool_settings as tool_settings
from . import notebook_views as views
from . import notebook_widgets as widgets
from . import notebook_workflow_bind as workflow_bind
from . import notebook_workspace as workspace
from . import notebook_writeup as writeup
from .limits import LIMITS
from .notebook_access_place import elsewhere
from .notebook_agent_names import agent_names, with_agent_name
from .notebook_index_account import installed_account
from .notebook_index_bridge import IndexBridgeError
from .notebook_index_custody import PinReader
from .notebook_index_pins import account_matters
from .notebook_limited import Limited, Part, first, last, limited_wire
from .notebook_page_blocks import parts_wire
from .notebook_page_macros import macros_before
from .notebook_policy import PolicyError, _read_input
from .notebook_project import NotebookProject
from .notebook_studio_error import StudioError
from .notebook_theory_source import TheoryError, declarations
from .notebook_views_store import ViewStore

__all__ = ("StudioError", "respond")

_DOMAINS = {
    "access": access,
    "agent": agent,
    "attention": attention,
    "bridges": bridges,
    "context": context_assembly,
    "evidence": evidence,
    "experiment": experiment,
    "files": files,
    "graph": graph,
    "handoff": handoff,
    "keep_question": keep_question,
    "local_store": outbound_gate,
    "neighborhood": neighborhood,
    "outline": outline_ops,
    "paper": paper,
    "providers": provider_transport,
    "question": question,
    "research": research_actions,
    "review": review,
    "roam": roam,
    "theory": theory,
    "threads": threads,
    "views": views,
    "widgets": widgets,
    "workflow": workflow_bind,
    "writeup": writeup,
}
# Delivery transitions belong to the local transport. The renderer can only
# request a reviewed turn, then observe its state.
_INTERNAL = {"claim", "ack", "complete", "fail"}
# Actions that show, send or export the text of a pinned Index citation.
_READ_PINS = frozenset({
    "agent/dispatch",
    "agent/handoff_context",
    "agent/preview",
    "agent/preview_context_assembly",
    "agent/queue",
    "bridges/index_citations",
    "context/preview",
    "handoff/export",
    "handoff/preview",
    "handoff/preview_artifact",
})
AccountCheck = Callable[[Path, tuple[Path, ...]], PinReader]


def _validate_paths(root, owner):
    if (
        not root.is_absolute()
        or not owner.is_absolute()
        or root.resolve() != root
        or owner.resolve() != owner
    ):
        raise StudioError("unsafe_path")
    if owner.is_relative_to(root) or root.is_relative_to(owner):
        raise StudioError("owner_project_overlap")
    info = owner.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StudioError("unsafe_owner")
    for key in (
        "SYNTH_NOTEBOOK_TEX_ROOT",
        "SYNTH_NOTEBOOK_TEX_BIN",
        "SYNTH_NOTEBOOK_LEAN",
        "SYNTH_NOTEBOOK_MODEL",
    ):
        if value := os.environ.get(key):
            trusted = Path(value).resolve()
            if trusted.is_relative_to(root) or root.is_relative_to(trusted):
                raise StudioError("project_tool_overlap")
    try:
        runtime.load_toolchain_config(owner)
    except runtime.RuntimeConfigError as exc:
        code = (
            str(exc.code)
            if exc.code == runtime.RuntimeRefusal.NON_LOOPBACK_REFUSED
            else "unsafe_owner"
        )
        raise StudioError(code) from exc
    py_runtime = Path(sys.base_prefix).resolve()
    if py_runtime.is_relative_to(root) or root.is_relative_to(py_runtime):
        raise StudioError("project_tool_overlap")


def _page_row(page):
    """A page as it is stored, the parts of each block that holds more than words, and the macros it uses."""
    row = asdict(page)
    for block, macros in zip(row["blocks"], macros_before(block["text"] for block in row["blocks"]), strict=True):
        if macros:
            block["macros"] = macros
        if (parts := parts_wire(block["text"])) is not None:
            block["parts"] = parts
    return row


def _overview(project, owner, inventory_progress=None):
    snapshot = project.read()
    source = workspace.source_project(project, owner)
    paths, limited = files.inventory(source, progress=inventory_progress)
    return {
        "id": snapshot.project_id,
        "revision": snapshot.revision,
        "title": snapshot.title,
        "path": str(project.root),
        "working_directory": str(source.root),
        "code_folder": source is not project,
        "schema": snapshot.schema,
        "pages": [_page_row(page) for page in snapshot.pages],
        "files": paths,
        "inventory_limited": limited,
        "evidence": evidence.evidence_rows(source),
        "drafts": list(project.draft_ids()),
    }


def _forbidden_roots(project, owner):
    roots = [project.root]
    source = workspace.source_project(project, owner)
    if source.root != project.root:
        roots.append(source.root)
    return tuple(roots)


def _resources(project, owner, query, left):
    """Yield what the palette can open; `left` collects what a limit kept out of the search."""
    snapshot = project.read()
    project = workspace.source_project(project, owner)
    _validate_paths(project.root, owner)

    def item(key, revision, kind, title, excerpt):
        return navigation.ExternalResult(snapshot.project_id, key, revision, kind, title, excerpt)

    def newest(found, maximum, part):
        kept, cut = last(found, maximum, part)
        left.append(cut)
        return kept

    for thread in reversed(
        newest(threads.handle(project, owner, "list", {})["threads"], LIMITS.notebook_threads_read_max, Part.THREADS)
    ):
        yield item(
            thread["id"],
            thread["base_revision"],
            "threads",
            thread["title"],
            thread["analyst"] or "Local thread",
        )
    grants = access.handle(project, owner, "grant/list", {})["grants"]
    names, now = agent_names(project, owner), time.time()
    for grant in newest(grants, LIMITS.notebook_studio_grants_read, Part.GRANTS):
        if (
            not grant["revoked"]
            and grant["expires"] > now
            and grant["revision"] == snapshot.revision
        ):
            yield item(
                grant["grant_id"],
                grant["revision"],
                "agents",
                names.get(grant["agent_id"], grant["agent_id"]),
                "Active grant · " + ", ".join(grant["permissions"]),
            )
    for pin in newest(evidence.evidence_rows(project), LIMITS.notebook_studio_evidence_read, Part.EVIDENCE):
        yield item(pin["evidence_id"], pin["revision"], "evidence", pin["claim"], pin["locator"])
    paths = files.inventory(project)[0]
    needle = query.casefold().strip() if isinstance(query, str) else ""
    # Open only bounded source data. A name hit takes precedence in a large tree.
    paths.sort(
        key=lambda p: (
            needle not in p.casefold(),
            Path(p).suffix.lower() not in {".lean", ".tex"},
            p,
        )
    )
    bytes_left = 32 * 1024 * 1024
    listed, cut = first(paths, LIMITS.notebook_studio_files_read, Part.PROJECT_FILES)
    left.append(cut)
    for index, path in enumerate(listed):
        suffix = Path(path).suffix.lower()
        if bytes_left <= 0:
            left[-1] = Limited(Part.PROJECT_FILES, index, len(paths))
            break
        if needle and suffix not in {".tex", ".lean"} and needle not in path.casefold():
            continue
        try:
            data = _read_input(project.root, path)
        except (PolicyError, OSError):
            continue
        bytes_left -= len(data)
        revision = hashlib.sha256(data).hexdigest()
        if suffix == ".lean":
            yield item(path, revision, "lean", path, "Lean source")
            try:
                for decl in declarations(path, data):
                    yield item(path + "#" + decl.name, revision, "lean", decl.name, decl.statement)
            except TheoryError:
                # The file is still openable when a declaration cannot be identified.
                continue
        elif suffix in (".tex", ".bib"):
            yield item(
                path, revision, "manuscript", path, "TeX" if suffix == ".tex" else "Bibliography"
            )
            if suffix == ".tex":
                try:
                    for line, title in paper.section_titles(data):
                        yield item(
                            f"{path}#L{line}",
                            revision,
                            "manuscript",
                            title,
                            f"{path} · line {line}",
                        )
                except paper.PaperError:
                    continue
        elif suffix in (".pdf", ".png", ".jpg", ".jpeg"):
            yield item(path, revision, "figures", path, "Local figure")
        elif suffix == ".json" and experiment.is_comparison(data):
            yield item(path, revision, "experiments", path, "Trial comparison")
        elif suffix == ".ipynb":
            yield item(path, revision, "experiments", path, "Jupyter notebook")
        elif suffix == ".py" and not isinstance(project, workspace.CodeFolder):
            yield item(path, revision, "experiments", path, "Python cell")
        else:
            yield item(path, revision, "files", path, "Local source")


def _navigation(project, owner, action, params):
    scope = dict(params)
    scope.setdefault("project_id", project.read().project_id)
    if action != "palette":
        return navigation.handle(project, owner, action, scope)
    left: list[Limited | None] = []
    found = list(_resources(project, owner, params.get("query", ""), left))
    resources, cut = first(found, LIMITS.notebook_studio_resources_max, Part.RESULTS)
    report = navigation.handle(project, owner, action, scope, resources=resources)
    return {**report, "limited": limited_wire((*left, cut))}


def _inline_tasks(project, owner):
    return context_assembly.inline_tasks(project, owner)


# Answers whose rows name an agent by ID, and the field that holds them.
_NAMED = {"access/grant/list": "grants", "access/review/list": "reviews"}


def _decisions(project, owner, params, *, counts_only=False):
    """Share one count between the badge and inbox. An acknowledgment never approves an edit."""
    all_projects = params.get("all_projects", False)
    view = threads.handle(project, owner, "inbox", {"all_projects": all_projects})
    current = project.read().project_id
    edits, counts = review.ReviewStore(project, owner).pending(all_projects=all_projects)
    local_edits = counts.pop(current, 0)
    delegated = access.handle(project, owner, "review/count" if counts_only else "review/list", {})
    if all_projects:
        for target, count in access.handle(project, owner, "review/counts", {})["counts"].items():
            if target != current:
                counts[target] = counts.get(target, 0) + count
    if "reviews" in delegated:
        delegated = {**delegated, "reviews": with_agent_name(project, owner, delegated["reviews"])}
    names = agent_names(project, owner)
    requests = [
        {**row, "agent_name": names.get(row["agent"], row["agent"])}
        for row in views.pending_requests(ViewStore(owner, current), elsewhere(project, owner))
    ]
    edits = [{**row, "author": names.get(row["agent_id"], row["agent_id"] or row["author"])} for row in edits]
    total = view["pending_count"] + delegated["pending_count"] + local_edits + sum(counts.values()) + len(requests)
    return {
        "pending_count": total,
        "threads": view,
        "delegated": delegated,
        "edits": edits,
        "edit_count": local_edits,
        "elsewhere": counts,
        "view_requests": requests,
    }


def _activity(project, owner, params):
    decisions = _decisions(project, owner, params, counts_only=True)
    pending = _navigation(project, owner, "pending_open", {})
    return {
        "pending_count": decisions["pending_count"],
        "navigation": pending,
        "tasks": _inline_tasks(project, owner),
        "revision": project.read().revision,
    }


def _pin_reader(project, owner, check: AccountCheck) -> PinReader:
    """Who reads the pins of this request. A notebook without pins starts no check."""
    try:
        if not account_matters(project):
            return None
    except IndexBridgeError:
        # Only an action that reads the damaged pins has to stop, and it reads them itself.
        return None
    return check(owner, _forbidden_roots(project, owner))


def respond(
    root: Path,
    owner: Path,
    request: dict,
    *,
    assets: Path | None = None,
    inventory_progress: Callable[[int, int], None] | None = None,
    account_check: AccountCheck = installed_account,
) -> dict:
    if not isinstance(request, dict) or set(request) - {"action", "params", "project_id"}:
        raise StudioError("invalid_request")
    path = request.get("action")
    params = request.get("params", {})
    if not isinstance(params, dict) or not isinstance(path, str) or "/" not in path:
        raise StudioError("invalid_request")
    domain, action = path.split("/", 1)
    _validate_paths(root, owner)
    if path == "project/open":
        if request.get("project_id") is not None:
            raise StudioError("invalid_request")
        if os.path.lexists(root / ".synth-notebook"):
            return _overview(NotebookProject.open(root), owner, inventory_progress)
        if "SYNTH_NOTEBOOK_LIBRARY" in os.environ:
            library_raw = os.environ["SYNTH_NOTEBOOK_LIBRARY"]
            if not library_raw:
                raise StudioError("library_unavailable")
            library_path = Path(library_raw)
        else:
            try:
                library_path = runtime.resolve_library_dir(create=True)
            except runtime.RuntimeConfigError as exc:
                raise StudioError("library_unavailable") from exc
        project = workspace.attach(root, owner, library_path)
        return _overview(project, owner, inventory_progress)
    if path in {"project/create", "project/example", "project/initialize"}:
        if path == "project/example":
            if assets is None:
                raise StudioError("examples_unavailable")
            project = examples.create(root, assets)
        else:
            if path == "project/initialize" and not root.is_dir():
                raise StudioError("missing_directory")
            project = NotebookProject.create(
                root, params.get("title", root.name), new_directory=path == "project/create"
            )
        return _overview(project, owner, inventory_progress)
    project = NotebookProject.open(root)
    snapshot = project.read()
    if request.get("project_id") != snapshot.project_id and not (
        path == "project/overview" and request.get("project_id") is None
    ):
        raise StudioError("project_changed")
    if path == "project/relink":
        if set(params) != {"former", "selected"} or not all(isinstance(item, str) for item in params.values()):
            raise StudioError("invalid_request")
        former, selected = Path(params["former"]), Path(params["selected"])
        _validate_paths(selected, owner)
        try:
            library = runtime.resolve_library_dir(create=False)
        except runtime.RuntimeConfigError as exc:
            raise StudioError("library_unavailable") from exc
        workspace.relink(project, owner, library, former=former, selected=selected)
        return _overview(project, owner, inventory_progress)
    if path == "project/overview":
        return _overview(project, owner, inventory_progress)
    if path == "project/decisions":
        return _decisions(project, owner, params)
    if path == "project/activity":
        return _activity(project, owner, params)
    if path == "project/draft":
        return asdict(project.read_draft(params["draft_id"]))
    if path == "project/recover":
        project.commit_draft(params["draft_id"])
        return _overview(project, owner)
    if path == "project/migrate":
        project.migrate(params["revision"])
        return _overview(project, owner)
    if path == "project/revision":
        historical = project.revision(params["revision"])
        return asdict(historical)
    if path in ("tools/status", "tools/probe"):
        roots = _forbidden_roots(project, owner)
        return tool_settings.status(owner, probe=action == "probe", forbidden_roots=roots)
    if path == "tools/prepare":
        return tool_settings.prepare(owner, _forbidden_roots(project, owner), params)
    if path == "tools/configure":
        return tool_settings.configure(owner, _forbidden_roots(project, owner), params)
    if domain == "navigation":
        return _navigation(project, owner, action, params)
    if path == "outline/block_discussions":
        source = workspace.source_project(project, owner)
        _validate_paths(source.root, owner)
        return outline_discussions.handle(source, owner, action, params)
    if domain not in _DOMAINS or (domain == "threads" and action in _INTERNAL):
        raise StudioError("unsupported_action")
    if domain in {
        "agent",
        "access",
        "context",
        "files",
        "local_store",
        "review",
        "theory",
        "paper",
        "research",
        "experiment",
        "question",
        "evidence",
        "graph",
        "handoff",
        "views",
        "widgets",
        "workflow",
        "writeup",
    }:
        project = workspace.source_project(project, owner)
        _validate_paths(project.root, owner)
    if domain in {"theory", "paper", "agent", "views", "widgets"}:
        try:
            local_rt = runtime.resolve_local_runtime(owner) if domain == "agent" else None
        except runtime.RuntimeConfigError as exc:
            raise StudioError(str(exc.code)) from exc
        env_scope = tool_settings.scoped_tool_env(
            runtime.resolve_toolchains(owner, forbidden_roots=(project.root,)),
            local_rt,
        )
    else:
        env_scope = contextlib.nullcontext()
    more = {"index_account": _pin_reader(project, owner, account_check)} if path in _READ_PINS else {}
    with env_scope:
        if path in jobs.INDEPENDENT:
            with jobs.record(owner, snapshot.project_id, path):
                return _DOMAINS[domain].handle(project, owner, action, params, **more)
        result = _DOMAINS[domain].handle(project, owner, action, params, **more)
    if path == "threads/pause_preview":
        requested = None if params.get("all_projects") else snapshot.project_id
        running, incomplete = jobs.active(owner, requested)
        result["continuing"].extend(running)
        result["incomplete"] = incomplete
    if path in _NAMED:
        return {**result, _NAMED[path]: with_agent_name(project, owner, result[_NAMED[path]])}
    return result
