"""Containerized proof workflows for the Mac app: frame rows, detail, read-only changes, and Stop.

Mirrors `desktop_swarms.py`. Strictly owner-only on actions and never bypasses `/box agent copy`
confirmation cards.
"""

from __future__ import annotations

import difflib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from ..approval_marks import visible
from ..box_workflow import (
    DIFF_CHARS_MAX,
    BoxWorkflowError,
    BoxWorkflowLedger,
    BoxWorkflowRun,
    BoxWorkflowState,
    build_stages,
    from_runtime_state,
    to_desktop_detail,
    to_desktop_row,
)

__all__ = ("BOX_WORKFLOW_ACTIONS", "box_workflow_action", "box_workflow_rows")

_DETAIL: Final = "desktop-box-workflow-detail"
_STOP: Final = "desktop-box-workflow-stop"
_CHANGES: Final = "desktop-box-workflow-changes"
BOX_WORKFLOW_ACTIONS: Final = frozenset({_DETAIL, _STOP, _CHANGES})
_DIFF_FILES_MAX: Final = 16


def _normalize_workspace(workspace: Path | str) -> str:
    raw = str(workspace or "").strip()
    if not raw:
        return ""
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw


def _same_workspace(run_workspace: str, target_workspace: str) -> bool:
    if not target_workspace:
        return True
    if not run_workspace:
        return False
    return _normalize_workspace(run_workspace) == target_workspace


def _query_agent_state(client: Any) -> Mapping[str, Any] | None:
    """Safely query live `box_agent(step="state")`; non-box sessions return `None` without error."""
    if getattr(client, "viewer", None) is not None:
        return None
    try:
        reply = client.send("box_agent", step="state")
    except (ValueError, RuntimeError, OSError, EOFError, KeyError, TypeError):
        return None
    if not isinstance(reply, Mapping) or reply.get("result") != "done":
        return None
    agent = reply.get("agent")
    return agent if isinstance(agent, Mapping) else None


def _query_agent_changes(client: Any) -> Mapping[str, Any] | None:
    """Read-only `box_agent(step="changes")`; returns `None` when no live changes shelf exists."""
    if getattr(client, "viewer", None) is not None:
        return None
    try:
        reply = client.send("box_agent", step="changes")
    except (ValueError, RuntimeError, OSError, EOFError, KeyError, TypeError):
        return None
    if not isinstance(reply, Mapping) or reply.get("result") != "done":
        return None
    return reply


def _side_lines(side: Mapping[str, Any]) -> list[str] | None:
    content = side.get("content")
    if content == "none":
        return []
    if content == "text" and isinstance(side.get("text"), str):
        return [visible(line) for line in side["text"].split("\n")]
    return None


def _diff_for_path(client: Any, path: str) -> str:
    """Fetch read-only unified diff for one changed path inside the box."""
    try:
        sides = client.send("box_agent", step="change", path=path)
    except (ValueError, RuntimeError, OSError, EOFError, KeyError, TypeError):
        return ""
    if not isinstance(sides, Mapping) or sides.get("result") != "done":
        return ""
    before_raw = sides.get("before")
    after_raw = sides.get("after")
    if not isinstance(before_raw, Mapping) or not isinstance(after_raw, Mapping):
        return ""
    before, after = _side_lines(before_raw), _side_lines(after_raw)
    if before is None or after is None:
        facts = after_raw if after_raw.get("content") == "facts" else before_raw
        size_bytes = facts.get("bytes", 0)
        digest = visible(str(facts.get("sha256", "")))
        return f"Binary or oversized · {size_bytes} bytes · sha256 {digest}"
    return "\n".join(
        difflib.unified_diff(
            before,
            after,
            f"workspace/{visible(path)}",
            f"box/{visible(path)}",
            lineterm="",
        )
    )


def _bounded_diff(client: Any, live_changes: Mapping[str, Any] | None) -> str:
    if not isinstance(live_changes, Mapping):
        return ""
    entries = live_changes.get("changes")
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return ""
    chunks: list[str] = []
    total = 0
    for item in entries[:_DIFF_FILES_MAX]:
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
            continue
        diff = _diff_for_path(client, item["path"])
        if not diff:
            continue
        if total + len(diff) > DIFF_CHARS_MAX:
            remaining = max(0, DIFF_CHARS_MAX - total)
            if remaining > 32:
                chunks.append(diff[: remaining - 1] + "…")
            break
        chunks.append(diff)
        total += len(diff) + 2
    return "\n\n".join(chunks)


def _ledger_for(client: Any) -> BoxWorkflowLedger | None:
    state_dir = getattr(client, "state", None)
    if state_dir is None:
        return None
    return BoxWorkflowLedger(Path(state_dir).expanduser())


