"""Selected revision preview, offline export, immutable open and attributed derivative."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from . import notebook_receipts
from .notebook_conjecture import validate_notes
from .notebook_evidence import EvidenceStore
from .notebook_frozen_view import FROZEN_PREFIX, FrozenError, FrozenErrorCode, FrozenStage, format_time, frozen_time
from .notebook_handoff_archive import (
    archive_bytes,
    publish_bytes,
    read_selected,
)
from .notebook_handoff_export import (
    _GRAPH,
    _ID,
    _MACHINE,
    _MARKDOWN,
    _PDF_METADATA,
    _PROVENANCE,
    _QUESTION_CORE,
    _QUESTION_EXTRA,
    _RESERVED,
    _SCOPE,
    _SECRET,
    _SHA,
    _TEXT_SUFFIXES,
    HandoffError,
    _artifact,
    _derive,
    _digest,
    _inspect,
    _install_directory,
    _json,
    _load,
    _materialize,
    _pages,
    _privacy_issues,
    _question_fields,
    _restore_pages,
    _safe_pdf,
    _safe_png,
    _scope_digest,
    _token,
)
from .notebook_links import NotebookLinks, plain_annotation
from .notebook_package import (
    ARTIFACT_BYTES_MAX,
    PACKAGE_BYTES_MAX,
    _path,
    _read,
    revision_digest,
    validate_package,
)
from .notebook_project import NotebookProject, _open_root, new_id
from .notebook_view_freeze import decode_choices, freeze, opened_views

__all__ = [
    "_GRAPH", "_ID", "_MACHINE", "_MARKDOWN", "_PDF_METADATA", "_PROVENANCE",
    "_RESERVED", "_SECRET", "_SHA", "_TEXT_SUFFIXES", "HandoffError",
    "_artifact", "_derive", "_digest", "_inspect", "_install_directory",
    "_json", "_load", "_materialize", "_pages", "_privacy_issues",
    "_question_fields", "_restore_pages", "_safe_pdf", "_safe_png",
    "_scope_digest", "_token", "handle",
]


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Dispatch a local, explicit handoff operation with JSON-compatible output."""
    _owner(project, owner)
    if action == "preview":
        return _preview(project, owner, params)
    if action == "export":
        return _export(project, owner, params)
    if action == "cancel":
        token = _token(params["token"])
        (owner / f"preview-{token}.json").unlink(missing_ok=True)
        return {"cancelled": True}
    if action == "inspect":
        return _inspect(owner, Path(params["source"]), retain=False)
    if action == "open":
        return _inspect(
            owner,
            Path(params["source"]),
            retain=True,
            expected_revision=params.get("expected_revision"),
        )
    if action == "derive":
        return _derive(owner, params)
    if action == "parent":
        parent = _provenance(project, owner, project.read().project_id)
        if not parent:
            return {"parent": None}
        retained = owner / f"revision-{parent['revision']}.zip"
        if retained.is_file():
            info = _inspect(owner, retained, retain=False, expected_revision=parent["revision"])
            return {"parent": {**info, "retained": True}}
        return {
            "parent": {
                "manifest": parent,
                "revision": parent["revision"],
                "retained": False,
                "receipts": _local_receipts(project, parent),
            }
        }
    if action in {"artifact", "trace"}:
        revision = params.get("revision")
        if not isinstance(revision, str) or not _SHA.fullmatch(revision):
            raise HandoffError("invalid revision digest")
        manifest, files = _load(owner, owner / f"revision-{revision}.zip")
        if manifest["revision"] != revision:
            raise HandoffError("retained revision changed")
        if action == "trace":
            return notebook_receipts.trace(manifest, files, params["claim_id"], params["point_id"])
        return _artifact(manifest, files, params["path"])
    if action == "preview_artifact":
        manifest, files = _reviewed_files(project, owner, _token(params["token"]))
        return _artifact(manifest, files, params["path"])
    raise HandoffError("unsupported handoff action")


