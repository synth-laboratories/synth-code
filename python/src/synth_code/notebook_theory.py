"""Explicit, local Lean checks and correspondence review (SUB-880/881)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import asdict
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from synth_code import notebook_conjecture, notebook_runtime
from synth_code.notebook_conjecture import DeclarationRole
from synth_code.notebook_evidence import EvidenceRelation, EvidenceStore, claim_digest
from synth_code.notebook_lean_check import (
    CheckOutcome,
    CheckRequest,
    CheckStatus,
    LeanInputs,
    Refusal,
    run_check,
)
from synth_code.notebook_lean_project import (
    CompiledIdentity,
    LeanProject,
    LeanProjectError,
    compiled_identity,
    find_module,
    module_digest,
    open_project,
    visible_roots,
)
from synth_code.notebook_lean_setting import validate_lean_project
from synth_code.notebook_lean_toolchain import (
    LeanToolchainError,
    installed_lean,
    library_build,
)
from synth_code.notebook_lean_worker import runtime_digest as _runtime_digest
from synth_code.notebook_lock import let_go
from synth_code.notebook_outline import block_metadata
from synth_code.notebook_project import (
    Block,
    NotebookProject,
    ProjectSnapshot,
    _read,
    _write,
)
from synth_code.notebook_theory_epistemic import (
    STANDARD_AXIOMS,
    AxiomState,
    CompileState,
    CorrespondenceState,
    QuestionScopeState,
    claim_block,
    claim_changed,
    epistemic_summary,
    review_stale,
)
from synth_code.notebook_theory_nav import handle_nav
from synth_code.notebook_theory_source import (
    TheoryError,
    declarations,
    imported_modules,
    local_modules,
    locate,
    module_name,
    module_root,
    read_sources,
)

from .limits import LIMITS

__all__ = [
    "AxiomState",
    "CompileState",
    "CorrespondenceState",
    "QuestionScopeState",
    "TheoryError",
    "handle",
]

_MAX_RECEIPTS = LIMITS.notebook_theory_max_receipts
_AXIOMS = STANDARD_AXIOMS
_DIGEST = re.compile(r"[a-f0-9]{64}")
_TIMEOUT_SECONDS_DEFAULT = LIMITS.notebook_theory_timeout_seconds_default
_TIMEOUT_SECONDS_MAX = LIMITS.notebook_theory_timeout_seconds_max


class Readiness(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    TOOLCHAIN_MISMATCH = "toolchain_mismatch"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _require(params: dict, key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise TheoryError(f"missing {key}")
    return value


def _owner(project: NotebookProject, owner: Path) -> Path:
    root = project.root.resolve(strict=True)
    owner = owner.absolute()
    if (
        owner.resolve(strict=True) != owner
        or root.is_relative_to(owner)
        or owner.is_relative_to(root)
    ):
        raise TheoryError("expected separate private owner directory")
    metadata = owner.stat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise TheoryError("expected private owner directory")
    return owner


def _relation(claim: Block | None, target: dict) -> EvidenceRelation:
    """What a check of TARGET says about CLAIM: a linked counterexample speaks against it."""
    links = block_metadata(claim).get("declaration_links", []) if claim is not None else []
    against = (target["file"], target["name"], DeclarationRole.COUNTEREXAMPLE)
    if any((link["file"], link["name"], link["role"]) == against for link in links):
        return EvidenceRelation.CONTRARY
    return EvidenceRelation.SUPPORTING


def _tool(owner: Path, selected: str | None) -> tuple[Path, str] | None:
    configured = os.environ.get("SYNTH_NOTEBOOK_LEAN")
    if configured is None:
        descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            config = owner / "lean-tool.json"
            if config.exists():
                configured = json.loads(_read(descriptor, "lean-tool.json"))["lean_path"]
        finally:
            os.close(descriptor)
    if not configured:
        return None
    binary = installed_lean(Path(configured), Path.home() / ".elan")
    if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    if selected is not None and Path(selected).resolve() != binary.resolve():
        raise TheoryError("requested Lean executable differs from trusted configuration")
    binary = binary.resolve(strict=True)
    return binary, _runtime_digest(binary)


def _lean_project(project: NotebookProject, owner: Path) -> LeanProject | None:
    configured = notebook_runtime.load_toolchain_config(owner).lean_project
    if configured is None:
        return None
    path = validate_lean_project(
        Path(configured), forbidden_roots=(project.root, owner)
    )
    return open_project(path)


def _inputs(project: NotebookProject, params: dict, lean_project: LeanProject | None) -> LeanInputs:
    """An explicit dependency list is used as given; otherwise local imports decide."""
    file = _require(params, "file")
    dependencies = params.get("dependencies")
    if dependencies is None:
        dependencies = list(local_modules(project.root, file).dependencies)
    if not isinstance(dependencies, list):
        raise TheoryError("dependencies must be selected relative paths")
    files = read_sources(project.root, file, dependencies)
    folder = module_root(project.root, file)
    names = [module_name(folder, path) for path in files]
    roots = visible_roots(lean_project, names) if lean_project else ()
    return LeanInputs(files, (*dependencies, file), folder, roots)


def _library_modules(inputs: LeanInputs) -> dict[str, str]:
    """Content digest of each compiled library module that the sources import directly."""
    found = {}
    for data in inputs.files.values():
        for module in imported_modules(data):
            compiled = find_module(inputs.compiled_roots, module)
            if compiled is not None and module not in found:
                found[module] = module_digest(compiled)
    return dict(sorted(found.items()))


def _project_identity(
    lean_project: LeanProject, compiled: CompiledIdentity, inputs: LeanInputs
) -> dict:
    return {
        "path": str(lean_project.path),
        "lean_toolchain": lean_project.pin,
        "manifest_sha256": lean_project.manifest_sha256,
        "roots": [str(root.relative_to(lean_project.path)) for root in inputs.compiled_roots],
        "compiled_files": compiled.files,
        # Path, size and modification time of every compiled file. Not a content digest.
        "compiled_stat_sha256": compiled.stat_sha256,
        "imported_module_sha256": _library_modules(inputs),
    }


def _toolchain(executable: Path, lean_project: LeanProject, compiled: CompiledIdentity) -> dict:
    """Compiled modules load only in the exact Lean build that wrote them."""
    selected = library_build(executable)
    return {
        "selected": selected.version,
        "required": lean_project.release or compiled.build.version,
        "compiled_with": compiled.build.version,
        "matches": selected == compiled.build and lean_project.release in (None, selected.version),
    }


def _project_change(identity: dict) -> str | None:
    """What differs from the reviewed Lean project, or None when it is the same."""
    try:
        current = open_project(Path(identity["path"]))
        compiled = compiled_identity(current)
    except (LeanProjectError, LeanToolchainError) as exc:
        return f"Lean project unreadable after check: {exc}"
    unchanged = (
        current.pin == identity["lean_toolchain"]
        and current.manifest_sha256 == identity["manifest_sha256"]
        and compiled.stat_sha256 == identity["compiled_stat_sha256"]
    )
    return None if unchanged else "Lean project changed during check"


def _preview(
    project: NotebookProject, owner: Path, params: dict
) -> tuple[dict, LeanInputs, Path | None]:
    snapshot = project.read()
    block = _require(params, "block_id")
    claim = claim_block(snapshot, block)
    if claim is None:
        raise TheoryError("unknown claim block")
    file, name = _require(params, "file"), _require(params, "name")
    lean_project = _lean_project(project, owner)
    inputs = _inputs(project, params, lean_project)
    declaration = locate(file, inputs.files[file], name)
    if declaration.kind not in {"theorem", "lemma"}:
        raise TheoryError("formal target must be a theorem or lemma")
    if params.get("expected_source_digest", declaration.source_digest) != declaration.source_digest:
        raise TheoryError("file changed since declaration selection")
    if "expected_statement" in params and params["expected_statement"] != declaration.statement:
        raise TheoryError("statement changed since selection")
    timeout = params.get("timeout_seconds", _TIMEOUT_SECONDS_DEFAULT)
    if type(timeout) is not int or not 1 <= timeout <= _TIMEOUT_SECONDS_MAX:
        raise TheoryError("timeout outside supported bounds")
    allowed = params.get("allowed_axioms", sorted(_AXIOMS))
    if not isinstance(allowed, list) or not all(isinstance(item, str) for item in allowed):
        raise TheoryError("invalid axiom policy")
    if set(allowed) - _AXIOMS:
        raise TheoryError("axiom policy cannot approve custom or placeholder axioms")
    tool = _tool(owner, params.get("lean_path"))
    executable, tool_digest = tool if tool else (None, None)
    if executable is not None:
        runtime = executable.parent.parent
        if (
            runtime.is_relative_to(project.root)
            or project.root.is_relative_to(runtime)
            or owner.is_relative_to(runtime)
        ):
            raise TheoryError("Lean runtime overlaps private state")
    compiled = compiled_identity(lean_project) if lean_project else None
    toolchain = (
        _toolchain(executable, lean_project, compiled)
        if executable and lean_project and compiled
        else None
    )
    preview = {
        "action_id": params.get("action_id"),
        "project_id": snapshot.project_id,
        "project_revision": snapshot.revision,
        "block_id": block,
        "claim": claim.text,
        "claim_digest": claim_digest(claim),
        "target": {**asdict(declaration), "dependencies": list(declaration.dependencies)},
        "source_digests": {path: _digest(data) for path, data in inputs.files.items()},
        "dependencies": list(inputs.order[:-1]),
        "module_root": inputs.module_root,
        "tool": str(executable) if executable else None,
        "tool_digest": tool_digest,
        "toolchain": toolchain,
        "lean_project": _project_identity(lean_project, compiled, inputs)
        if lean_project and compiled
        else None,
        "timeout_seconds": timeout,
        "allowed_axioms": sorted(set(allowed)),
        "options": ["--root=staging", "-t 0", "-j 1", "explicit-sources", "sandbox-exec"],
    }
    if preview["action_id"] is not None and (
        not isinstance(preview["action_id"], str) or not 1 <= len(preview["action_id"]) <= LIMITS.notebook_action_id_chars_max
    ):
        raise TheoryError("invalid action identity")
    preview["approval_digest"] = _digest(_json(preview))
    preview["readiness"] = str(_readiness(executable, toolchain))
    return preview, inputs, executable


def _readiness(executable: Path | None, toolchain: dict | None) -> Readiness:
    if executable is None:
        return Readiness.UNAVAILABLE
    if toolchain is not None and not toolchain["matches"]:
        return Readiness.TOOLCHAIN_MISMATCH
    return Readiness.AVAILABLE


def _execute(preview: dict, inputs: LeanInputs, executable: Path | None, owner: Path) -> dict:
    if executable is None:
        return CheckOutcome(CheckStatus.UNAVAILABLE).to_record()
    toolchain = preview["toolchain"]
    if _readiness(executable, toolchain) is Readiness.TOOLCHAIN_MISMATCH:
        detail = (
            f"Lean project needs Lean {toolchain['required']} "
            f"(compiled with {toolchain['compiled_with']}); selected Lean is "
            f"{toolchain['selected']}"
        )
        refusal = Refusal("lean_toolchain_mismatch", detail)
        return CheckOutcome(CheckStatus.REFUSED, detail, refusal=refusal).to_record()
    return run_check(
        CheckRequest(
            inputs=inputs,
            target=preview["target"]["name"],
            executable=executable,
            owner=owner,
            cancel=_stop_path(owner, preview["project_id"], preview["approval_digest"]),
            timeout_seconds=preview["timeout_seconds"],
            allowed_axioms=frozenset(preview["allowed_axioms"]),
        )
    ).to_record()


def _stop_path(owner: Path, project_id: str, receipt_id: str) -> Path:
    return owner / ("cancel-lean-" + _digest(_json([project_id, receipt_id])))


def _cancel(project: NotebookProject, owner: Path, params: dict) -> dict:
    """Order cancellation against both reservation and final receipt publication."""
    receipt_id = _require(params, "receipt_id")
    if not _DIGEST.fullmatch(receipt_id):
        raise TheoryError("invalid receipt identity")
    project_id = project.read().project_id
    marker = _stop_path(owner, project_id, receipt_id)
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        filename = f"theory-{receipt_id}.json"
        record = None
        if (owner / filename).is_file():
            record = _load(owner, receipt_id, project_id)
            if record["status"] != "in_doubt":
                return {"receipt_id": receipt_id, "status": record["status"]}
        else:
            # Rechecking the pinned toolchain can outlast a quick Cancel click.
            # Match the actual preview before recording that early cancellation.
            preview = dict(params.get("preview", {}))
            preview.pop("readiness", None)
            if (
                preview.pop("approval_digest", None) != receipt_id
                or preview.get("project_id") != project_id
                or _digest(_json(preview)) != receipt_id
            ):
                raise TheoryError("no matching proof check")
            if (
                sum(name.startswith("cancel-lean-") for name in os.listdir(descriptor))
                >= _MAX_RECEIPTS
            ):
                raise TheoryError("theory cancellation inventory limit")
        _write(descriptor, marker.name, b"cancelled\n")
        if record is not None:
            record.update(
                status="cancelled", diagnostics="Check cancelled", resolved_question=False
            )
            _write(descriptor, filename, _json(record))
        return {"receipt_id": receipt_id, "status": "cancelled"}
    finally:
        let_go(descriptor)


def _store(owner: Path, receipt_id: str, payload: dict, *, reserve: bool = False) -> bool:
    if not _DIGEST.fullmatch(receipt_id):
        raise TheoryError("invalid receipt identity")
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if reserve and (owner / f"theory-{receipt_id}.json").exists():
            return False
        if (
            len([name for name in os.listdir(descriptor) if name.startswith("theory-")])
            >= _MAX_RECEIPTS
            and not (owner / f"theory-{receipt_id}.json").is_file()
        ):
            raise TheoryError("theory receipt inventory limit")
        marker = _stop_path(owner, payload["preview"]["project_id"], receipt_id)
        if marker.exists():
            payload.update(
                status="cancelled", diagnostics="Check cancelled", resolved_question=False
            )
        _write(descriptor, f"theory-{receipt_id}.json", _json(payload))
        return True
    finally:
        let_go(descriptor)


def _load(owner: Path, receipt_id: str, project_id: str) -> dict:
    if not _DIGEST.fullmatch(receipt_id):
        raise TheoryError("invalid receipt identity")
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        record = json.loads(_read(descriptor, f"theory-{receipt_id}.json"))
    finally:
        os.close(descriptor)
    if record["preview"]["project_id"] != project_id or record["receipt_id"] != receipt_id:
        raise TheoryError("receipt outside project")
    return record


def _summary(record: dict) -> dict:
    return {key: value for key, value in record.items() if key != "source_snapshots"}


def _enrich(
    project: NotebookProject,
    snapshot: ProjectSnapshot,
    record: dict,
    *,
    source_cache: dict[str, str | None] | None = None,
) -> dict:
    item = _summary(record)
    epistemic, source_state, sources_changed = epistemic_summary(
        project, snapshot, record, source_cache=source_cache
    )
    preview = record["preview"]
    item["project_changed"] = preview["project_revision"] != snapshot.revision
    item["claim_changed"] = claim_changed(snapshot, preview)
    claim = claim_block(snapshot, preview["block_id"])
    item["evidence_relation"] = _relation(claim, preview["target"])
    item["sources_changed"] = sources_changed
    item["source_state"] = source_state
    item["epistemic_summary"] = epistemic
    return item


def _project_receipts(owner: Path, project_id: str) -> list[dict]:
    records: list[dict] = []
    for path in sorted(owner.glob("theory-*.json"))[:_MAX_RECEIPTS]:
        descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            record = json.loads(_read(descriptor, path.name))
        finally:
            os.close(descriptor)
        if record["preview"]["project_id"] == project_id:
            records.append(record)
    return records


def _latest_receipt(
    records: list[dict], *, file: str, name: str, block_id: str | None = None
) -> dict | None:
    matching = [
        record
        for record in records
        if record["preview"]["target"]["file"] == file
        and record["preview"]["target"]["name"] == name
        and (block_id is None or record["preview"]["block_id"] == block_id)
    ]
    if not matching:
        return None
    return max(matching, key=lambda item: str(item.get("created_at") or ""))


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Local trusted owner interface. Imported text has no authority to invoke it."""
    owner = _owner(project, owner)
    if action in {"nav", "workspace", "dependencies", "freshness", "obligations", "cascade_preview"}:
        snapshot = project.read()
        receipts = _project_receipts(owner, snapshot.project_id)
        return handle_nav(project, owner, receipts, action, params)
    if action == "cancel":
        return _cancel(project, owner, params)
    if action == "save_notes":
        return notebook_conjecture.handle(project, action, params)
    if action == "notes":
        result = notebook_conjecture.handle(project, action, params)
        snapshot = project.read()
        records = _project_receipts(owner, snapshot.project_id)
        cache: dict[str, str | None] = {}
        enriched_links = []
        for link in result["links"]:
            latest = _latest_receipt(
                records, file=link["file"], name=link["name"], block_id=result["block_id"]
            )
            epistemic, _, _ = epistemic_summary(
                project,
                snapshot,
                latest,
                block_id=result["block_id"],
                file=link["file"],
                name=link["name"],
                link_role=link["role"],
                link_state=link["state"],
                source_cache=cache,
            )
            enriched_links.append(
                {
                    **link,
                    "receipt_id": latest["receipt_id"] if latest else None,
                    "epistemic_summary": epistemic,
                }
            )
        return {**result, "links": enriched_links}
    if action == "declarations":
        file = _require(params, "file")
        sources = read_sources(project.root, file, [])
        return {"declarations": [asdict(item) for item in declarations(file, sources[file])]}
    if action == "local_modules":
        found = local_modules(project.root, _require(params, "file"))
        return {**asdict(found), "dependencies": list(found.dependencies)}
    if action == "resolve":
        file, name = _require(params, "file"), _require(params, "name")
        sources = read_sources(project.root, file, [])
        decl = asdict(locate(file, sources[file], name))
        snapshot = project.read()
        block_id = params.get("block_id") if isinstance(params.get("block_id"), str) else None
        records = _project_receipts(owner, snapshot.project_id)
        latest = _latest_receipt(records, file=file, name=name, block_id=block_id)
        epistemic, _, _ = epistemic_summary(
            project, snapshot, latest, block_id=block_id, file=file, name=name
        )
        decl["receipt_id"] = latest["receipt_id"] if latest else None
        decl["epistemic_summary"] = epistemic
        return decl
    if action in {"preview", "check"}:
        preview, inputs, executable = _preview(project, owner, params)
        if action == "preview":
            return preview
        if params.get("approval_digest") != preview["approval_digest"]:
            raise TheoryError("stale or missing explicit approval")
        receipt_id = preview["approval_digest"]
        snapshot = project.read()
        if (owner / f"theory-{receipt_id}.json").exists():
            return _enrich(project, snapshot, _load(owner, receipt_id, preview["project_id"]))
        record = {
            "receipt_id": receipt_id,
            "preview": preview,
            "status": "in_doubt",
            "resolved_question": False,
            "review": None,
            "review_history": [],
            "created_at": datetime.now(UTC).isoformat(),
            "source_snapshots": {path: data.decode("utf-8") for path, data in inputs.files.items()},
        }
        if not _store(owner, receipt_id, record, reserve=True):
            return _enrich(project, snapshot, _load(owner, receipt_id, preview["project_id"]))
        if record["status"] == "cancelled":
            return _enrich(project, snapshot, record)
        start = time.monotonic()
        result = _execute(preview, inputs, executable, owner)
        stop = _stop_path(owner, preview["project_id"], receipt_id)
        if (
            executable is not None
            and not stop.exists()
            and _runtime_digest(executable) != preview["tool_digest"]
        ):
            result["status"] = "unconfirmed"
            result["diagnostics"] += "\nLean runtime identity changed during check"
        lean_project = preview["lean_project"]
        if lean_project is not None and not stop.exists() and (change := _project_change(lean_project)):
            result["status"] = "unconfirmed"
            result["diagnostics"] += f"\n{change}"
        record.update(result)
        record["elapsed_seconds"] = round(time.monotonic() - start, 3)
        record["completed_at"] = datetime.now(UTC).isoformat()
        _store(owner, receipt_id, record)
        return _enrich(project, project.read(), record)
    snapshot = project.read()
    if action == "list":
        cache = {}
        return {
            "receipts": [
                _enrich(project, snapshot, record, source_cache=cache)
                for record in _project_receipts(owner, snapshot.project_id)
            ]
        }
    if action in {"get", "review", "reopen", "pin"}:
        identifier = _require(params, "receipt_id")
        record = _load(owner, identifier, snapshot.project_id)
        if action == "reopen":
            path = _require(params, "file")
            content = record["source_snapshots"].get(path)
            if content is None or _digest(content.encode()) != record["preview"][
                "source_digests"
            ].get(path):
                raise TheoryError("historical source unavailable or damaged")
            return {"file": path, "source": content, "digest": _digest(content.encode())}
        if action == "pin":
            if record["status"] != "checked":
                raise TheoryError("only a checked target may be pinned as formal evidence")
            selected = record["preview"]
            target = selected["target"]
            if claim_changed(snapshot, selected):
                raise TheoryError("claim changed since the check")
            sources = read_sources(project.root, target["file"], selected["dependencies"])
            if any(
                _digest(data) != selected["source_digests"][path] for path, data in sources.items()
            ):
                raise TheoryError("source changed since the check")
            pins = EvidenceStore(project)
            author = _require(params, "author")
            review = record.get("review")
            judgment = "Correspondence review pending"
            if review and not review_stale(snapshot, record):
                said = {key: value for key, value in review.items() if key != "claim_digest"}
                judgment = _json(said).decode()
            relation = _relation(claim_block(snapshot, selected["block_id"]), target)
            method = f"{record['compiler_version']}, receipt {identifier}"
            previous = next(
                (
                    pin
                    for pin in reversed(pins.pins())
                    if pin.run_id == identifier
                    and pin.kind == "formal"
                    and pin.method == method
                    and pin.block_id == selected["block_id"]
                    and pin.source_digest == target["source_digest"]
                ),
                None,
            )
            if previous and previous.withdrawn:
                raise TheoryError("prior evidence withdrawn")
            if previous and (previous.review, previous.author, previous.relation) == (
                judgment,
                author,
                relation,
            ):
                return asdict(previous)
            evidence = pins.promote(
                selected["block_id"],
                source_path=target["file"],
                locator=f"line {target['line']} · {target['name']}",
                author=author,
                kind="formal",
                method=method,
                evidence_id=previous.evidence_id if previous else None,
                expected_revision=previous.revision if previous else None,
                outcome="Checked selected declaration; parent question independent",
                inputs=selected["dependencies"],
                relation=relation,
                run_id=identifier,
                review=judgment,
                expected_inputs=tuple(
                    (path, selected["source_digests"][path]) for path in selected["dependencies"]
                ),
                expected_source_digest=target["source_digest"],
                expected_project_revision=snapshot.revision,
            )
            if any(digest != selected["source_digests"][path] for path, digest in evidence.inputs):
                pins.withdraw(evidence.evidence_id, evidence.revision)
                raise TheoryError("dependency changed during evidence promotion")
            return asdict(evidence)
        if action == "review":
            if record["status"] != "checked":
                raise TheoryError("check target before correspondence review")
            correspondence = _require(params, "correspondence")
            if correspondence not in {"agrees", "disagrees", "uncertain"}:
                raise TheoryError("unknown correspondence judgment")
            claim = claim_block(snapshot, record["preview"]["block_id"])
            if claim is None:
                raise TheoryError("unknown claim block")
            record["review"] = {
                "author": _require(params, "author"),
                "correspondence": correspondence,
                "rationale": _require(params, "rationale"),
                "reviewed_at": datetime.now(UTC).isoformat(),
                "claim_digest": claim_digest(claim),
            }
            record.setdefault("review_history", []).append(record["review"])
            _store(owner, identifier, record)
        return _enrich(project, snapshot, record)
    raise TheoryError("unknown theory action")