def _resolve_runs(
    client: Any,
    workspace: Path | str,
    events: Sequence[Mapping[str, Any]] = (),
    *,
    include_live_changes: bool = False,
) -> tuple[list[BoxWorkflowRun], Mapping[str, Any] | None, str | None]:
    """Build merged workflow runs scoped to WORKSPACE, returning `(runs, live_changes, live_id)`."""
    target_ws = _normalize_workspace(workspace)
    run_id = str(getattr(client, "run", "") or "")
    agent_state = _query_agent_state(client)
    has_changes = bool(
        isinstance(agent_state, Mapping)
        and isinstance(agent_state.get("changes"), Mapping)
        and int(agent_state["changes"].get("files") or 0) > 0
    )
    live_changes = _query_agent_changes(client) if (include_live_changes or has_changes) else None

    projected = from_runtime_state(
        agent_state,
        live_changes,
        events,
        run_id=run_id,
        workspace=str(workspace) if workspace else "",
        now=datetime.now(UTC),
    )
    live_id = projected[0].id if (agent_state is not None and projected) else None

    ledger = _ledger_for(client)
    is_owner = getattr(client, "viewer", None) is None
    merged: list[BoxWorkflowRun] = list(projected)
    if ledger is not None:
        try:
            if projected and is_owner:
                merged = ledger.merge(projected)
            elif ledger.path.is_file():
                stored = ledger.load()
                seen = {run.id for run in projected}
                merged = [*projected, *(run for run in stored if run.id not in seen)]
        except (BoxWorkflowError, OSError, ValueError):
            merged = list(projected)

    scoped = [
        run
        for run in merged
        if _same_workspace(run.workspace, target_ws) or (not run.workspace and run in projected)
    ]
    return scoped, live_changes, live_id


def box_workflow_rows(
    client: Any,
    workspace: Path | str,
    events: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Desktop frame rows for containerized proof workflows in this workspace."""
    runs, _, _ = _resolve_runs(client, workspace, events, include_live_changes=False)
    return [to_desktop_row(run) for run in runs]


def box_workflow_action(
    client: Any,
    workspace: Path | str,
    action: str,
    args: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Handle owner-only Desktop actions (`detail`, `stop`, read-only `changes`) for one workflow."""
    if getattr(client, "viewer", None) is not None:
        raise ValueError("desktop_owner_required")
    if action not in BOX_WORKFLOW_ACTIONS or not isinstance(args, Mapping):
        raise ValueError("invalid_arguments")

    allowed_keys = {"epoch", "workflow", "path"} if action == _CHANGES else {"epoch", "workflow"}
    if not {"epoch", "workflow"} <= set(args) or not set(args) <= allowed_keys:
        raise ValueError("invalid_arguments")

    workflow_id = args.get("workflow")
    if not isinstance(workflow_id, str) or not workflow_id.strip():
        raise ValueError("invalid_arguments")

    path_arg = args.get("path")
    if path_arg is not None and (not isinstance(path_arg, str) or not path_arg.strip() or "\0" in path_arg):
        raise ValueError("invalid_arguments")

    runs, live_changes, live_id = _resolve_runs(
        client,
        workspace,
        events,
        include_live_changes=(action in {_DETAIL, _CHANGES}),
    )
    target = next((run for run in runs if run.id == workflow_id), None)
    if target is None:
        raise ValueError(f"box_workflow_not_found: {visible(workflow_id[:80])}")

    is_live = live_id == target.id

    if action == _STOP:
        reply = client.send("box_agent", step="stop")
        if not isinstance(reply, Mapping) or reply.get("result") == "refused":
            cause = visible(str((reply or {}).get("cause") if isinstance(reply, Mapping) else "stop_failed"))
            raise ValueError(f"box_workflow_stop_refused: {cause}")
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        stopped = BoxWorkflowRun(
            id=target.id,
            kind=target.kind,
            agent=target.agent,
            model=target.model,
            image=target.image,
            image_short=target.image_short,
            state=BoxWorkflowState.STOPPED.value,
            stages=build_stages(BoxWorkflowState.STOPPED, target.files_changed),
            files_changed=target.files_changed,
            changed_paths=target.changed_paths,
            said=target.said,
            fault="stopped",
            security=target.security,
            workspace=target.workspace,
            started_at=target.started_at,
            updated_at=now_iso,
            elapsed_s=target.elapsed_s,
            files=target.files,
        )
        ledger = _ledger_for(client)
        if ledger is not None:
            stopped = ledger.upsert(stopped)
        return to_desktop_detail(stopped)

    if action == _CHANGES:
        live_shelf = live_changes if is_live else None
        if path_arg is not None:
            if live_shelf is None:
                raise ValueError(f"box_workflow_changes_unavailable: {visible(target.id)}")
            live_entries = live_shelf.get("changes") or ()
            if not any(isinstance(entry, Mapping) and entry.get("path") == path_arg for entry in live_entries):
                raise ValueError(f"box_workflow_change_not_found: {visible(path_arg[:80])}")
            diff_text = _diff_for_path(client, path_arg)
            return {
                "id": target.id,
                "folder": visible(str(live_shelf.get("folder") or target.workspace)),
                "path": visible(path_arg),
                "files": to_desktop_detail(target)["files"],
                "diff": diff_text,
                "live": True,
            }
        detail = to_desktop_detail(target)
        refused = (
            [
                {"path": visible(str(row.get("path") or "")), "why": visible(str(row.get("why") or ""))}
                for row in (live_shelf.get("refused") or ())
                if isinstance(row, Mapping)
            ]
            if live_shelf is not None
            else []
        )
        return {
            "id": target.id,
            "folder": visible(str((live_shelf or {}).get("folder") or target.workspace)),
            "files": detail["files"],
            "refused": refused,
            "live": live_shelf is not None,
        }

    # action == _DETAIL
    diff_text = _bounded_diff(client, live_changes) if is_live else ""
    return to_desktop_detail(target, diff_text=diff_text)
