"""CLI parser and fail-closed pane applicator for Rex research-lab actions (SYN-6643).

Reuses the versioned bridge dispatcher (`synth_code.rex_lua.bridge`), contract schemas
(`synth_code.rex_lab`), responsive planner (`synth_code.rex_lab_lua.layout_plan`), and
explicit-socket client (`synth_code.rex_lab_lua.IsolatedRexHost`). Never targets the
default ambient Rex server socket when applying panes.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import rex_lua
from .client import Client
from .limits import LIMITS
from .rex_lab import (
    REX_LAB_CONTRACT_SCHEMA,
    CapabilitySnapshot,
    Coordinate,
    LabAction,
    RexLabRefused,
    RunKind,
    default_capability_snapshot,
    validate_revision,
)
from .rex_lab_lua import (
    SPLIT_DIRECTIONS,
    IsolatedRexHost,
    compute_split_ratio,
    layout_plan,
)
from .rex_lua import RexLuaRefused, _scope
from .studio_pane import (
    STUDIO_PACK_NAMES,
    StudioCustody,
    build_studio_child_argv,
    build_studio_split_argv,
    default_control_socket_path,
    resolve_pack_view,
    validate_control_socket_path,
)
from .visuals_registry import RegistryError, validate_panel_id

__all__ = [
    "LAB_CLI_ACTIONS",
    "apply_lab_panes",
    "build_lab_request",
    "emit_lab_refusal",
    "emit_lab_result",
    "extract_legacy_open_args",
    "format_lab_receipt",
    "format_lab_refusal",
    "is_lab_open_invocation",
    "probe_rex_capabilities",
    "register_lab_parsers",
    "run_lab_cli",
    "run_studio_cli",
]

LAB_CLI_ACTIONS: frozenset[str] = frozenset({"open", "pin", "follow", "compare"})
_ACTION_MAP: Mapping[str, LabAction] = {
    "open": LabAction.OPEN,
    "pin": LabAction.PIN,
    "follow": LabAction.FOLLOW,
    "compare": LabAction.COMPARE,
}
_LAYOUT_ACTIONS: frozenset[str] = frozenset({LabAction.OPEN.value, LabAction.COMPARE.value})
_CUSTODY_FIELDS: tuple[str, ...] = (
    "effect_id",
    "source_id",
    "view_id",
    "session_id",
    "parent_block_id",
    "expected_label",
)
_TARGET_FIELDS: tuple[str, ...] = ("run_id", "trial_id", "revision")
_LAB_OPEN_FLAG_KEYS: tuple[str, ...] = (
    "session",
    "block",
    "socket",
    "run_id",
    "trial_id",
    "revision",
    "expected_revision",
    "idempotency_key",
    "token",
    "run_kind",
    "width",
    "worker_ids",
    "apply",
    "as_json",
)
_DEFAULT_REX_BIN = "rex"


def _min_api_revision() -> int:
    return default_capability_snapshot().api_revision


def _add_common_lab_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", default=None, help="Explicit Rex session ID (session:<uuid>)")
    parser.add_argument("--block", default=None, help="Explicit Rex anchor block ID (block:<uuid>)")
    parser.add_argument("--socket", default=None, help="Isolated Rex socket endpoint (unix:/path)")
    parser.add_argument("--rex-bin", default=_DEFAULT_REX_BIN, help=argparse.SUPPRESS)
    parser.add_argument("--run-id", default=None, help="Optional target run identifier")
    parser.add_argument("--trial-id", default=None, help="Optional target trial identifier")
    parser.add_argument("--revision", type=int, default=None, help="Optional target event revision")
    parser.add_argument("--expected-revision", type=int, default=None, help="Fail if active revision differs")
    parser.add_argument("--idempotency-key", default=None, help="Explicit idempotency key")
    parser.add_argument("--token", default=None, help="Optional listener lease token")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON output")


def register_lab_parsers(rex_view: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `open` (preserving 6-arg custody), `pin`, `follow`, and `compare` under `rex-view`."""
    rex_open = rex_view.add_parser("open", help="Open a custody view or Rex research-lab layout")
    rex_open.add_argument("custody_args", nargs="*", metavar="ARG")
    _add_common_lab_flags(rex_open)
    rex_open.add_argument("--run-kind", choices=tuple(item.value for item in RunKind), default=None)
    rex_open.add_argument("--width", type=int, default=None, help="Target terminal width in columns")
    rex_open.add_argument("--worker-id", dest="worker_ids", action="append", default=None)
    rex_open.add_argument("--apply", action="store_true", help="Apply split panes (requires --socket)")

    rex_pin = rex_view.add_parser("pin", help="Set, clear, or toggle the pinned Rex lab coordinate")
    _add_common_lab_flags(rex_pin)
    rex_pin.add_argument("--mode", choices=("set", "clear", "toggle"), default="toggle")

    rex_follow = rex_view.add_parser("follow", help="Toggle or configure live cursor following")
    _add_common_lab_flags(rex_follow)
    rex_follow.add_argument("--enabled", choices=("true", "false", "toggle"), default="toggle")
    rex_follow.add_argument("--mode", choices=("candidate", "trace_step"), default=None)
    rex_follow.add_argument("--step-id", default=None)

    rex_compare = rex_view.add_parser("compare", help="Open matched active-vs-pinned Rex lab comparison")
    _add_common_lab_flags(rex_compare)
    rex_compare.add_argument("--width", type=int, default=None, help="Target terminal width in columns")
    rex_compare.add_argument("--baseline-run", default=None)
    rex_compare.add_argument("--baseline-trial", default=None)
    rex_compare.add_argument("--baseline-rev", type=int, default=None)
    rex_compare.add_argument("--require-atomic-close", action="store_true")
    rex_compare.add_argument("--apply", action="store_true", help="Apply split panes (requires --socket)")

    pane = rex_view.add_parser("pane", help="Render a leased Rex lab pane")
    pane.add_argument("--anchor-session", required=True)
    pane.add_argument("--anchor-block", required=True)
    pane.add_argument("--pane-id", required=True)
    pane.add_argument("--mode", choices=("open", "follow", "compare_active", "compare_pin", "worker"), required=True)
    pane.add_argument("--width", type=int, required=True)
    pane.add_argument("--idempotency-key", required=True)
    pane.add_argument("--baseline-run")
    pane.add_argument("--baseline-trial")
    pane.add_argument("--baseline-rev", type=int)
    pane.add_argument("coordinates", nargs=3)

    rex_studio = rex_view.add_parser("studio", help="Open a read-tier Glyph Studio domain pack pane")
    rex_studio.add_argument("--pack", required=True, choices=STUDIO_PACK_NAMES)
    rex_studio.add_argument("--source", required=True, type=Path)
    rex_studio.add_argument("--control-sock", type=Path, default=None)
    rex_studio.add_argument("--panel-id", default="studio")
    rex_studio.add_argument("--session", default=None)
    rex_studio.add_argument("--block", default=None)
    rex_studio.add_argument("--socket", default=None)
    rex_studio.add_argument("--direction", choices=tuple(sorted(SPLIT_DIRECTIONS)), default="right")
    rex_studio.add_argument("--ratio", type=int, default=50)
    rex_studio.add_argument("--label", default=None)
    rex_studio.add_argument("--rex-bin", default=_DEFAULT_REX_BIN, help=argparse.SUPPRESS)
    rex_studio.add_argument("--apply", action="store_true")
    rex_studio.add_argument("--json", dest="as_json", action="store_true")


