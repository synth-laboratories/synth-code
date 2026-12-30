"""`synth-code plugin-author`: list plugin folders, write one from a template, test the one you have."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from .plugin_authoring.author_test import AuthorTestReport

__all__ = ("plugin_source", "register_parser", "run")

T = TypeVar("T")
_PLUGIN_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}")


def register_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="plugin_author_action", required=True)
    draft = actions.add_parser("draft", help="Resume a scoped offline plugin draft")
    draft.add_argument(
        "draft_action",
        choices=("suggest", "start", "show", "save", "diff", "check", "preview", "review", "keep"),
    )
    draft.add_argument("draft_id")
    draft.add_argument("--recipe", help="Headless scorer, Craftax or a paired trial chart")
    draft.add_argument("--objective-id")
    draft.add_argument("--mutation")
    draft.add_argument("--base")
    draft.add_argument("--revision")
    draft.add_argument("--sample", type=int, choices=range(3), default=0)
    draft.add_argument("--approve-review", help="Exact digest from owner review")
    draft.add_argument(
        "--export", action="store_true", help="Include local ZIP export in owner review"
    )
    draft.add_argument(
        "--authorized", action="store_true", help="Approve this preview, check or installation"
    )
    draft.epilog = (
        "Stdin JSON contains agent_id and grant_id. Suggest takes prompt. Save takes files."
    )
    trial = actions.add_parser(
        "try", help="Try a reviewed local ZIP on sample data without installing"
    )
    trial.add_argument("archive", type=Path)
    trial.add_argument("--digest", required=True)
    trial.add_argument("--sample", type=int, choices=range(3), default=0)
    trial.add_argument("--authorized",action="store_true")
    actions.add_parser("preview", help="List the plugin folders in this project")
    propose = actions.add_parser("propose", help="Stage a plugin from a built-in template")
    propose.add_argument("prompt", help="What the plugin should do; refused when no template does it")
    propose.add_argument("--plugin-id", default=None, help="Optional explicit plugin identifier")
    propose.add_argument("--max-seeds", type=int, default=None, help="Optional bounded seed cap")
    propose.add_argument("--max-steps", type=int, default=None, help="Optional bounded step cap")
    test = actions.add_parser("test", help="Run a plugin's own code and tests in the sandbox")
    test.add_argument("plugin", metavar="PLUGIN", help="Plugin folder, or its id under .synth/plugins")
    test.add_argument("--authorized", action="store_true", help="Allow the plugin's code to run")


def run(args: Mapping[str, object], workspace: Path, state: Path) -> int:
    """Print one JSON answer. 1 when a tested plugin failed; refusals raise ``AuthoringError``."""
    from .plugin_authoring import (
        AuthoringError,
        AuthoringErrorCode,
        ClientOrigin,
        ConversationalPluginLifecycle,
        preview_workspace_plugins,
    )
    from .plugin_authoring.author_test import check_plugin_in_sandbox

    action = args["plugin_author_action"]
    if action == "try":
        from .plugin_authoring.draft_cli import run_try

        return run_try(args)
    if action == "draft":
        from .plugin_authoring.draft_cli import run_draft

        return run_draft(args, workspace, state)
    if action == "preview":
        _print({
            "plugins": [
                {"plugin_id": found.plugin_id, "version": found.version, "scope": found.scope.value, "path": str(found.path)}
                for found in preview_workspace_plugins(workspace)
            ]
        })
        return 0
    if action == "test":
        source = plugin_source(str(args["plugin"]), workspace)
        if args["authorized"] is not True:
            raise AuthoringError(
                AuthoringErrorCode.EXECUTION_NOT_AUTHORIZED, source.name, "testing runs the plugin's code in the sandbox; pass --authorized"
            )
        report = check_plugin_in_sandbox(source)
        _keep(state, source, report)
        _print({"path": str(source), **report.body})
        return 0 if report.compatible else 1
    record = ConversationalPluginLifecycle(workspace).propose(
        str(args["prompt"]),
        client=ClientOrigin.CLI,
        plugin_id=_optional(args["plugin_id"], str),
        max_seeds=_optional(args["max_seeds"], int),
        max_steps=_optional(args["max_steps"], int),
    )
    _print({
        "proposal_id": record.proposal_id,
        "plugin_id": record.plugin_id,
        "status": record.status.value,
        "revision_digest": record.review_packet.revision_digest,
        "staged_files": list(record.review_packet.staged_files),
        "review_packet": record.review_packet.to_dict(),
    })
    return 0


def _keep(state: Path, source: Path, report: AuthorTestReport) -> None:
    """`plugins inspect` shows this verdict. A folder without a readable manifest has no page to show it on."""
    from .plugin_authoring import AuthoringError, AuthoringErrorCode
    from .plugin_sdk.contracts import SdkValidationError
    from .plugin_sdk.manifest import load_plugin_manifest
    from .plugin_test_report import keep_report

    try:
        plugin_id = load_plugin_manifest(source).id
    except (OSError, SdkValidationError):
        return
    try:
        keep_report(state, plugin_id, report.digest, report.body)
    except ValueError as error:
        raise AuthoringError(AuthoringErrorCode.TEST_NOT_RUN, source.name, str(error)) from error


def plugin_source(named: str, workspace: Path) -> Path:
    """An id names a folder in the project's plugins; anything else is a path."""
    from .plugin_authoring import AuthoringError, AuthoringErrorCode
    from .plugin_packages import project_store

    path = project_store(workspace) / named if _PLUGIN_ID.fullmatch(named) else Path(named).expanduser()
    if (path / "plugin.toml").is_file():
        return path.resolve()
    raise AuthoringError(AuthoringErrorCode.PLUGIN_NOT_FOUND, named, f"no plugin.toml in {path}")


def _optional(value: object, kind: type[T]) -> T | None:
    return value if isinstance(value, kind) else None


def _print(answer: Mapping[str, object]) -> None:
    print(json.dumps(answer, ensure_ascii=True))
