"""Read-tier ``synth-glyph 0.0.3`` Rex Studio pane launcher and host bridges."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import sqlite3
import stat
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_glyph.privacy import PrivacyError, require_shareable

from . import rex_view
from .client import Client, Rejected
from .limits import LIMITS
from .rex_lab_lua import build_rex_split_argv
from .session_glyph import GlyphPanelMounts, studio_socket_lease
from .view_intent import (
    CustodyContext,
    IntentAction,
    IntentRefusalCode,
    IntentTarget,
    ViewIntent,
    ViewIntentRefused,
    ViewIntentRouter,
    canonical_json_bytes,
    compute_intent_idempotency_key,
)
from .visuals_registry import MAX_UDS_PATH_BYTES, VisualsRegistry, validate_panel_id

__all__ = [
    "MAX_CONTROL_SOCKET_BYTES", "STUDIO_PACK_NAMES", "STUDIO_PACK_VIEWS", "StudioCustody",
    "build_studio_child_argv", "build_studio_split_argv", "create_read_tier_panel_proxy",
    "default_control_socket_path", "forward_studio_view_intent", "main",
    "materialize_fold_sqlite", "resolve_pack_view", "run_studio_pane",
    "validate_control_socket_path",
]

MAX_CONTROL_SOCKET_BYTES = MAX_UDS_PATH_BYTES
STUDIO_PACK_VIEWS: Mapping[str, str] = MappingProxyType({"gridworld": "gridworld.glyph.toml", "optimizer": "optimizer.glyph.toml"})
STUDIO_PACK_NAMES: tuple[str, ...] = ("gridworld", "optimizer")
_BLOCKED_HOST_TOOLS: frozenset[str] = frozenset({"panel_export_svg", "panel_reload"})
_TMP_ROOT = Path("/tmp").resolve()
_DEFAULT_SOCK_DIR = _TMP_ROOT / f"sc-gs-{os.getuid()}"
_VISIBLE_MILESTONES = LIMITS.studio_milestone_rows
_MILESTONE_SCAN_MAX = LIMITS.studio_milestone_scan_rows
_MILESTONE_QUERY_TIMEOUT_MS = int(1000 * LIMITS.studio_milestone_query_seconds)
_MILESTONE_SECTION = "hosted-milestones"


def _visible_milestones(db_path: Path, source_id: str) -> dict[str, dict[str, Any]]:
    from synth_glyph.studio.store import StoreError, query_readonly_sql

    # The ordinary FoldSqliteSource snapshot omits audience and supersession attributes.
    # Only the store can authorize a row for a new custody record.
    try:
        result = query_readonly_sql(
            db_path,
            """SELECT event_id, attempt_id, milestone_name, step_index, state_id FROM milestones
               WHERE is_superseded = 0 AND (audience IS NULL OR audience = 'optimizer')
                 AND (leaks_ground_truth IS NULL OR leaks_ground_truth = 0)
               ORDER BY step_index DESC, attempt_id, milestone_name, event_id LIMIT ?""",
            (_MILESTONE_SCAN_MAX,), max_rows=_MILESTONE_SCAN_MAX,
            timeout_ms=_MILESTONE_QUERY_TIMEOUT_MS,
        )
    except (OSError, sqlite3.Error, StoreError):
        return {}
    rows = {}
    for event_id, attempt_id, milestone, step, state_id in result.rows:
        if not isinstance(milestone, str) or not milestone.isprintable() or len(milestone) > 96:
            continue
        payload = {
            "attempt_id": attempt_id,
            "event_id": event_id,
            "milestone": milestone,
            "step": step,
            "source_id": source_id,
            "state_id": state_id,
        }
        evidence = canonical_json_bytes(payload)
        try:
            require_shareable(evidence, format="json")
            uuid.UUID(event_id)
            IntentTarget(attempt_id=attempt_id, state_id="" if state_id is None else state_id, step_index=step)
        except (AttributeError, TypeError, ValueError, PrivacyError):
            continue
        rows[hashlib.sha256(evidence).hexdigest()] = payload
        if len(rows) == _VISIBLE_MILESTONES:
            break
    return rows


def _inspect_milestone(
    client: Client, workspace_id: str, panel_id: str, milestone_ref: str,
    payload: dict[str, Any], snapshot_revision: int,
) -> int:
    state_id = payload["state_id"]
    target = IntentTarget(run_id=client.run, attempt_id=payload["attempt_id"],
                          state_id="" if state_id is None else state_id, step_index=payload["step"])
    scope = hashlib.sha256(
        f"{workspace_id}:{panel_id}:{milestone_ref}:{snapshot_revision}".encode()
    ).hexdigest()
    key = compute_intent_idempotency_key(scope, IntentAction.INSPECT_MILESTONE, target)
    intent = ViewIntent.create(
        session_id=scope, action=IntentAction.INSPECT_MILESTONE, target=target,
        intent_id=f"milestone-{key}", workspace_id=workspace_id, source_revision=snapshot_revision,
        payload=payload | {"milestone_ref": milestone_ref},
    )
    ViewIntentRouter().admit(intent, CustodyContext(workspace_id, scope, snapshot_revision))
    recorded = rex_view.record_view_intent(client, intent, panel_id=panel_id)
    if recorded.get("idempotency_key") != key or recorded.get("intent_id") != intent.intent_id:
        raise ViewIntentRefused(IntentRefusalCode.EXECUTOR_RECEIPT_INVALID, "milestone_admission")
    resolution = rex_view.resolve_view_intent(
        client, intent_id=intent.intent_id, idempotency_key=key, action=intent.action.value,
        panel_id=panel_id, outcome="dispatched", receipt=intent.payload,
    )
    sequence = resolution.get("seq")
    if (type(sequence) is not int or sequence < 1 or resolution.get("outcome") != "dispatched"
            or resolution.get("idempotency_key") != key or resolution.get("intent_id") != intent.intent_id):
        raise ViewIntentRefused(IntentRefusalCode.EXECUTOR_RECEIPT_INVALID, "milestone_resolution")
    return sequence


@dataclass(frozen=True, slots=True)
class StudioCustody:
    state: Path
    workspace: Path
    run: str

    def arguments(self) -> list[str]:
        return ["--host-state", str(self.state), "--host-workspace", str(self.workspace),
                "--host-run", self.run]


def _require_printable(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"invalid_{label}")
    return value


def _require_pack(pack: Any) -> str:
    if not isinstance(pack, str) or pack not in STUDIO_PACK_VIEWS:
        raise ValueError(f"unsupported_studio_pack:{pack!r}")
    return pack


def resolve_pack_view(pack: str) -> Path:
    """Resolve an allowlisted ``synth_glyph.domain_packs`` TOML view fail-closed."""
    filename = STUDIO_PACK_VIEWS[_require_pack(pack)]
    try:
        from synth_glyph.domain_packs import domain_pack_asset_dir
    except ImportError as exc:
        raise ValueError("studio_unavailable:synth_glyph.domain_packs") from exc
    views_root = (domain_pack_asset_dir() / "views").resolve()
    candidate = views_root / filename
    if candidate.is_symlink() or not candidate.is_file() or not candidate.resolve().is_relative_to(views_root):
        raise ValueError(f"studio_pack_view_missing:{pack}")
    return candidate


def _verify_control_socket_parent(parent: Path, *, require_exists: bool = False) -> None:
    try:
        info = parent.lstat()
    except FileNotFoundError:
        if require_exists:
            raise ValueError("control_sock_parent_missing") from None
        return
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("control_sock_parent_symlink_forbidden")
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("control_sock_parent_not_dir")
    if info.st_uid != os.getuid():
        raise ValueError("control_sock_parent_unowned")
    if info.st_mode & 0o077:
        raise ValueError("control_sock_parent_insecure_mode")


def validate_control_socket_path(sock_path: Path | str) -> Path:
    """Validate a non-symlink control socket path fitting macOS's 103-byte ``AF_UNIX`` bound."""
    path = Path(_require_printable(str(sock_path), "control_sock"))
    parent = path.parent
    is_system_tmp = parent == Path("/tmp") or parent == _TMP_ROOT
    if not is_system_tmp and parent.is_symlink():
        raise ValueError("control_sock_parent_symlink_forbidden")
    resolved_parent = parent.resolve()
    resolved = resolved_parent / path.name
    if path.is_symlink() or resolved.is_symlink():
        raise ValueError("control_sock_symlink_forbidden")
    if not is_system_tmp and resolved_parent != _TMP_ROOT:
        _verify_control_socket_parent(resolved_parent)
    byte_len = max(len(os.fsencode(path)), len(os.fsencode(resolved)))
    if byte_len > MAX_CONTROL_SOCKET_BYTES:
        raise ValueError(f"control_sock_too_long:{byte_len}>{MAX_CONTROL_SOCKET_BYTES}")
    return resolved