def is_lab_open_invocation(args: Mapping[str, Any]) -> bool:
    """Return True when `rex-view open` carries any research-lab flag."""
    if args.get("rex_bin", _DEFAULT_REX_BIN) != _DEFAULT_REX_BIN:
        return True
    return any(bool(args.get(key)) if key in ("apply", "as_json") else args.get(key) is not None for key in _LAB_OPEN_FLAG_KEYS)


def extract_legacy_open_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """Translate positional `rex-view open` arguments into `rex_view.custody()` keyword args."""
    raw = args.get("custody_args") or ()
    if len(raw) != len(_CUSTODY_FIELDS):
        raise RexLabRefused(
            "invalid_request",
            "open",
            "Pass either 6 custody arguments (effect_id source_id view_id session_id parent_block_id "
            "expected_label) or lab flags (--session and --block).",
        )
    return {"action": "open", **dict(zip(_CUSTODY_FIELDS, raw, strict=True))}


def _parse_coordinate_triplet(
    run_id: str | None,
    trial_id: str | None,
    revision: int | None,
    *,
    stage: str,
    code: str,
    label: str,
) -> dict[str, Any] | None:
    supplied = (run_id is not None, trial_id is not None, revision is not None)
    if not any(supplied):
        return None
    if not all(supplied):
        raise RexLabRefused(code, stage, f"{label} requires all three of run, trial, and revision.")
    assert run_id is not None and trial_id is not None and revision is not None
    coord = Coordinate(run_id=run_id, trial_id=trial_id, revision=revision)
    return {"run_id": coord.run_id, "trial_id": coord.trial_id, "revision": coord.revision}