def _owner(project: NotebookProject, owner: Path) -> None:
    if not owner.is_absolute() or owner.resolve() != owner:
        raise HandoffError("owner directory must be absolute and free of symlinks")
    if (
        owner == project.root
        or owner.is_relative_to(project.root)
        or project.root.is_relative_to(owner)
    ):
        raise HandoffError("owner directory must be independent of project")
    try:
        info = owner.stat()
    except OSError as exc:
        raise HandoffError("owner directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise HandoffError("owner directory must be private 0700")


def _selected_ids(params: dict, field: str) -> set[str]:
    values = params.get(field, [])
    if not isinstance(values, list) or len(values) > 4096:
        raise HandoffError(f"invalid selection: {field}")
    if any(not isinstance(value, str) for value in values):
        raise HandoffError(f"invalid selection: {field}")
    result = set(values)
    if len(values) != len(result):
        raise HandoffError(f"duplicate selection: {field}")
    return result


def _annotations(
    block_id: str, metadata: dict, selected: dict[str, set[str]], omissions: list, markdown: list
) -> dict:
    """Copy only reviewed prose. No page lookups, source resolution or inherited grants."""
    retained = {}
    excluded = set()

    def prose(key: str, value: str) -> str:
        safe = plain_annotation(value)
        if safe != value:
            excluded.add("annotation references")
        if safe:
            markdown.append(f"  - **{key.replace('_', ' ').capitalize()}** {safe}")
        return safe

    if "question" in metadata:
        question = _question_fields(metadata["question"])
        for name in (*_QUESTION_CORE, *_QUESTION_EXTRA):
            if name in _QUESTION_EXTRA and block_id not in selected["question_detail_ids"]:
                if question[name]:
                    excluded.add("question details")
                question[name] = []
            else:
                question[name] = [prose(name, item) for item in question[name]]
        retained["question"] = question
    if "proof_notes" in metadata:
        fields = validate_notes(metadata["proof_notes"])
        chosen = {}
        for name, text in fields.items():
            if not text:
                continue
            selection = "proof_scope_ids" if name in _SCOPE else "proof_sketch_ids"
            if block_id in selected[selection]:
                chosen[name] = prose(name, text)
            else:
                excluded.add("proof scope and obligations" if name in _SCOPE else "proof sketch")
        if chosen:
            retained["proof_notes"] = validate_notes(chosen)
    if metadata.get("declaration_links"):
        excluded.add("live declaration links")
    for reason in sorted(excluded):
        identity = _digest(f"{block_id}:{reason}".encode())[:32]
        omissions.append({"id": "note-" + identity, "reason": reason + " omitted"})
        markdown.append(f"  - *{reason.capitalize()} omitted*")
    return retained


def _build(
    project: NotebookProject, owner: Path, params: dict
) -> tuple[dict, dict[str, bytes], list]:
    snapshot = project.read()
    block_ids = _selected_ids(params, "block_ids")
    annotations = {
        key: _selected_ids(params, key)
        for key in ("question_detail_ids", "proof_scope_ids", "proof_sketch_ids")
    }
    if any(not selected <= block_ids for selected in annotations.values()):
        raise HandoffError("annotation requires a selected block")
    paths = _selected_ids(params, "file_paths")
    evidence_revisions = _selected_ids(params, "evidence_revisions")
    choices = decode_choices(params.get("views", []))
    if not block_ids and not paths and not evidence_revisions and not choices:
        raise HandoffError("select at least one block, native file, evidence revision or view")
    files: dict[str, bytes] = {}
    artifact_ids: dict[str, str] = {}
    issues: list[dict] = []
    omissions = list(params.get("omissions", []))
    claims = list(params.get("claims", []))
    links = NotebookLinks(snapshot)
    if not block_ids <= links.blocks.keys():
        raise HandoffError("selected block is missing")
    selected_pages = {links.anchors[block_id].page_id for block_id in block_ids}
    selected_ids = block_ids | selected_pages

    def add(path: str, artifact_id: str, data: bytes) -> None:
        if path in files:
            raise HandoffError("duplicate selected artifact path")
        if len(data) > ARTIFACT_BYTES_MAX:
            raise HandoffError("artifact exceeds size limit")
        if sum(map(len, files.values())) + len(data) > PACKAGE_BYTES_MAX:
            raise HandoffError("package exceeds size limit")
        files[path] = data
        artifact_ids[path] = artifact_id

    graph_pages = []
    markdown = []
    for page in snapshot.pages:
        if page.id not in selected_pages:
            continue
        blocks = []
        markdown.append(f"## {page.title}")
        for block in page.blocks:
            if block.id not in block_ids:
                continue
            # Keep selected anchors. Replace references to excluded pages/blocks
            # without exposing their titles, hidden embed contents or identifiers.
            text = block.text
            bindings = {}
            for link in reversed(links.links_from(block.id)):
                if link.target is None or link.target.target_id not in selected_ids:
                    omission_id = "link-" + _digest(f"{block.id}:{link.start}".encode())[:32]
                    omissions.append({"id": omission_id, "reason": "linked content unavailable"})
                    text = (
                        text[: link.start]
                        + f"[Unavailable reference {omission_id}]"
                        + text[link.end :]
                    )
                elif link.kind == "page":
                    bindings[link.token] = link.target.target_id
            metadata = json.loads(block.metadata) if block.metadata else {}
            parent = metadata.get("parent_id")
            retained = {"parent_id": parent} if parent in block_ids else {}
            markdown.append(f"- {text}")
            retained.update(_annotations(block.id, metadata, annotations, omissions, markdown))
            if bindings:
                retained["notebook_links"] = bindings
            references = []
            for reference in block.references:
                if reference in selected_ids or reference in paths:
                    references.append(reference)
                else:
                    omission_id = "ref-" + _digest(f"{block.id}:{reference}".encode())[:32]
                    omissions.append({"id": omission_id, "reason": "referenced source unavailable"})
            blocks.append(
                {"id": block.id, "text": text, "references": references, "metadata": retained}
            )
        graph_pages.append({"id": page.id, "title": page.title, "blocks": blocks})
    if choices:
        for frozen in freeze(project, owner, snapshot, choices, frozen_time(params["frozen_at"])):
            add(frozen.path, frozen.artifact_id, frozen.data)
            markdown.extend(frozen.markdown)
    title = params.get("title", "Selected research")
    graph = {
        "schema": "synth.notebook-handoff.v1",
        "title": title,
        "pages": graph_pages,
        "source_project_revision": snapshot.revision,
    }
    add(_GRAPH, "notebook-graph", _json(graph))
    add(_MARKDOWN, "notebook-markdown", ("\n".join([f"# {title}", *markdown]) + "\n").encode())
    with _open_root(project.root) as root:
        for path in sorted(paths):
            _path(path)
            if path in _RESERVED or path.startswith(FROZEN_PREFIX):
                raise HandoffError("selected path reserved for exchange metadata")
            data = _read(root, project.root, path, ARTIFACT_BYTES_MAX)
            add(path, "file-" + _digest(path.encode())[:32], data)
    selected_blocks = {block["id"]: block for page in graph_pages for block in page["blocks"]}
    if evidence_revisions:
        evidence = EvidenceStore(project)
        pins = {pin.revision: pin for pin in evidence.pins()}
        if not evidence_revisions <= pins.keys():
            raise HandoffError("selected evidence revision is missing")
        for revision in sorted(evidence_revisions):
            pin = pins[revision]
            if pin.block_id not in block_ids or pin.withdrawn:
                raise HandoffError(
                    "selected evidence requires selected claim and nonwithdrawn revision"
                )
            payload = evidence.reopen(revision)
            source_ids = []
            omitted_ids = []
            if payload is None:
                omission_id = "source-" + revision
                omissions.append({"id": omission_id, "reason": "evidence file not pinned"})
                omitted_ids.append(omission_id)
            else:
                suffix = Path(pin.source_path).suffix.lower()
                source_ids.append("evidence-" + revision)
                add(f"notebook/evidence/{revision}{suffix}", source_ids[0], payload)
            for index, (path, digest) in enumerate(pin.inputs):
                if path not in files or _digest(files[path]) != digest:
                    omission_id = "input-" + _digest(f"{revision}:{index}".encode())[:32]
                    omissions.append({"id": omission_id, "reason": "evidence input unavailable"})
                    omitted_ids.append(omission_id)
            original_block = links.blocks[pin.block_id]
            portable = selected_blocks[pin.block_id]
            # A receipt can refer to earlier prose. Do not reintroduce hidden
            # link IDs in manifest statements after scrubbing the selected graph.
            current_text = pin.claim == original_block.text
            statement = portable["text"] if current_text else plain_annotation(pin.claim)
            scope = _scope_digest(portable["metadata"])
            scope_unavailable = scope != _scope_digest(json.loads(original_block.metadata or "{}"))
            if scope_unavailable:
                omission_id = "scope-" + revision
                omissions.append({"id": omission_id, "reason": "claim assumptions unavailable"})
                omitted_ids.append(omission_id)
            receipt = {
                "scope_digest": scope,
                "revision": revision,
                "evidence_id": pin.evidence_id,
                "block_id": pin.block_id,
                "source_digest": pin.source_digest,
                "locator": pin.locator,
                "kind": pin.kind,
                "method": pin.method,
                "author": pin.author,
                "outcome": pin.outcome,
                "relation": pin.relation,
                "status": str(evidence.status(pin)),
                "review": pin.review,
            }
            historical = _checked_target(pin, owner)
            if historical is not None:
                receipt["historical_check"] = historical
            for name in ("decision", "run_id", "trial_id", "empirical_grade"):
                if value := getattr(pin, name):
                    receipt[name] = value
            receipt_id = "receipt-" + revision
            add(f"notebook/evidence/{revision}.receipt.json", receipt_id, _json(receipt))
            claims.append(
                {
                    "id": "claim-" + revision,
                    "statement": statement,
                    "status": "checker_receipt" if historical is not None else "author_statement",
                    "required_evidence": [*source_ids, receipt_id],
                    "omitted_evidence": omitted_ids,
                }
            )
    provenance = _provenance(project, owner, snapshot.project_id)
    authors = params.get("authors", [])
    if not isinstance(authors, list):
        raise HandoffError("authors must be a list")
    parent = None
    if provenance:
        parent = provenance["revision"]
        authors = list(dict.fromkeys([*provenance["authors"], *authors]))
        selected_provenance = {
            key: provenance[key] for key in ("revision", "project_id", "authors", "rights")
        }
        add(_PROVENANCE, "notebook-provenance", _json(selected_provenance))
        # Preserve available original claim evidence only when both the claim
        # block and digest-matching original artifact are selected. Changed
        # statements are new author statements, never inherited checker credit.
        original_artifacts = {item["id"]: item for item in provenance["artifacts"]}
        anchor_map = _local_receipts(project, provenance)
        for original in provenance["claims"]:
            anchor = anchor_map.get(original["id"], {}).get("block_id", original["id"])
            if anchor not in selected_blocks or any(
                claim["id"] == original["id"] for claim in claims
            ):
                continue
            required = []
            unavailable = []
            for original_id in original["required_evidence"]:
                item = original_artifacts[original_id]
                if item["path"] in files and _digest(files[item["path"]]) == item["sha256"]:
                    required.append(artifact_ids[item["path"]])
                else:
                    unavailable.append(original_id)
            unavailable.extend(original["omitted_evidence"])
            omitted_evidence = []
            for unavailable_id in unavailable:
                omission_id = (
                    "inherited-"
                    + _digest(f"{parent}:{original['id']}:{unavailable_id}".encode())[:32]
                )
                omissions.append({"id": omission_id, "reason": "original evidence unavailable"})
                omitted_evidence.append(omission_id)
            portable = selected_blocks[anchor]
            expected_scope = anchor_map.get(original["id"], {}).get(
                "scope_digest", _scope_digest({})
            )
            current_scope = _scope_digest(json.loads(links.blocks[anchor].metadata or "{}"))
            unchanged = portable["text"] == original[
                "statement"
            ] and expected_scope == current_scope == _scope_digest(portable["metadata"])
            claims.append(
                {
                    "id": original["id"],
                    "statement": portable["text"],
                    "status": original["status"]
                    if unchanged and required and not unavailable
                    else "author_statement",
                    "required_evidence": required if unchanged else [],
                    "omitted_evidence": omitted_evidence,
                }
            )
    manifest = {
        "schema_version": 1,
        "project_id": snapshot.project_id,
        "parent_revision": parent,
        "authors": authors,
        "rights": params.get("rights", ""),
        "claims": claims,
        "omissions": omissions,
        "tool_requirements": params.get("tool_requirements", []),
        "artifacts": [
            {"id": artifact_ids[path], "path": path, "sha256": _digest(data)}
            for path, data in sorted(files.items())
        ],
    }
    manifest["revision"] = revision_digest(manifest)
    files["manifest.json"] = _json(manifest)
    for path, contents in sorted(files.items()):
        issues.extend(_privacy_issues(path, contents))
    with tempfile.TemporaryDirectory(prefix="handoff-validation-", dir=owner) as temporary:
        directory = Path(temporary)
        _materialize(directory, files)
        validate_package(directory)
    if project.read().revision != snapshot.revision:
        raise HandoffError("project changed during preview")
    return manifest, files, issues


def _checked_target(pin, owner):
    """Only a matching private checker receipt can label a promoted local claim."""
    if pin.kind != "formal" or not _SHA.fullmatch(pin.run_id):
        return None
    from .notebook_theory import TheoryError
    from .notebook_theory import _load as load_theory

    try:
        record = load_theory(owner, pin.run_id, pin.project_id)
    except (OSError, TheoryError):
        return None
    plan = record["preview"]
    target = plan["target"]
    if (
        record["status"] != "checked"
        or plan["block_id"] != pin.block_id
        or plan["claim"] != pin.claim
        or target["source_digest"] != pin.source_digest
        or target["file"] != pin.source_path
        or dict(pin.inputs)
        != {k: v for k, v in plan["source_digests"].items() if k != target["file"]}
    ):
        return None
    return {
        "receipt_id": pin.run_id,
        "name": target["name"],
        "line": target["line"],
        "statement": record["verified_statement"],
        "axioms": record["axioms"],
        "compiler": record["compiler_version"],
        "tool_digest": plan["tool_digest"],
        "created_at": record["created_at"],
        "resolved_question": False,
    }


def _local_receipts(project, parent):
    # A graph block may back multiple claims, each addressed by evidence digest.
    # Read only original handoff receipts and require their exact manifest hashes.
    data = {}
    total = 0
    with _open_root(project.root) as root:
        for artifact in parent["artifacts"]:
            name = artifact["path"]
            if not re.fullmatch(r"notebook/evidence/[0-9a-f]{64}\.receipt\.json", name):
                continue
            try:
                raw = _read(root, project.root, name, min(ARTIFACT_BYTES_MAX, PACKAGE_BYTES_MAX - total))
            except (OSError, ValueError):
                continue
            total += len(raw)
            data[name] = raw
    return notebook_receipts.summaries(parent, data)


def _provenance(project: NotebookProject, owner: Path, project_id: str) -> dict | None:
    path = owner / f"project-{_token(project_id)}.json"
    portable = project.notebook_root / _PROVENANCE
    if not path.exists() and not portable.exists():
        return None
    if portable.exists():
        with _open_root(project.notebook_root) as root:
            manifest = json.loads(_read(root, project.notebook_root, _PROVENANCE, 1024 * 1024))
    else:
        manifest = json.loads(read_selected(path, 1024 * 1024))
    if path.exists() and json.loads(read_selected(path, 1024 * 1024)) != manifest:
        raise HandoffError("derivative provenance differs from retained original")
    if (
        not _SHA.fullmatch(manifest["revision"])
        or revision_digest(manifest) != manifest["revision"]
    ):
        raise HandoffError("derivative provenance digest differs")
    return manifest


def _preview(project: NotebookProject, owner: Path, params: dict) -> dict:
    if "frozen_at" in params:
        raise FrozenError(FrozenErrorCode.TIME_GIVEN, FrozenStage.FREEZE, "the time of freezing is not a choice")
    if params.get("views"):
        # Export rebuilds from these parameters, so the time a person reviewed is the time that ships.
        params = {**params, "frozen_at": format_time(datetime.now(UTC))}
    manifest, files, issues = _build(project, owner, params)
    token = new_id()
    review = {
        "params": params,
        "revision": manifest["revision"],
        "file_digests": {path: _digest(data) for path, data in files.items()},
        "source_project": project.read().project_id,
    }
    if not issues:
        publish_bytes(owner / f"preview-{token}.json", _json(review))
    return {
        "token": token if not issues else None,
        "revision": manifest["revision"],
        "manifest": manifest,
        "issues": issues,
        "ready": not issues,
        "views": opened_views(files),
        "files": [
            {
                "path": path,
                "bytes": len(contents),
                "sha256": _digest(contents),
                "text": contents.decode("utf-8", errors="replace")
                if Path(path).suffix.lower() in _TEXT_SUFFIXES
                else None,
            }
            for path, contents in sorted(files.items())
        ],
    }


def _reviewed_files(
    project: NotebookProject, owner: Path, token: str
) -> tuple[dict, dict[str, bytes]]:
    preview_path = owner / f"preview-{token}.json"
    reviewed = json.loads(read_selected(preview_path, 8 * 1024 * 1024))
    if reviewed["source_project"] != project.read().project_id:
        raise HandoffError("preview belongs to a different project")
    manifest, files, issues = _build(project, owner, reviewed["params"])
    if (
        issues
        or manifest["revision"] != reviewed["revision"]
        or reviewed["file_digests"] != {path: _digest(data) for path, data in files.items()}
    ):
        raise HandoffError("selected bytes changed since preview")
    return manifest, files


def _export(project: NotebookProject, owner: Path, params: dict) -> dict:
    token = _token(params["token"])
    manifest, files = _reviewed_files(project, owner, token)
    preview_path = owner / f"preview-{token}.json"
    destination = Path(params["destination"])
    if destination.is_relative_to(owner):
        raise HandoffError("destination overlaps private state")
    with tempfile.TemporaryDirectory(prefix="handoff-export-", dir=owner) as temporary:
        archive = Path(temporary) / "revision.zip"
        archive_bytes(files, archive)
        content = read_selected(archive, PACKAGE_BYTES_MAX + 3 * 1024 * 1024)
        publish_bytes(destination, content)
    preview_path.unlink()
    return {
        "revision": manifest["revision"],
        "archive_sha256": _digest(content),
        "destination": str(destination),
    }
