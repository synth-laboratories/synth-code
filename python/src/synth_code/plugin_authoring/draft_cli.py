"""Scoped offline draft commands for the trusted local author CLI (SUB-1962).

Only the owner CLI accepts a thread binding. Model tool arguments cannot
select an identity. Grant identifiers travel on stdin and are never saved.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path

from .author_test import check_plugin_in_sandbox
from .cookbook import catalog, suggest
from .draft_resume import DraftBook, Recipe, check_context
from .kept import inspect_sample, materialize, review, try_archive
from .models import AuthoringError, AuthoringErrorCode, require_plugin_id

__all__ = ("run_draft", "run_try")
_REQUEST_MAX = 1024 * 1024


def run_try(args: Mapping[str, object]) -> int:
    if args.get("viewer_key") is not None or args["authorized"] is not True:
        raise AuthoringError(
            AuthoringErrorCode.EXECUTION_NOT_AUTHORIZED,
            "try",
            "Try requires the owner and --authorized",
        )
    try:
        result = try_archive(args["archive"], args["digest"], args["sample"])
    except (ValueError, OSError, TypeError, LookupError) as error:
        raise AuthoringError(AuthoringErrorCode.TEST_NOT_RUN, "try", str(error)[:256]) from error
    print(json.dumps(result, ensure_ascii=True))
    return 0


def run_draft(args: Mapping[str, object], workspace: Path, state: Path) -> int:
    from .. import notebook_access
    from ..notebook_grant_binding import NotebookGrantBinding
    from ..notebook_project import NotebookProject, ProjectError

    draft = require_plugin_id(str(args["draft_id"]))
    try:
        if args.get("viewer_key") is not None:
            raise PermissionError("owner session required")
        raw = sys.stdin.buffer.read(_REQUEST_MAX + 1)
        if len(raw) > _REQUEST_MAX:
            raise ValueError("request too large")
        request = json.loads(raw)
        keys = {"agent_id", "grant_id"}
        if args["draft_action"] == "save":
            keys.add("files")
        if args["draft_action"] == "suggest":
            keys.add("prompt")
        if type(request) is not dict or set(request) != keys:
            raise ValueError("invalid request fields")
        binding = NotebookGrantBinding(workspace, state, request["grant_id"], request["agent_id"])
        project = NotebookProject.open(binding.project_root)
        project_id = project.read().project_id
        # The host can serve several projects in one private owner directory.
        key = hashlib.sha256(json.dumps([str(workspace), project_id, draft]).encode()).hexdigest()

        def allowed(selected: str, action: str) -> bool:
            if selected != key or action not in {"read", "write"}:
                return False
            result = notebook_access.handle(
                project,
                binding.owner,
                "agent/plugin-draft",
                {
                    "agent_id": binding.agent_id,
                    "grant_id": binding.grant_id,
                    "target": f"plugin-draft:{draft}",
                    "permission": "read" if action == "read" else "propose",
                },
            )
            return result["project_id"] == project_id

        book = DraftBook(binding.owner, key, allowed=allowed)
        response, status = _command(book, args, request, workspace, state)
        print(json.dumps(response, ensure_ascii=True))
        return status
    except AuthoringError:
        raise
    except (PermissionError, notebook_access.AccessError, ProjectError, LookupError) as error:
        raise AuthoringError(
            AuthoringErrorCode.EXECUTION_NOT_AUTHORIZED, draft, "draft unavailable"
        ) from error
    except (OSError, sqlite3.Error) as error:
        raise AuthoringError(
            AuthoringErrorCode.STAGING_FAILED, draft, "draft storage unavailable"
        ) from error
    except (ValueError, TypeError, RecursionError) as error:
        raise AuthoringError(
            AuthoringErrorCode.VALIDATION_FAILED, draft, str(error)[:256]
        ) from error


def _required(args: Mapping[str, object], name: str) -> str:
    value = args[name]
    if not isinstance(value, str) or not value:
        raise ValueError(f"missing --{name.replace('_', '-')}")
    return value


def _command(
    book: DraftBook, args: Mapping[str, object], request: dict, workspace: Path, state: Path
) -> tuple[dict, int]:
    action = args["draft_action"]
    revision = args["revision"]
    if action == "suggest":
        return suggest(request["prompt"]), 0
    if action == "show":
        record, source = book.read(revision)
        return {
            "record": asdict(record),
            "files": source,
            "last_check": book.last_check(record.revision),
        }, 0
    if action == "diff":
        return {"diff": book.diff(_required(args, "base"), _required(args, "revision"))}, 0
    if action == "start":
        recipe, source, fixture = catalog(
            _required(args, "recipe"), _required(args, "objective_id")
        )
        base = None
    else:
        base = _required(args, "base" if action == "save" else "revision")
        record, source = book.read(base)
        recipe, _, fixture = catalog(record.recipe.recipe, record.recipe.objective_id)
        if action in {"check", "preview", "review", "keep"}:
            book.require_editor()
            verified, failed = book.preview(base, current=recipe, fixture=fixture)
            if failed:
                return {"revision": base, "verified": verified, "next_failure": failed}, 1
            if action != "review" and args["authorized"] is not True:
                raise PermissionError("explicit authorization required")
            with materialize(source, recipe, fixture) as folder:
                if action in {"review", "keep"}:
                    decision = _required(args, "approve_review") if action == "keep" else None
                    return review(
                        book,
                        record,
                        folder,
                        workspace,
                        owner_decision=decision,
                        export=args["export"] is True,
                        state=state,
                    ), 0
                if action == "preview":
                    book.require_editor()
                    selection = inspect_sample(folder, recipe, args["sample"])
                    book.require_editor()
                    return {"revision": base, **selection}, 0
                return _execute(book, base, folder, recipe)
        if type(request["files"]) is not dict:
            raise ValueError("expected files object")
        source = request["files"]
    updated = book.save(
        mutation=_required(args, "mutation"),
        base=base,
        current=recipe,
        fixture=fixture,
        files=source,
    )
    return {"record": asdict(updated)}, 1 if updated.fork else 0


def _execute(book: DraftBook, revision: str, folder: Path, recipe: Recipe) -> tuple[dict, int]:
    book.require_editor()
    result = check_plugin_in_sandbox(folder)
    book.require_editor()
    context = check_context()
    if (
        result.body.get("package_digest") != result.digest
        or result.body.get("plugin_id") != recipe.recipe
        or any(result.body.get(key) != value for key, value in context.items())
    ):
        raise ValueError("sandbox report identity mismatch")
    checks = result.body["checks"]
    if not isinstance(checks, list) or not checks or len(checks) > 128:
        raise ValueError("missing bounded author checks")
    passed = [row["check_id"] for row in checks if row["passed"] is True]
    failures = [row["check_id"] for row in checks if row["passed"] is False]
    if result.compatible and "behavior.activation" not in passed:
        raise ValueError("missing behavioral evidence")
    evidence = book.keep_check(
        revision, digest=result.digest, compatible=result.compatible, passed=passed, failed=failures,
        context=context,
    )
    return evidence, 0 if result.compatible else 1