def _open_positional_target(raw: Sequence[str]) -> dict[str, Any]:
    if len(raw) != len(_TARGET_FIELDS):
        raise RexLabRefused(
            "invalid_request",
            "open",
            "Lab open accepts either zero positional arguments or trailing <run_id> <trial_id> <revision>.",
        )
    try:
        revision = int(raw[2])
    except ValueError as exc:
        raise RexLabRefused("invalid_revision", "open", "Target revision must be an integer.") from exc
    coord = Coordinate(run_id=raw[0], trial_id=raw[1], revision=validate_revision(revision, stage="open"))
    return {"run_id": coord.run_id, "trial_id": coord.trial_id, "revision": coord.revision}


def build_lab_request(action: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """Build a strict `synth-code.rex-lab-action.v1` bridge request from parsed CLI flags."""
    lab_action = _ACTION_MAP.get(action)
    if lab_action is None:
        raise RexLabRefused("unsupported_action", "decode", f"Unsupported rex-view lab action: {action!r}")
    request: dict[str, Any] = {"schema": REX_LAB_CONTRACT_SCHEMA, "action": lab_action.value}
    target = _parse_coordinate_triplet(
        args.get("run_id"),
        args.get("trial_id"),
        args.get("revision"),
        stage=action,
        code="invalid_target",
        label="Target coordinate",
    )
    positional = args.get("custody_args") or ()
    if action == "open" and positional:
        if target is not None:
            raise RexLabRefused("invalid_target", "open", "Pass target via flags or trailing args, not both.")
        target = _open_positional_target(positional)
    if target is not None:
        request["target"] = target
    for arg_key, wire_key in (
        ("expected_revision", "expected_revision"),
        ("idempotency_key", "idempotency_key"),
        ("token", "token"),
    ):
        if args.get(arg_key) is not None:
            request[wire_key] = args[arg_key]
    if lab_action is LabAction.OPEN:
        if args.get("run_kind") is not None:
            request["run_kind"] = args["run_kind"]
        if args.get("width") is not None:
            request["width_cols"] = args["width"]
        if args.get("worker_ids") is not None:
            request["worker_ids"] = list(args["worker_ids"])
    elif lab_action is LabAction.PIN:
        request["mode"] = args.get("mode", "toggle")
    elif lab_action is LabAction.FOLLOW:
        raw_enabled = args.get("enabled", "toggle")
        request["enabled"] = True if raw_enabled == "true" else False if raw_enabled == "false" else "toggle"
        if args.get("mode") is not None:
            request["mode"] = args["mode"]
        if args.get("step_id") is not None:
            request["step_id"] = args["step_id"]
    elif lab_action is LabAction.COMPARE:
        if args.get("width") is not None:
            request["width_cols"] = args["width"]
        baseline = _parse_coordinate_triplet(
            args.get("baseline_run"),
            args.get("baseline_trial"),
            args.get("baseline_rev"),
            stage="compare",
            code="invalid_baseline",
            label="Baseline coordinate",
        )
        if baseline is not None:
            request["baseline"] = baseline
        if args.get("require_atomic_close"):
            request["require_atomic_close"] = True
    return request


def probe_rex_capabilities(host: IsolatedRexHost) -> CapabilitySnapshot:
    """Audit the targeted isolated Rex server and fail closed if the API revision is unsupported."""
    try:
        caps = host.audit()
    except RexLuaRefused:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise RexLabRefused(
            "rex_api_unsupported",
            "audit",
            f"Rex capability reply missing required fields: {exc}",
        ) from exc
    minimum = _min_api_revision()
    if caps.api_revision < minimum:
        raise RexLabRefused(
            "rex_api_unsupported",
            "audit",
            f"Rex API revision {caps.api_revision} is below required revision {minimum}.",
            expected={"min_api_revision": minimum},
            observed={"api_revision": caps.api_revision, "rex_version": caps.rex_version},
        )
    return caps


def _pane_specs_from_receipt(
    receipt: Mapping[str, Any],
    *,
    session_id: str,
    block_id: str,
    state_dir: Path,
    cli_argv: Sequence[str],
) -> list[Mapping[str, Any]]:
    raw_commands = receipt.get("layout_commands")
    if isinstance(raw_commands, list):
        for spec in raw_commands:
            if not isinstance(spec, Mapping) or spec.get("direction") not in SPLIT_DIRECTIONS:
                raise RexLabRefused("invalid_split_direction", "layout", f"Invalid split spec: {spec!r}")
            cmd = spec.get("command")
            if not isinstance(cmd, Sequence) or isinstance(cmd, (str, bytes)) or not cmd:
                raise RexLabRefused("invalid_layout_command", "layout", "Layout command must be non-empty argv.")
        return list(raw_commands)
    raw_action = receipt.get("action")
    if raw_action not in _LAYOUT_ACTIONS:
        return []
    action = LabAction(raw_action)
    width_cols = int(receipt["width_cols"])
    if action is LabAction.COMPARE:
        active = Coordinate.from_payload(receipt["active"], stage="layout")
        pinned = Coordinate.from_payload(receipt["baseline"], stage="layout")
        plan = layout_plan(
            action,
            active,
            session_id=session_id,
            block_id=block_id,
            width_cols=width_cols,
            pinned=pinned,
            cli_argv=cli_argv,
            state_dir=state_dir,
            receipt_idempotency_key=receipt["idempotency_key"],
            receipt_pane_ids=tuple(pane["pane_id"] for pane in receipt["panes"]),
        )
        return list(plan["panes"])
    coord = Coordinate.from_payload(receipt["coordinate"], stage="layout")
    run_kind = RunKind(receipt["run_kind"])
    workers = [
        str(pane["worker_id"])
        for pane in receipt.get("panes", ())
        if isinstance(pane, Mapping) and pane.get("role") == "worker" and pane.get("worker_id")
    ]
    plan = layout_plan(
        action,
        coord,
        session_id=session_id,
        block_id=block_id,
        run_kind=run_kind,
        width_cols=width_cols,
        worker_ids=workers,
        cli_argv=cli_argv,
        state_dir=state_dir,
        receipt_idempotency_key=receipt["idempotency_key"],
        receipt_pane_ids=tuple(pane["pane_id"] for pane in receipt["panes"]),
    )
    return list(plan["panes"])


def apply_lab_panes(
    host: IsolatedRexHost,
    receipt: Mapping[str, Any],
    *,
    session_id: str,
    block_id: str,
    state_dir: Path,
    cli_argv: Sequence[str] = ("synth-code",),
) -> dict[str, Any]:
    """Create the receipt's split panes sequentially on `host` without duplicating replays."""
    session_id, block_id = _scope(session_id, block_id)
    if receipt.get("idempotent_replay") is True:
        return {**receipt, "applied_panes": [], "skipped_replay": True}
    specs = _pane_specs_from_receipt(
        receipt,
        session_id=session_id,
        block_id=block_id,
        state_dir=state_dir,
        cli_argv=cli_argv,
    )
    anchor = block_id
    applied: list[dict[str, Any]] = []
    width_hint = int(receipt["width_cols"]) if "width_cols" in receipt else LIMITS.transcript_width
    fallback_ratio = compute_split_ratio(width_hint)
    for spec in specs:
        created = host.open_pane(
            spec["command"],
            session_id=session_id,
            anchor_block=anchor,
            direction=str(spec["direction"]),
            ratio=int(spec.get("ratio", fallback_ratio)),
            label=spec.get("label"),
            focus=False,
            keep_open=True,
        )
        block_ids = created.get("block_ids")
        if isinstance(block_ids, list) and block_ids and isinstance(block_ids[0], str):
            anchor = block_ids[0]
        applied.append({"label": spec.get("label"), "direction": spec["direction"], "result": created})
    return {**receipt, "applied_panes": applied}


def format_lab_receipt(receipt: Mapping[str, Any]) -> str:
    """Render one concise human-readable line for a completed `rex-view` lab action."""
    action = str(receipt.get("action", "unknown"))
    coord = receipt.get("coordinate") or receipt.get("active")
    coord_part = (
        f"{coord.get('run_id')}/{coord.get('trial_id')} @r{coord.get('revision')}"
        if isinstance(coord, Mapping)
        else ""
    )
    if action == LabAction.PIN.value:
        state = "pinned" if receipt.get("pinned_active") else "cleared"
        return f"rex-view {action} · {state} · {coord_part}".rstrip(" ·")
    if action == LabAction.FOLLOW.value:
        follow = receipt.get("follow")
        enabled = bool(follow.get("enabled")) if isinstance(follow, Mapping) else False
        return f"rex-view {action} · {'on' if enabled else 'off'} · {coord_part}".rstrip(" ·")
    if action == "studio":
        state = "applied" if receipt.get("applied") else "ready"
        return f"rex-view studio · {receipt.get('pack', '')} · {state}"
    applied = receipt.get("applied_panes")
    count = len(applied) if isinstance(applied, list) else 0
    return f"rex-view {action} · panes_applied={count} · {coord_part}".rstrip(" ·")


def _hint_for_code(code: str) -> str:
    hints = {
        "rex_unavailable": "Ensure the `rex` binary is installed and reachable on PATH.",
        "rex_command_failed": "Verify the target Rex server is running at the --socket unix: endpoint.",
        "rex_api_unsupported": "Upgrade Rex to a build exposing API revision 24 or newer.",
        "explicit_endpoint_required": "Pass an explicit isolated endpoint such as --socket unix:/path/to/rex.sock.",
        "listener_required": "Start a scoped listener with `synth-code rex listen --session ... --block ...`.",
    }
    return hints.get(code, "")


def format_lab_refusal(refusal: RexLuaRefused) -> str:
    """Format an actionable single-line refusal message preserving any SYN-6592 tracking ID."""
    issue = getattr(refusal, "tracking_issue", None)
    tag = f" [{issue}]" if isinstance(issue, str) and issue else ""
    hint = _hint_for_code(refusal.code)
    suffix = f" ({hint})" if hint else ""
    return f"rex-view refused [{refusal.code}]{tag} ({refusal.stage}): {refusal}{suffix}"


def run_lab_cli(
    action: str,
    args: Mapping[str, Any],
    *,
    state_dir: Path,
    launcher: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate flags, optionally audit an isolated Rex socket, call `rex_lua.bridge()`, and apply panes."""
    session, block = _scope(args.get("session"), args.get("block"))
    request = build_lab_request(action, args)
    socket = args.get("socket")
    wants_apply = bool(args.get("apply"))
    if wants_apply and not socket:
        raise RexLabRefused(
            "explicit_endpoint_required",
            "transport",
            "Applying panes requires an explicit --socket unix:/path endpoint.",
        )
    host: IsolatedRexHost | None = None
    caps: CapabilitySnapshot | None = None
    if socket is not None:
        host = IsolatedRexHost(socket, rex_bin=str(args.get("rex_bin") or _DEFAULT_REX_BIN))
        caps = probe_rex_capabilities(host)
        if request.get("require_atomic_close"):
            caps.require_atomic_close(stage="compare")
    receipt = rex_lua.bridge(session, block, request)
    if caps is not None:
        receipt = {**receipt, "capabilities": caps.to_dict()}
    if host is not None and receipt.get("action") in _LAYOUT_ACTIONS:
        cli_argv = tuple(launcher) if launcher else ("synth-code",)
        receipt = apply_lab_panes(
            host,
            receipt,
            session_id=session,
            block_id=block,
            state_dir=state_dir,
            cli_argv=cli_argv,
        )
    return receipt


def run_lab_pane(args: Mapping[str, Any], *, state_dir: Path) -> None:
    """Read a verified trial card while the originating Rex listener owns its lease."""
    import curses
    import hashlib
    import signal

    from .rex_evidence import _project_pinned_trial
    from .rex_lab import LabStateStore, PaneStatus, dispatch_lab_action, pane_osc7501_marker
    from .view import fit_cells, run_curses

    session, block = _scope(args["anchor_session"], args["anchor_block"])
    lease_path = rex_lua._binding_path(session, block)
    bound = rex_lua._read_binding(lease_path)
    if Path(bound["state"]).resolve() != state_dir.resolve():
        raise RexLabRefused("foreign_state", "scope", "Pane state differs from the owned Rex listener")
    coordinate = Coordinate.from_payload(_open_positional_target(args["coordinates"]), stage="pane")
    run = bound["run"]
    mode = args["mode"]
    digest = hashlib.sha256(run.encode("utf-8")).hexdigest()
    store = LabStateStore(state_dir / f"{digest}.rex-lab.json")
    state = store.read()
    pane_id, effect = args["pane_id"], args["idempotency_key"]
    if not any(pane.pane_id == pane_id and pane.coordinate == coordinate and pane.idempotency_key == effect
               for pane in state.panes):
        raise RexLabRefused("pane_not_owned", "scope", "Coordinate is not in the owned Rex lab arrangement")

    with Client(state_dir, run, bound["version"]) as client:
        def card(active):
            source, body = rex_lua.verified_trial_fact(client, active.run_id, active.trial_id, active.revision)
            _, details = _project_pinned_trial(body, active.trial_id)
            heading = f"{active.trial_id} · {source} · r{active.revision}"
            return heading, tuple(json.dumps(details, indent=2, ensure_ascii=True).splitlines())

        title, lines = card(coordinate)

        def paint(screen):
            nonlocal coordinate, title, lines
            # The shared curses runner restores terminal modes on unwind and installs
            # its own signal handlers before entering this painter.
            signal.signal(signal.SIGHUP, rex_lua._raise_interrupt)
            signal.signal(signal.SIGTERM, rex_lua._raise_interrupt)
            scroll = 0
            screen.timeout(500)
            while True:
                current = rex_lua._read_binding(lease_path)
                if current["token"] != bound["token"]:
                    raise RexLabRefused("stale_listener", "scope", "Originating Rex listener changed")
                if mode in {"open", "follow", "worker"}:
                    following = store.read().follow
                    if following and following.enabled and following.coordinate != coordinate:
                        coordinate = following.coordinate
                        title, lines = card(coordinate)
                        scroll = 0
                height, width = screen.getmaxyx()
                screen.erase()
                if height > 1 and width > 1:
                    screen.addstr(0, 0, fit_cells(title, width - 1))
                    for row, line in enumerate(lines[scroll:scroll + max(0, height - 2)], 1):
                        screen.addstr(row, 0, fit_cells(line, width - 1))
                screen.refresh()
                key = screen.getch()
                if key in (3, 4, 27, ord("q")):
                    return
                if key == curses.KEY_DOWN:
                    scroll = min(scroll + 1, max(0, len(lines) - max(1, height - 2)))
                elif key == curses.KEY_UP:
                    scroll = max(0, scroll - 1)

        status = PaneStatus.WAITING if mode == "compare_pin" else PaneStatus.WORKING
        print(pane_osc7501_marker(status, f"rexlab/{mode}", title=title), end="", flush=True)
        try:
            run_curses(paint, state_dir=state_dir)
        except KeyboardInterrupt:
            return
        finally:
            try:
                lease = rex_lua._read_binding(lease_path)
            except RexLuaRefused as error:
                if error.code != "listener_required":
                    raise
                lease = None
            if lease is not None and lease["token"] == bound["token"]:
                dispatch_lab_action(store, {
                    "schema": REX_LAB_CONTRACT_SCHEMA, "action": "lab_pane_closed",
                    "pane_id": pane_id, "idempotency_key": effect,
                }, session_id=session, block_id=block)


def run_studio_cli(
    args: Mapping[str, Any], *, python_bin: str | None = None,
    client: Client | None = None, workspace: Path | None = None,
) -> dict[str, Any]:
    """Validate flags for read-tier `rex-view studio`, optionally opening an isolated Rex split pane."""
    pack = args.get("pack")
    raw_source = args.get("source")
    raw_sock = args.get("control_sock")
    raw_panel_id = args.get("panel_id") or "studio"
    try:
        view_toml = resolve_pack_view(pack) if isinstance(pack, str) else resolve_pack_view("")
        panel_id = validate_panel_id(raw_panel_id)
        if raw_sock is not None:
            control_sock = validate_control_socket_path(raw_sock)
        elif client is None or workspace is None:
            control_sock = default_control_socket_path(panel_id)
        else:
            from .session_glyph import studio_socket_for

            control_sock = validate_control_socket_path(studio_socket_for(client, workspace, panel_id))
    except (OSError, ValueError) as exc:
        raise RexLabRefused("invalid_studio_request", "studio", str(exc)) from exc
    source = Path(raw_source) if raw_source is not None else None
    if source is None or source.is_symlink() or not source.exists():
        raise RexLabRefused("invalid_studio_source", "studio", f"Studio source unavailable: {raw_source}")
    py = sys.executable if python_bin is None else python_bin
    direction = str(args.get("direction") or "right")
    ratio = int(args.get("ratio") if args.get("ratio") is not None else 50)
    label = args.get("label") or f"studio:{pack}"
    rex_bin = str(args.get("rex_bin") or _DEFAULT_REX_BIN)
    socket = args.get("socket")
    wants_apply = bool(args.get("apply"))
    if wants_apply and not socket:
        raise RexLabRefused(
            "explicit_endpoint_required",
            "transport",
            "Applying studio pane requires an explicit --socket unix:/path endpoint.",
        )
    custody = (StudioCustody(client.state.resolve(), workspace.resolve(), client.run)
               if client is not None and workspace is not None and client.viewer is None else None)
    try:
        child_argv = build_studio_child_argv(
            pack, source, control_sock=control_sock, panel_id=panel_id, python_bin=py, custody=custody,
        )
    except (ValueError, RegistryError) as exc:
        raise RexLabRefused("invalid_studio_request", "studio", str(exc)) from exc
    receipt: dict[str, Any] = {
        "action": "studio",
        "tier": "read",
        "pack": pack,
        "view_toml": str(view_toml),
        "source": str(source),
        "panel_id": panel_id,
        "control_sock": str(control_sock),
        "argv": child_argv,
        "applied": False,
    }
    if socket is not None:
        session_id = args.get("session")
        anchor_block = args.get("block")
        split_argv = build_studio_split_argv(
            pack,
            source,
            endpoint=socket,
            control_sock=control_sock,
            panel_id=panel_id,
            session_id=session_id,
            anchor_block=anchor_block,
            direction=direction,
            ratio=ratio,
            label=label,
            rex_bin=rex_bin,
            python_bin=py,
            custody=custody,
        )
        receipt["split_argv"] = split_argv
        if wants_apply:
            scoped_session, scoped_block = _scope(session_id, anchor_block)
            host = IsolatedRexHost(socket, rex_bin=rex_bin)
            caps = probe_rex_capabilities(host)
            created = host.open_pane(
                child_argv,
                session_id=scoped_session,
                anchor_block=scoped_block,
                direction=direction,
                ratio=ratio,
                label=label,
                focus=False,
                keep_open=True,
            )
            receipt["capabilities"] = caps.to_dict()
            receipt["applied"] = True
            receipt["pane"] = created
    return receipt


def emit_lab_result(receipt: Mapping[str, Any], *, as_json: bool) -> None:
    """Write formatted `rex-view` lab output to stdout."""
    print(json.dumps(receipt) if as_json else format_lab_receipt(receipt))


def emit_lab_refusal(refusal: RexLuaRefused, *, as_json: bool) -> None:
    """Write formatted `rex-view` lab refusal to stderr."""
    print(json.dumps({"error": refusal.payload()}) if as_json else format_lab_refusal(refusal), file=sys.stderr)