def default_control_socket_path(panel_id: str = "studio", *, base_dir: Path | None = None) -> Path:
    """Derive a deterministic short Unix socket path (<= 103 bytes) for ``panel_id``."""
    pid = validate_panel_id(panel_id)
    root = _TMP_ROOT / f"sc-gs-{os.getuid()}" if base_dir is None else Path(base_dir)
    return validate_control_socket_path(root / f"{pid}.sock")


def materialize_fold_sqlite(source_path: Path | str, *, refresh: bool = False) -> Path:
    """Return a folded SQLite path, materializing ``kernel/records.sqlite`` when needed."""
    path = Path(_require_printable(str(source_path), "source"))
    if path.is_symlink() or not path.exists():
        raise ValueError(f"studio_source_unavailable:{path}")
    if path.is_file() and path.suffix == ".sqlite":
        return path
    if path.is_file() and path.suffix == ".ndjson":
        kernel_dir = path.parent / "kernel"
        db_path = kernel_dir / "records.sqlite"
        if refresh or not db_path.is_file():
            from synth_glyph.kernel import fold
            from synth_glyph.sources import read

            kernel_dir.mkdir(exist_ok=True)
            with (kernel_dir / "writer.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                fold(read(path), db_path)
        return db_path
    if path.is_dir():
        db_path = path / "kernel" / "records.sqlite"
        if refresh or not db_path.is_file():
            from synth_glyph.cli import project

            project(path, store=True)
        if not db_path.is_file():
            raise ValueError(f"studio_sqlite_missing:{db_path}")
        return db_path
    raise ValueError(f"unsupported_studio_source:{path}")


def build_studio_child_argv(
    pack: str, source: Path | str, *, control_sock: Path | str, panel_id: str = "studio", python_bin: str = sys.executable,
    custody: StudioCustody | None = None,
) -> list[str]:
    """Build shell-free argv launching this module's read-only ``StudioApp`` pane."""
    return [
        _require_printable(python_bin, "python_bin"), "-P", "-m", "synth_code.studio_pane",
        "--pack", _require_pack(pack), "--source", _require_printable(str(source), "source"),
        "--control-sock", str(validate_control_socket_path(control_sock)),
        "--panel-id", validate_panel_id(panel_id), "--read-only",
        *(custody.arguments() if custody is not None else ()),
    ]


def build_studio_split_argv(
    pack: str, source: Path | str, *, endpoint: str, control_sock: Path | str | None = None,
    panel_id: str = "studio", session_id: str | None = None, anchor_block: str | None = None,
    direction: str = "right", ratio: int = 50, label: str | None = None,
    focus: bool = False, keep_open: bool = True, rex_bin: str = "rex", python_bin: str = sys.executable,
    custody: StudioCustody | None = None,
) -> list[str]:
    """Build an explicit-socket Rex split command launching an allowlisted read-only studio pack."""
    checked_pack = _require_pack(pack)
    sock = default_control_socket_path(panel_id) if control_sock is None else validate_control_socket_path(control_sock)
    child_cmd = build_studio_child_argv(
        checked_pack, source, control_sock=sock, panel_id=panel_id, python_bin=python_bin, custody=custody,
    )
    return build_rex_split_argv(
        child_cmd, endpoint=endpoint, session_id=session_id, anchor_block=anchor_block,
        direction=direction, ratio=ratio, label=f"studio:{checked_pack}" if label is None else label,
        focus=focus, keep_open=keep_open, rex_bin=rex_bin,
    )


def forward_studio_view_intent(
    client: Any, studio_intent: Any, *, panel_id: str, workspace_id: str, session_id: str | None = None,
    target: IntentTarget | None = None, intent_id: str | None = None,
    emitted_at_ns: int | None = None, approval_digest: str | None = None,
) -> dict[str, Any]:
    """Translate a Studio intent via ``ViewIntent.from_studio_intent`` and record it fail-closed."""
    pid = validate_panel_id(panel_id)
    if studio_intent is None or (
        not isinstance(studio_intent, Mapping) and not hasattr(studio_intent, "action") and not hasattr(studio_intent, "kind")
    ):
        raise ViewIntentRefused(IntentRefusalCode.INVALID_FIELD, "studio_intent")
    try:
        intent = ViewIntent.from_studio_intent(
            studio_intent, workspace_id=workspace_id, session_id=session_id,
            target=target, intent_id=intent_id, emitted_at_ns=emitted_at_ns,
        )
    except (AttributeError, TypeError) as exc:
        raise ViewIntentRefused(IntentRefusalCode.INVALID_FIELD, "studio_intent") from exc
    return rex_view.record_view_intent(client, intent, panel_id=pid, approval_digest=approval_digest)


def create_read_tier_panel_proxy(
    registry: VisualsRegistry, *, allowed_panel_ids: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    backend_panel_tokens: Mapping[str, str] | None = None, max_request_bytes: int | None = None,
    max_response_bytes: int | None = None, transport: Any = None, server_name: str = "synth-code-studio-proxy",
) -> Any:
    """Wrap ``GlyphHostMCPProxy`` scoped strictly to read-tier panel actions and zero write executors."""
    from synth_code_plugins.glyph.host_proxy import (
        BLOCKED_WRITE_TIER_ACTIONS,
        MAX_PROXY_REQUEST_BYTES,
        MAX_PROXY_RESPONSE_BYTES,
        PROXY_MCP_TOOLS,
        READ_TIER_TOOLS,
        GlyphHostMCPProxy,
    )

    forbidden = BLOCKED_WRITE_TIER_ACTIONS | _BLOCKED_HOST_TOOLS
    assert READ_TIER_TOOLS.isdisjoint(forbidden)
    assert all(tool["name"] in READ_TIER_TOOLS and tool["name"] not in forbidden for tool in PROXY_MCP_TOOLS)
    return GlyphHostMCPProxy(
        registry, allowed_panel_ids=allowed_panel_ids, backend_panel_tokens=backend_panel_tokens,
        max_request_bytes=MAX_PROXY_REQUEST_BYTES if max_request_bytes is None else max_request_bytes,
        max_response_bytes=MAX_PROXY_RESPONSE_BYTES if max_response_bytes is None else max_response_bytes,
        transport=transport, intent_router=None, server_name=server_name,
    )


def run_studio_pane(
    pack: str, source: Path | str, *, control_sock: Path | str, panel_id: str = "studio", refresh: bool = False,
    custody: StudioCustody | None = None,
) -> int:
    """Launch a read-only ``StudioApp`` over ``kernel/records.sqlite`` with a ``0o600`` control socket."""
    checked_pack = _require_pack(pack)
    resolve_pack_view(checked_pack)
    pid = validate_panel_id(panel_id)
    raw_parent = Path(_require_printable(str(control_sock), "control_sock")).parent
    if raw_parent.is_symlink():
        raise ValueError("control_sock_parent_symlink_forbidden")
    sock = validate_control_socket_path(control_sock)
    sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _verify_control_socket_parent(sock.parent, require_exists=True)
    db_path = materialize_fold_sqlite(source, refresh=refresh)
    from synth_glyph.domain_packs import get_domain_pack, render_domain_pack
    from synth_glyph.studio.ir import ColNode, CursorState, LinesNode, RowTarget, Size, TextSpan
    from synth_glyph.studio.runtime import StudioApp, StudioState
    from synth_glyph.studio.sources import FoldSqliteSource
    from synth_glyph.studio.themes import SYNTH_THEMES

    descriptor = get_domain_pack(checked_pack)
    data_source = FoldSqliteSource(pid, db_path)
    source_id = hashlib.sha256(os.fsencode(db_path.resolve())).hexdigest()
    painted_milestones: dict[str, dict[str, Any]] = {}
    painted_source_revision = 0
    status = ""
    client = Client(custody.state, custody.run) if custody is not None else None
    workspace_id = GlyphPanelMounts.from_cli(client, custody.workspace, ()).workspace_id if custody else None
    from . import studio_counter_fork, studio_host_intents
    source_path = Path(source).resolve()
    source_root = source_path if source_path.is_dir() else source_path.parent
    if source_path.name == "records.sqlite" and source_root.name == "kernel":
        source_root = source_root.parent
    pending = None
    restoring = False

    def approval_prompt(payload: Mapping[str, Any]) -> str:
        return "Approve restored pair ($0)? y/N" if "fork_quote" in payload else "Approve Pressure? y/N"

    def _render(snapshot: Any, state: StudioState, _width: int, _height: int) -> Any:
        nonlocal painted_milestones, painted_source_revision
        cursor = CursorState(step=state.step, milestone=state.milestone, playing=state.playing, theme=state.theme_name, revision=state.revision)
        scene = render_domain_pack(checked_pack, snapshot, cursor=cursor)
        if client is None:
            return scene
        if snapshot is None or snapshot.stale or snapshot.status != "live":
            painted_milestones = {}
            painted_source_revision = 0
        elif snapshot.revision != painted_source_revision:
            painted_milestones = _visible_milestones(db_path, source_id)
            painted_source_revision = snapshot.revision
        if painted_milestones:
            targets = tuple(RowTarget(_MILESTONE_SECTION, key) for key in painted_milestones)
            rows = [(TextSpan("Milestones"),)]
            for target, row in zip(targets, painted_milestones.values(), strict=True):
                marker = "› " if target == state.selected else "  "
                rows.append((TextSpan(f"{marker}{row['milestone']} · step {row['step']} · {row['attempt_id'][:LIMITS.studio_attempt_prefix_chars]}"),))
            milestones = LinesNode(tuple(rows), size=Size.fixed(len(rows)), row_targets=(None, *targets))
            scene = replace(scene, root=ColNode((milestones, scene.root)))
        return replace(scene, footer_right=status) if status else scene

    def _on_key(event, state: StudioState) -> bool:
        nonlocal status, pending, restoring
        selection = state.selected
        key = event.key
        hosted_action = studio_host_intents.HOTKEYS.get(key)
        if client is None or workspace_id is None:
            return False
        if pending is not None and key in {"p", "f"}:
            status = "Restored pair receipt pending" if restoring else approval_prompt(pending[0].payload)
            return True
        if pending is not None and key in {"y", "n", "esc", "escape"}:
            request = pending
            try:
                current = restoring
                if (
                    not restoring and key == "y" and selection is not None and selection in state.visible_targets
                    and selection.section_id == _MILESTONE_SECTION and selection.key in painted_milestones
                ):
                    evidence = data_source.poll()
                    milestone = painted_milestones[selection.key]
                    if "fork_quote" in request[0].payload:
                        quote = studio_counter_fork.quote(client, custody.workspace, pid, milestone)
                        milestone = milestone | {"fork_quote": quote}
                    else:
                        frame = studio_host_intents.pressure_frame(source_root, db_path, milestone)
                        milestone = milestone | {"pressure_frame": frame}
                    current = (
                        not evidence.stale and evidence.status == "live"
                        and evidence.revision == request[0].source_revision
                        and milestone == request[0].payload
                    )
                restoring = current and "fork_quote" in request[0].payload
                result = studio_host_intents.finish(
                    client, custody.workspace, pid, source_root, db_path, request,
                    approve=current,
                )
                pending = None
                restoring = False
                completion = "Restored pair complete" if "fork_quote" in request[0].payload else "Pressure recorded"
                label = result.get("refusal_code", completion)
                status = f"{label.replace('_', ' ')} · #{result['seq']}"
            except (OSError, Rejected, ValueError):
                status = "Restored pair receipt pending" if restoring else "Intent receipt unavailable"
            return True
        if key != "enter" and hosted_action is None:
            return False
        if selection is None or selection.section_id != _MILESTONE_SECTION:
            if hosted_action is None:
                return False
            status = "No milestone selected"
            return True
        evidence = data_source.poll()
        if (selection not in state.visible_targets or selection.key not in painted_milestones
                or evidence.stale or evidence.status != "live"
                or evidence.revision != painted_source_revision):
            status = "Milestone evidence changed"
            return True
        milestone = painted_milestones[selection.key]
        if hosted_action is not None:
            try:
                if key == "p":
                    frame = studio_host_intents.pressure_frame(source_root, db_path, milestone)
                    milestone = milestone | {"pressure_frame": frame}
                if key == "f":
                    quote = studio_counter_fork.quote(client, custody.workspace, pid, milestone)
                    if quote is not None:
                        milestone = milestone | {"fork_quote": quote}
                request = studio_host_intents.begin(client, workspace_id, pid, painted_source_revision,
                                                    milestone, hosted_action)
                if (key == "p" or "fork_quote" in milestone) and request[2].get("resolved_seq") is None:
                    pending = request
                    status = approval_prompt(milestone)
                    return True
                result = studio_host_intents.finish(client, custody.workspace, pid, source_root, db_path, request)
                label = result.get("refusal_code")
                if label is None:
                    if key == "b":
                        label = "Brief stored"
                    elif key == "p":
                        label = "Pressure recorded"
                    elif key == "f":
                        label = "Restored pair complete"
                    elif result["receipt"].get("attachment_status") == "queued_for_active_turn":
                        label = "Queued for active turn"
                    else:
                        label = "Handoff staged"
                status = f"{result.get('brief_claim', label.replace('_', ' '))} · #{result['seq']}"
            except (OSError, Rejected, ValueError):
                status = "Intent receipt unavailable"
            return True
        try:
            seq = _inspect_milestone(client, workspace_id, pid, selection.key,
                                     milestone, painted_source_revision)
        except OSError:
            status = "Milestone receipt unavailable"
            return True
        except (Rejected, ViewIntentRefused, rex_view.RexJobRefused):
            status = "Milestone inspection refused"
            return True
        state.inspecting = selection
        state.step = milestone["step"]
        state.milestone = milestone["milestone"]
        status = f"Milestone receipt #{seq}"
        return True

    try:
        with studio_socket_lease(sock):
            StudioApp(
                data_source, _render, state=StudioState(theme_name=descriptor.default_theme, playing=False),
                control_sock=sock, enable_canvas=False, panel_id=pid, simulator_fn=None,
                on_key=_on_key if client is not None else None, custom_themes=SYNTH_THEMES,
            ).run()
    finally:
        if client is not None:
            client.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Glyph Studio pane runner.")
    parser.add_argument("--pack", required=True, choices=STUDIO_PACK_NAMES)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--control-sock", type=Path, default=None)
    parser.add_argument("--panel-id", default="studio")
    parser.add_argument("--read-only", action="store_true", default=True)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--host-state", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--host-workspace", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--host-run", help=argparse.SUPPRESS)
    parsed = parser.parse_args(argv)
    sock = default_control_socket_path(parsed.panel_id) if parsed.control_sock is None else parsed.control_sock
    host = (parsed.host_state, parsed.host_workspace, parsed.host_run)
    if any(item is not None for item in host) and not all(host):
        parser.error("Hosted panes require state, workspace and run.")
    custody = StudioCustody(*host) if all(host) else None
    return run_studio_pane(
        parsed.pack, parsed.source, control_sock=sock, panel_id=parsed.panel_id,
        refresh=parsed.refresh, custody=custody,
    )


if __name__ == "__main__":
    raise SystemExit(main())
