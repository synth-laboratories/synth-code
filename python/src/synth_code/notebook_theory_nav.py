"""Passive Lean dependency graph, workspace inspector, obligations, and staleness cascade (§8)."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from synth_code.notebook_lean_lexer import scan
from synth_code.notebook_project import NotebookProject, ProjectError, _open_root
from synth_code.notebook_theory_cascade import (
    cascade_preview as _cascade_preview_impl,
)
from synth_code.notebook_theory_cascade import (
    collect_obligations as _collect_obligations_impl,
)
from synth_code.notebook_theory_graph import (
    MAX_WALK_DEPTH,
    graph_freshness,
    project_dependency_graph,
    safe_read_text,
    transitive_dependents,
    walk_project_files,
)
from synth_code.notebook_theory_source import TheoryError

__all__ = [
    "cascade_preview",
    "collect_obligations",
    "handle_nav",
    "inspect_workspace",
    "project_dependency_graph",
    "transitive_dependents",
]

_SAFE_DEP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")

_LAKE_PKG_RE = re.compile(r"(?m)^[ \t]*package[ \t]+(?:«([^»]+)»|([A-Za-z_][A-Za-z0-9_-]*))")
_LAKE_LIB_RE = re.compile(r"(?m)^[ \t]*lean_lib[ \t]+(?:«([^»]+)»|([A-Za-z_][A-Za-z0-9_-]*))")
_LAKE_EXE_RE = re.compile(r"(?m)^[ \t]*lean_exe[ \t]+(?:«([^»]+)»|([A-Za-z_][A-Za-z0-9_-]*))")
_LAKE_REQ_RE = re.compile(
    r"(?m)^[ \t]*require[ \t]+(?:«([^»]+)»|([A-Za-z_][A-Za-z0-9_-]*))"
    r"(?:[ \t]+from[ \t]+([^\n]+))?"
)
_LAKE_LOCAL_PATH_RE = re.compile(r'^"([^"]+)"')
_TOOLCHAIN_VER_RE = re.compile(r"(v\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)")


def _dir_exists_confined(root: Path, rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts or len(rel_parts) > MAX_WALK_DEPTH:
        return False
    try:
        with _open_root(root) as root_fd:
            cur_fd = os.dup(root_fd)
            try:
                for seg in rel_parts:
                    next_fd = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=cur_fd)
                    os.close(cur_fd)
                    cur_fd = next_fd
                return True
            finally:
                os.close(cur_fd)
    except (OSError, ProjectError):
        return False


def _classify_external_dep(root: Path, name: str, *, source: str, rev: str | None) -> dict[str, Any]:
    safe = (
        isinstance(name, str)
        and bool(_SAFE_DEP_NAME_RE.fullmatch(name))
        and ".." not in name
        and not any(ch in name for ch in ("/", "\\", "\x00"))
    )
    fetched = _dir_exists_confined(root, (".lake", "packages", name)) if safe else False
    return {
        "name": name,
        "kind": "external",
        "source": source,
        "rev": rev,
        "fetched": fetched,
        "status": "external_cached" if fetched else "external_unfetched",
    }


def _classify_local_dep(root: Path, name: str, rel_path: str) -> dict[str, Any]:
    present = False
    if (
        isinstance(rel_path, str)
        and rel_path
        and not rel_path.startswith("/")
        and not any(ch in rel_path for ch in ("\\", "\x00", ":"))
    ):
        posix = PurePosixPath(rel_path)
        raw_parts = posix.parts
        if not posix.is_absolute() and ".." not in raw_parts:
            clean_parts = tuple(p for p in raw_parts if p not in {"", "."})
            if clean_parts:
                present = _dir_exists_confined(root, clean_parts)
    return {
        "name": name,
        "kind": "local_path",
        "source": rel_path,
        "rev": None,
        "fetched": present,
        "status": "local_present" if present else "local_missing",
    }


def inspect_workspace(project: NotebookProject) -> dict[str, Any]:
    """Passively inspect lean-toolchain and lakefile.{toml,lean} without invoking lake."""
    root = project.root
    toolchain_raw: str | None = None
    lean_version: str | None = None
    tc = safe_read_text(root, "lean-toolchain")
    if tc is not None:
        first_line = tc[0].strip().splitlines()[0].strip() if tc[0].strip() else ""
        if first_line:
            toolchain_raw = first_line
            ver_m = _TOOLCHAIN_VER_RE.search(first_line)
            lean_version = ver_m.group(1) if ver_m else first_line

    lakefile_path: str | None = None
    lakefile_format: str | None = None
    package_name: str | None = None
    default_targets: list[str] = []
    lean_libs: list[dict[str, Any]] = []
    lean_exes: list[dict[str, Any]] = []
    dependencies: list[dict[str, Any]] = []
    parse_error: str | None = None

    toml_data = safe_read_text(root, "lakefile.toml")
    lean_data = safe_read_text(root, "lakefile.lean")

    if toml_data is not None:
        lakefile_path = "lakefile.toml"
        lakefile_format = "toml"
        try:
            parsed = tomllib.loads(toml_data[0])
            if isinstance(parsed.get("name"), str):
                package_name = parsed["name"]
            if isinstance(parsed.get("defaultTargets"), list):
                default_targets = [str(x) for x in parsed["defaultTargets"]]
            libs = parsed.get("lean_lib")
            for lib in libs if isinstance(libs, list) else []:
                if isinstance(lib, dict) and isinstance(lib.get("name"), str):
                    roots = lib.get("roots")
                    lean_libs.append(
                        {
                            "name": lib["name"],
                            "roots": [str(r) for r in roots] if isinstance(roots, list) else [],
                        }
                    )
            exes = parsed.get("lean_exe")
            for exe in exes if isinstance(exes, list) else []:
                if isinstance(exe, dict) and isinstance(exe.get("name"), str):
                    lean_exes.append({"name": exe["name"], "root": str(exe.get("root") or exe["name"])})
            reqs = parsed.get("require")
            for req in reqs if isinstance(reqs, list) else []:
                if not isinstance(req, dict) or not isinstance(req.get("name"), str):
                    continue
                dep_name = req["name"]
                if isinstance(req.get("path"), str):
                    dependencies.append(_classify_local_dep(root, dep_name, req["path"]))
                else:
                    src = str(req.get("git") or req.get("scope") or "remote")
                    rev = str(req["rev"]) if isinstance(req.get("rev"), str) else None
                    dependencies.append(_classify_external_dep(root, dep_name, source=src, rev=rev))
        except tomllib.TOMLDecodeError as exc:
            parse_error = f"lakefile.toml parse error: {exc}"
    elif lean_data is not None:
        lakefile_path = "lakefile.lean"
        lakefile_format = "lean"
        try:
            masked = scan(lean_data[0]).masked
            pkg_m = _LAKE_PKG_RE.search(masked)
            if pkg_m:
                package_name = pkg_m.group(1) or pkg_m.group(2)
            for lib_m in _LAKE_LIB_RE.finditer(masked):
                lean_libs.append({"name": lib_m.group(1) or lib_m.group(2), "roots": []})
            for exe_m in _LAKE_EXE_RE.finditer(masked):
                exe_name = exe_m.group(1) or exe_m.group(2)
                lean_exes.append({"name": exe_name, "root": exe_name})
            raw_no_comments = re.sub(r"(?m)--[^\n]*$", "", lean_data[0])
            for req_m in _LAKE_REQ_RE.finditer(raw_no_comments):
                dep_name = req_m.group(1) or req_m.group(2)
                clause = (req_m.group(3) or "").strip()
                local_m = _LAKE_LOCAL_PATH_RE.match(clause)
                if local_m:
                    dependencies.append(_classify_local_dep(root, dep_name, local_m.group(1)))
                else:
                    rev_m = re.search(r'@\s*"([^"]+)"', clause)
                    git_m = re.search(r'git\s+"([^"]+)"', clause)
                    dependencies.append(
                        _classify_external_dep(
                            root,
                            dep_name,
                            source=git_m.group(1) if git_m else "remote",
                            rev=rev_m.group(1) if rev_m else None,
                        )
                    )
        except TheoryError as exc:
            parse_error = f"lakefile.lean parse error: {exc}"

    manifest_path = root / "lake-manifest.json"
    manifest_present = manifest_path.is_file() and not manifest_path.is_symlink()
    status = (
        "parse_error"
        if parse_error
        else "configured"
        if (lakefile_path is not None or toolchain_raw is not None)
        else "unconfigured"
    )
    return {
        "mode": "read_only",
        "status": status,
        "toolchain": toolchain_raw,
        "lean_version": lean_version,
        "lakefile": lakefile_path,
        "lakefile_format": lakefile_format,
        "lake_manifest_present": manifest_present,
        "package_name": package_name,
        "default_targets": default_targets,
        "lean_libs": lean_libs,
        "lean_exes": lean_exes,
        "dependencies": dependencies,
        "parse_error": parse_error,
    }


def collect_obligations(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    *,
    graph: dict[str, Any] | None = None,
    block_id: str | None = None,
) -> dict[str, Any]:
    dep_graph = graph if graph is not None else project_dependency_graph(project)
    return _collect_obligations_impl(project, owner, receipts, graph=dep_graph, block_id=block_id)


def cascade_preview(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    params: dict[str, Any],
) -> dict[str, Any]:
    graph = project_dependency_graph(project)
    return _cascade_preview_impl(
        project,
        owner,
        receipts,
        params,
        graph=graph,
        transitive_fn=transitive_dependents,
        walk_files=walk_project_files,
        safe_read_text=safe_read_text,
    )


def handle_nav(
    project: NotebookProject,
    owner: Path,
    receipts: list[dict[str, Any]],
    action: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch read-only navigation, obligation, and staleness-cascade theory actions."""
    if action == "workspace":
        return inspect_workspace(project)
    if action == "dependencies":
        return project_dependency_graph(project)
    if action == "freshness":
        if set(params) != {"digests"}:
            raise TheoryError("expected the digests of the shown graph")
        return graph_freshness(project, params["digests"])
    if action == "obligations":
        block_id = params.get("block_id") if isinstance(params.get("block_id"), str) else None
        return collect_obligations(project, owner, receipts, block_id=block_id)
    if action == "cascade_preview":
        return cascade_preview(project, owner, receipts, params)
    if action == "nav":
        block_id = params.get("block_id") if isinstance(params.get("block_id"), str) else None
        graph = project_dependency_graph(project)
        return {
            "workspace": inspect_workspace(project),
            "graph": graph,
            "obligations": collect_obligations(
                project, owner, receipts, graph=graph, block_id=block_id
            ),
        }
    raise TheoryError("unknown theory navigation action")
