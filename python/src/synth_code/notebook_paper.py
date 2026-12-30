"""Offline TeX source navigation, reviewed source edits and manuscript grounding."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Any

from .limits import LIMITS
from .notebook_project import NotebookProject, _open_root, _read, _write

__all__ = [
    "PaperError",
    "audit_manuscript",
    "bib_cite",
    "bib_search",
    "citations",
    "detect_engines",
    "evidence_consistency",
    "evidence_snippet",
    "handle",
    "insert_apply",
    "insert_preview",
    "macro_sources",
    "manuscript_checks",
    "prism_import",
    "prism_status",
    "section_titles",
    "synctex_forward",
    "synctex_inverse",
    "trace_evidence",
]

_MAX_FILES = LIMITS.notebook_paper_max_files
_MAX_SOURCE = LIMITS.notebook_paper_max_source
_MAX_TOTAL = LIMITS.notebook_paper_max_total
_EXTENSIONS = {".tex", ".bib", ".cls", ".sty", ".png", ".jpg", ".jpeg", ".pdf", ".eps"}
_COMMAND = re.compile(
    r"\\(input|include|bibliography|addbibresource|includegraphics|documentclass|usepackage)"
    r"(?:\s*\[[^\]]{0,1024}\])?\s*\{([^{}\n]+)\}"
)
_LABEL = re.compile(
    r"\\(label|bibitem|cite|citep|citet|ref|eqref|autoref)\s*"
    r"(?:\[[^\]\n]{0,512}\]\s*){0,2}\{([^{}\n]{1,1024})\}"
)
_BIB_ENTRY = re.compile(r"(?im)^[ \t]*@([a-z]+)[ \t]*[{(]\s*([^\s{},()]{1,512})\s*,")
# A root can name an engine for human review. Never interpret a directive
# as a compiler path, command, flag, or authorization to execute.
_ENGINE = re.compile(
    r"^[ \t]*%[ \t]*![ \t]*tex[ \t]+(?:ts-)?program[ \t]*=[ \t]*([^\r\n]{1,256})",
    re.IGNORECASE | re.MULTILINE,
)
_MAX_REFERENCES = LIMITS.notebook_paper_max_references
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class PaperError(ValueError):
    """The source, review or build could not be verified."""


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def require_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise PaperError("invalid identifier")
    return value


def relative(value: str) -> str:
    if not isinstance(value, str) or len(value) > 1024:
        raise PaperError("invalid paper path")
    parts = value.split("/")
    if (
        len(parts) > 32
        or any(not part or part.startswith((".", "-")) for part in parts)
        or "\\" in value
        or ":" in value
        or "\0" in value
        or PurePosixPath(value).suffix.lower() not in _EXTENSIONS
    ):
        raise PaperError("unsafe or unsupported paper path")
    return value


@contextmanager
def directory(project: NotebookProject, path: str) -> Iterator[tuple[int, str]]:
    parts = relative(path).split("/")
    with _open_root(project.root) as root:
        descriptor = os.dup(root)
        try:
            for part in parts[:-1]:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
                )
                os.close(descriptor)
                descriptor = child
            yield descriptor, parts[-1]
        except OSError as exc:
            raise PaperError("paper path unavailable") from exc
        finally:
            os.close(descriptor)


def read_file(project: NotebookProject, path: str) -> bytes:
    with directory(project, path) as (descriptor, filename):
        try:
            data = _read(descriptor, filename)
        except ValueError as exc:
            raise PaperError("paper source unavailable") from exc
    if len(data) > (
        _MAX_SOURCE
        if Path(path).suffix.lower() in {".tex", ".bib", ".sty", ".cls"}
        else 16 * 1024 * 1024
    ):
        raise PaperError("paper input limit")
    return data


def decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PaperError(f"encoding is not UTF-8, byte {exc.start + 1}") from exc


def owner_state(project: NotebookProject, owner: Path, *, create: bool = True) -> Path:
    owner = owner.absolute()
    if (
        owner != owner.resolve(strict=True)
        or owner.is_relative_to(project.root)
        or project.root.is_relative_to(owner)
    ):
        raise PaperError("paper owner directory must be separate and canonical")
    metadata = owner.stat()
    if (
        metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
        or not stat.S_ISDIR(metadata.st_mode)
    ):
        raise PaperError("paper owner directory must be private")
    state = owner / ("paper-" + require_id(project.read().project_id))
    if not create and not state.exists():
        return state
    if create:
        state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink() or not state.is_dir() or state.stat().st_mode & 0o077:
        raise PaperError("unsafe paper state directory")
    return state


def scan(project: NotebookProject) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    count = 0
    total = 0
    identities: set[str] = set()
    with _open_root(project.root) as root:

        def visit(fd: int, prefix: str, depth: int) -> None:
            nonlocal count, total
            if depth > 32:
                raise PaperError("paper tree too deep")
            with os.scandir(fd) as entries:
                for entry in entries:
                    count += 1
                    if count > 8192:
                        raise PaperError("paper inventory limit")
                    if entry.name.startswith("."):
                        continue
                    path = prefix + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        child = os.open(
                            entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd
                        )
                        try:
                            visit(child, path + "/", depth + 1)
                        finally:
                            os.close(child)
                    elif Path(path).suffix.lower() in _EXTENSIONS:
                        identity = unicodedata.normalize("NFC", path).casefold()
                        if identity in identities or len(files) >= _MAX_FILES:
                            raise PaperError("paper file count or path collision")
                        raw = read_file(project, path)
                        total += len(raw)
                        if total > _MAX_TOTAL:
                            raise PaperError("paper bytes limit")
                        identities.add(identity)
                        files[path] = raw

        visit(root, "", 0)
    return files


def _static_source(text: str) -> str:
    # A commented input must not become a build prerequisite. Preserve line
    # numbers and character offsets for navigation.
    return re.sub(r"(?<!\\)%[^\n]*", lambda match: " " * len(match[0]), text)


_SECTION = re.compile(
    r"\\(?:part|chapter|(?:sub){0,2}section|paragraph)\*?\s*(?:\[[^\]\n]*\])?\s*"
    r"\{((?:[^{}\n]|\{(?:[^{}\n]|\{[^{}\n]*\})*\}){1,512})\}"
)


def section_titles(data: bytes) -> Iterator[tuple[int, str]]:
    """Locate literal headings in source without expanding macros or loading includes."""
    if len(data) > _MAX_SOURCE:
        return
    text = _static_source(decode(data))
    for line, source in enumerate(text.splitlines(), start=1):
        for match in _SECTION.finditer(source):
            yield line, match.group(1)


def _search(project: NotebookProject, query: str) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query) > 512:
        raise PaperError("invalid manuscript query")
    needle = query.casefold()
    hits = []
    for path, raw in sorted(scan(project).items()):
        if Path(path).suffix.lower() not in {".tex", ".bib", ".cls", ".sty"}:
            continue
        try:
            text = decode(raw)
        except PaperError:
            continue
        for line, content in enumerate(text.splitlines(), start=1):
            index = content.casefold().find(needle)
            if index < 0:
                continue
            if len(hits) == 100:
                return {"matches": hits, "limited": True}
            excerpt = content[max(0, index - 45) : index + len(query) + 75]
            hits.append({"path": path, "line": line, "excerpt": excerpt})
    return {"matches": hits, "limited": False}


def _conditional_inputs(text):
    """Recognise literal LaTeX existence guards without expanding any macros."""
    spans = []
    guard = re.compile(r"\\IfFileExists\s*\{([^{}\n]+)\}\s*\{")
    for item in guard.finditer(text):
        if len(spans) >= 256:
            break
        depth = 1
        for token in re.finditer(r"(?<!\\)[{}]", text[item.end() : item.end() + 32768]):
            depth += 1 if token[0] == "{" else -1
            if not depth:
                spans.append((item[1], item.end(), item.end() + token.start()))
                break
    return spans


def inspect(project: NotebookProject, root: str | None) -> dict:
    files = scan(project)
    indexed = {unicodedata.normalize("NFC", path): path for path in files}
    roots = []
    engine_hints = {}
    references = []
    labels = []
    unsupported = []
    tex_sources: dict[str, str] = {}
    mains = main_files(files)
    for path, raw in files.items():
        if not path.lower().endswith((".tex", ".sty", ".cls", ".bib")):
            continue
        try:
            original = decode(raw)
            text = _static_source(original)
        except PaperError:
            unsupported.append(path)
            continue
        if path.lower().endswith(".tex"):
            tex_sources[path] = original
        optional = _conditional_inputs(text)
        if "\\documentclass" in text and path.endswith(".tex"):
            roots.append(path)
            hint = _ENGINE.search(original[:LIMITS.notebook_paper_engine_bytes])
            if hint:
                declared = hint[1].strip().lower()
                known = {"pdflatex", "xelatex", "lualatex", "latex"}
                engine_hints[path] = declared if declared in known else "other"
        line, position = 1, 0
        for match in _COMMAND.finditer(text):
            kind, target = match.groups()
            if len(target) > 4096:
                raise PaperError("paper reference limit")
            line += text.count("\n", position, match.start())
            position = match.start()
            for name in target.split(","):
                if len(references) >= _MAX_REFERENCES:
                    raise PaperError("paper reference limit")
                candidates = _candidates(kind, name.strip(), path, [root, *mains] if root else mains)
                matches = [
                    indexed[key]
                    for candidate in candidates
                    if (key := unicodedata.normalize("NFC", candidate)) in indexed
                ]
                guarded = any(
                    target_file in candidates and start <= match.start() < end
                    for target_file, start, end in optional
                )
                references.append(
                    {
                        "source": path,
                        "line": line,
                        "kind": kind,
                        "target": name,
                        "matches": matches,
                        "state": "resolved"
                        if matches
                        else (
                            "optional"
                            if guarded
                            else "toolchain"
                            if kind in {"documentclass", "usepackage"}
                            else "missing"
                        ),
                    }
                )
        bibliography = path.lower().endswith(".bib")
        line, position = 1, 0
        for match in (_BIB_ENTRY if bibliography else _LABEL).finditer(text):
            line += text.count("\n", position, match.start())
            position = match.start()
            if bibliography and match[1].casefold() in ("string", "preamble", "comment"):
                continue
            kind = "bibitem" if bibliography else match[1]
            for label in match[2].split(",") if kind.startswith("cite") else [match[2]]:
                if len(labels) >= _MAX_REFERENCES:
                    raise PaperError("paper label limit")
                labels.append({"source": path, "line": line, "label": label.strip(), "kind": kind})
    if root is not None and root not in roots:
        raise PaperError("selected root not found")
    selected = root if root else roots[0] if len(roots) == 1 else None
    from .notebook_paper_evidence import inspect_evidence_consistency

    return {
        "files": [{"path": p, "sha256": digest(raw)} for p, raw in sorted(files.items())],
        "roots": sorted(roots),
        "engine_hints": engine_hints,
        "unsupported": sorted(unsupported),
        "root": selected,
        "references": references,
        "labels": labels,
        "evidence_consistency": inspect_evidence_consistency(project, tex_sources),
    }


def macro_sources(project: NotebookProject) -> list[dict[str, str]]:
    """The files whose definitions hold in the project's one manuscript: what its preamble reads, then its root.

    No manuscript, or more than one, defines nothing for the rest of the project.
    """
    files = scan(project)
    texts = {}
    for path, raw in files.items():
        if path.lower().endswith((".tex", ".sty", ".cls")):
            with suppress(PaperError):
                texts[path] = decode(raw)
    roots = [path for path, text in texts.items() if path.endswith(".tex") and "\\documentclass" in _static_source(text)]
    if len(roots) != 1:
        return []
    root, mains = roots[0], main_files(files)
    preamble = _static_source(texts[root]).split("\\begin{document}", 1)[0]
    indexed = {unicodedata.normalize("NFC", path): path for path in texts}
    read = dict.fromkeys(
        indexed[key]
        for match in _COMMAND.finditer(preamble)
        if match[1] in ("input", "include", "usepackage", "documentclass")
        for name in match[2].split(",")
        for candidate in _candidates(match[1], name.strip(), root, mains)
        if (key := unicodedata.normalize("NFC", candidate)) in indexed
    )
    held = [path for path in read if path != root][:LIMITS.notebook_paper_macro_files_max]
    return [{"path": path, "text": texts[path]} for path in [*held, root]]


def main_files(files: Mapping[str, bytes]) -> list[str]:
    """The .tex files that begin a document. Bytes that are no text begin none."""
    found = []
    for path, raw in files.items():
        if path.lower().endswith(".tex") and b"\\documentclass" in raw:
            try:
                text = _static_source(decode(raw))
            except PaperError:
                continue
            if "\\documentclass" in text:
                found.append(path)
    return found


def _candidates(kind: str, name: str, source: str, mains: Iterable[str]) -> list[str]:
    """Where a name can lie, in TeX's order: beside a main file, from the project's top folder,
    and last beside the source that names it."""
    extensions = {
        "input": (".tex",),
        "include": (".tex",),
        "bibliography": (".bib",),
        "addbibresource": (".bib",),
        "includegraphics": (".pdf", ".png", ".jpg", ".jpeg", ".eps"),
        "documentclass": (".cls",),
        "usepackage": (".sty",),
    }[kind]
    names = [name] if PurePosixPath(name).suffix else [name + suffix for suffix in extensions]
    folders = list(dict.fromkeys(PurePosixPath(main).parent for main in mains))
    around = [folder for folder in folders if PurePosixPath(source).is_relative_to(folder)] or folders
    paths = [str(folder / x) for folder in (*around, PurePosixPath()) for x in names]
    paths += [str(PurePosixPath(source).parent / x) for x in names]
    result = []
    for value in dict.fromkeys(paths):
        try:
            result.append(relative(value))
        except PaperError:
            continue
    return result


def _private_json(path: Path, value: Mapping[str, Any]) -> None:
    with _open_root(path.parent) as descriptor:
        _write(descriptor, path.name, canonical(value))


def _read_json(path: Path) -> dict:
    with _open_root(path.parent) as descriptor:
        return json.loads(_read(descriptor, path.name))


def edit_preview(project: NotebookProject, params: dict) -> dict:
    path = relative(params["path"])
    before = read_file(project, path)
    previous = decode(before)
    if "base_digest" in params and params["base_digest"] != digest(before):
        raise PaperError("stale source draft")
    after = params["text"]
    if not isinstance(after, str) or len(after.encode()) > _MAX_SOURCE:
        raise PaperError("paper edit limit")
    body = {
        "project": project.read().project_id,
        "path": path,
        "before": digest(before),
        "after": digest(after.encode()),
    }
    return {
        **body,
        "before_text": previous,
        "after_text": after,
        "approval_digest": digest(canonical(body)),
    }


def edit(project: NotebookProject, state: Path, params: dict) -> dict:
    preview = edit_preview(project, params)
    if preview["approval_digest"] != params["approval_digest"]:
        raise PaperError("stale source edit preview")
    edit_id = preview["approval_digest"]
    receipt = state / ("edit-" + edit_id + ".json")
    _private_json(receipt, {**preview, "state": "pending"})
    with directory(project, preview["path"]) as (descriptor, filename):
        _write(
            descriptor,
            filename,
            preview["after_text"].encode(),
            expected=preview["before_text"].encode(),
        )
    _private_json(receipt, {**preview, "state": "applied", "completed_at_ns": time.time_ns()})
    return {"edit_id": edit_id, "path": preview["path"], "sha256": preview["after"]}


def undo(project: NotebookProject, state: Path, params: dict) -> dict:
    record = _read_json(state / ("edit-" + require_id(params["edit_id"]) + ".json"))
    if record["project"] != project.read().project_id:
        raise PaperError("foreign paper edit")
    with directory(project, record["path"]) as (descriptor, filename):
        _write(
            descriptor,
            filename,
            record["before_text"].encode(),
            expected=record["after_text"].encode(),
        )
    receipt = state / ("edit-" + params["edit_id"] + ".json")
    _private_json(receipt, {**record, "state": "undone", "completed_at_ns": time.time_ns()})
    return {"path": record["path"], "sha256": record["before"]}


def _record_path(state: Path, path: str) -> Path:
    from .notebook_paper_evidence import _record_path as _path

    return _path(state, path)


def evidence_snippet(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_evidence import evidence_snippet as _snippet

    return _snippet(project, params)


def evidence_consistency(project: NotebookProject, path: str, text: str) -> dict[str, Any]:
    from .notebook_paper_evidence import evidence_consistency as _consistency

    return _consistency(project, path, text)


def manuscript_preview(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_evidence import manuscript_preview as _preview

    return _preview(project, params)


def manuscript(project: NotebookProject, state: Path, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_evidence import manuscript as _manuscript

    return _manuscript(project, state, params)


def citations(project: NotebookProject, state: Path, path: str) -> dict[str, Any]:
    from .notebook_paper_evidence import citations as _citations

    return _citations(project, state, path)


def manuscript_checks(
    project: NotebookProject, state: Path, reachable: set[str], inputs: dict[str, str]
) -> list[dict[str, Any]]:
    from .notebook_paper_evidence import manuscript_checks as _checks

    return _checks(project, state, reachable, inputs)


def insert_preview(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_insert import insert_preview as _insert_preview

    return _insert_preview(project, params)


def insert_apply(project: NotebookProject, state: Path, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_insert import insert_apply as _insert_apply

    return _insert_apply(project, state, params)


def bib_search(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_bib import bib_search as _bib_search

    return _bib_search(project, params)


def bib_cite(project: NotebookProject, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_bib import bib_cite as _bib_cite

    return _bib_cite(project, params)


def audit_manuscript(
    project: NotebookProject, owner: Path, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    from .notebook_paper_audit import audit_manuscript as _audit

    return _audit(project, owner, params)


def trace_evidence(
    project: NotebookProject, owner: Path, params: dict[str, Any]
) -> dict[str, Any]:
    from .notebook_paper_trace import trace_evidence as _trace

    return _trace(project, owner, params)


def detect_engines(*, probe: bool = True) -> dict[str, Any]:
    from .notebook_paper_build import detect_engines as _detect

    return _detect(probe=probe)


def prism_import(project: NotebookProject, state: Path, params: dict[str, Any]) -> dict[str, Any]:
    from .notebook_paper_prism import import_prism_zip as _import

    return _import(project, state, params)


def prism_status(
    project: NotebookProject, state: Path, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    from .notebook_paper_prism import prism_status as _status

    return _status(project, state, params)


def synctex_forward(
    project: NotebookProject, state: Path, params: dict[str, Any]
) -> dict[str, Any]:
    from .notebook_paper_prism import synctex_forward as _forward

    return _forward(project, state, params)


def synctex_inverse(
    project: NotebookProject, owner: Path, params: dict[str, Any]
) -> dict[str, Any]:
    from .notebook_paper_prism import synctex_inverse as _inverse

    return _inverse(project, owner, params)


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    if action == "inspect":
        from .notebook_paper_build import unsafe_names

        result = inspect(project, params.get("root"))
        result["unsafe_names"] = unsafe_names(item["path"] for item in result["files"])
        state = owner_state(project, owner, create=False)
        result["manuscripts"] = [
            item["path"]
            for item in result["files"]
            if item["path"].endswith(".tex") and _record_path(state, item["path"]).is_file()
        ]
        return result
    if action == "macros":
        return {"sources": macro_sources(project)}
    if action == "search":
        return _search(project, params["query"])
    if action == "read":
        path = relative(params["path"])
        raw = read_file(project, path)
        text = decode(raw)
        payload: dict[str, Any] = {"path": path, "text": text, "sha256": digest(raw)}
        if path.lower().endswith(".tex"):
            payload["evidence_consistency"] = evidence_consistency(project, path, text)
            payload["sections"] = [
                {"line": line, "title": title} for line, title in section_titles(raw)
            ]
        return payload
    if action == "evidence_snippet":
        return evidence_snippet(project, params)
    if action == "insert_preview":
        return insert_preview(project, params)
    if action == "bib_search":
        return bib_search(project, params)
    if action == "bib_cite":
        return bib_cite(project, params)
    if action == "audit":
        return audit_manuscript(project, owner, params)
    if action == "trace_evidence":
        return trace_evidence(project, owner, params)
    if action == "prism_status":
        return prism_status(project, owner_state(project, owner, create=False), params)
    if action == "synctex_forward":
        return synctex_forward(project, owner_state(project, owner, create=False), params)
    if action == "synctex_inverse":
        return synctex_inverse(project, owner, params)
    if action == "engines":
        probe = params.get("probe", True)
        if type(probe) is not bool:
            raise PaperError("invalid probe flag")
        return detect_engines(probe=probe)
    if action == "edit_preview":
        return edit_preview(project, params)
    if action == "manuscript_preview":
        return manuscript_preview(project, params)
    state = owner_state(project, owner)
    if action == "prism_import":
        return prism_import(project, state, params)
    if action == "edit":
        return edit(project, state, params)
    if action == "insert_apply":
        return insert_apply(project, state, params)
    if action == "undo":
        return undo(project, state, params)
    if action == "manuscript":
        return manuscript(project, state, params)
    if action == "citations":
        return citations(project, state, params["path"])
    from .notebook_paper_build import dispatch

    return dispatch(project, state, action, params)
