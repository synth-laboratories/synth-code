"""Rex API-24 research-lab Lua emitter, layout planner, installer, and isolated host helper.

Matches `synth_glyph` 0.0.3 (`compute_split_ratio`, `build_rex_open_command`,
`generate_rex_lua`) conventions verbatim while routing all state authority
through `synth_code.rex_lab` and keeping chrome concise without instructional prose.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS
from .omission import clip_chars
from .rex_environment import Reach, rex_environment
from .rex_lab import (
    LAB_BRIDGE_ACTIONS,
    REX_LAB_CONTRACT_SCHEMA,
    CapabilitySnapshot,
    Coordinate,
    LabAction,
    PaneStatus,
    RexLabRefused,
    RunKind,
    audit_rex_capabilities,
    derive_idempotency_key,
    pane_osc7501_marker,
    validate_identifier,
    validate_revision,
)
from .rex_lua import _scope
from .view import fit_cells

__all__ = [
    "DEFAULT_KEY_PREFIX",
    "SPLIT_DIRECTIONS",
    "TARGET_WIDTHS",
    "CustomActionSpec",
    "IsolatedRexHost",
    "build_pane_marker_argv",
    "build_rex_split_argv",
    "build_viewer_argv",
    "compute_split_ratio",
    "generate_rex_lab_lua",
    "install_rex_lab_lua",
    "layout_plan",
    "lua_quote",
    "render_pane_header",
]

DEFAULT_KEY_PREFIX = "alt+r"
TARGET_WIDTHS: tuple[int, ...] = (48, 80, 96, 120, 160)
SPLIT_DIRECTIONS: frozenset[str] = frozenset({"right", "left", "above", "below"})
_SPLIT_RATIO_BOUNDS: tuple[int, int] = (35, 68)
_COMPACT_WIDTH_THRESHOLD = LIMITS.split_width - 8
_KEY_PREFIX_RE = re.compile(r"^[a-z0-9+_-]{1,24}$")
_LUA_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\.lua$")
_MAX_LUA_STRING_CHARS = LIMITS.provider_tool_preview_line_bytes
_MAX_LABEL_CHARS = LIMITS.rex_pick_choice_chars_max
_CLI_TIMEOUT_SECONDS = LIMITS.rex_lua_api_call_timeout_seconds
_SPLIT_TIMEOUT_SECONDS = LIMITS.rex_view_attach_timeout_seconds
_REASON_CHARS_MAX = LIMITS.rex_lua_refusal_reason_chars


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def lua_quote(value: str, *, field: str = "value", max_chars: int = _MAX_LUA_STRING_CHARS) -> str:
    """Return a safely escaped Lua double-quoted literal, refusing control characters."""
    if not isinstance(value, str):
        raise RexLabRefused(f"invalid_{field}", "lua_emit", f"{field} must be a string")
    if len(value) > max_chars:
        raise RexLabRefused(
            f"invalid_{field}", "lua_emit", f"{field} exceeds {max_chars} characters"
        )
    if _has_control_chars(value):
        raise RexLabRefused(
            f"invalid_{field}", "lua_emit", f"{field} contains forbidden control characters"
        )
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def compute_split_ratio(window_cols: int, target_cols: int = 96, min_cols: int = 48) -> int:
    """Compute a Rex split percentage matching `synth_glyph.studio.ops` (clamped 35..68)."""
    if type(window_cols) is not int or window_cols <= 0:
        raise RexLabRefused("invalid_window_cols", "layout", f"invalid window_cols: {window_cols}")
    if type(target_cols) is not int or target_cols <= 0:
        raise RexLabRefused("invalid_target_cols", "layout", f"invalid target_cols: {target_cols}")
    if type(min_cols) is not int or min_cols <= 0:
        raise RexLabRefused("invalid_min_cols", "layout", f"invalid min_cols: {min_cols}")
    low, high = _SPLIT_RATIO_BOUNDS
    desired = max(target_cols, min_cols)
    pct = round((desired / window_cols) * 100.0)
    return max(low, min(high, pct))


def build_rex_split_argv(
    child_cmd: Sequence[str],
    *,
    endpoint: str,
    session_id: str | None = None,
    anchor_block: str | None = None,
    direction: str = "right",
    ratio: int = 50,
    label: str | None = None,
    focus: bool = False,
    keep_open: bool = True,
    rex_bin: str = "rex",
) -> list[str]:
    """Build a shell-free `rex split --shell=none --json -- <argv>` command list."""
    if not isinstance(endpoint, str) or not endpoint.startswith("unix:") or _has_control_chars(endpoint):
        raise RexLabRefused(
            "explicit_endpoint_required",
            "transport",
            "An explicit unix: Rex endpoint is required to isolate server targeting.",
        )
    if direction not in SPLIT_DIRECTIONS:
        raise RexLabRefused("invalid_split_direction", "layout", f"Unsupported direction: {direction}")
    low, high = _SPLIT_RATIO_BOUNDS
    if type(ratio) is not int or ratio < low or ratio > high:
        raise RexLabRefused("invalid_split_ratio", "layout", f"ratio must be in {low}..{high}")
    if not child_cmd or not all(isinstance(arg, str) and arg and not _has_control_chars(arg) for arg in child_cmd):
        raise RexLabRefused("invalid_command", "layout", "child_cmd must contain non-empty printable strings")
    if session_id is not None and anchor_block is not None:
        session_id, anchor_block = _scope(session_id, anchor_block)
    elif session_id is not None:
        session_id, _ = _scope(session_id, "block:00000000-0000-0000-0000-000000000000")
    elif anchor_block is not None:
        _, anchor_block = _scope("session:00000000-0000-0000-0000-000000000000", anchor_block)

    argv = [
        rex_bin,
        "--autostart=false",
        "-S",
        endpoint,
        "split",
        f"--split={direction}",
        "--ratio",
        str(ratio),
        "--shell=none",
        "--json",
    ]
    if session_id is not None:
        argv.extend(["-s", session_id])
    if anchor_block is not None:
        argv.extend(["-b", anchor_block])
    if label is not None:
        if not isinstance(label, str) or not label.strip() or len(label) > _MAX_LABEL_CHARS or _has_control_chars(label):
            raise RexLabRefused("invalid_label", "layout", "Invalid Rex pane label")
        argv.extend(["--label", label])
    if keep_open:
        argv.append("--keep-open")
    argv.append("--focus" if focus else "--focus=false")
    argv.append("--")
    argv.extend(child_cmd)
    return argv


def build_viewer_argv(
    cli_argv: Sequence[str],
    state_dir: Path,
    coordinate: Coordinate,
    *,
    mode: str,
    width_cols: int,
    idempotency_key: str,
    baseline: Coordinate | None = None,
    pack: str | None = None,
    source: Path | str | None = None,
    session_id: str | None = None,
    block_id: str | None = None,
    pane_id: str | None = None,
) -> list[str]:
    """Build a strictly delimited argv sequence carrying validated lab coordinates."""
    if not cli_argv or not all(isinstance(w, str) and w and not _has_control_chars(w) for w in cli_argv):
        raise RexLabRefused("invalid_launcher", "layout", "cli_argv must contain printable words")
    if mode not in {"open", "follow", "compare_active", "compare_pin", "worker", "studio"}:
        raise RexLabRefused("invalid_mode", "layout", f"Unsupported viewer mode: {mode!r}")
    if mode == "studio":
        from .studio_pane import STUDIO_PACK_VIEWS

        if not isinstance(pack, str) or pack not in STUDIO_PACK_VIEWS:
            raise RexLabRefused("invalid_studio_pack", "layout", f"Unsupported studio pack: {pack!r}")
        source_text = str(source) if source is not None else ""
        if not source_text or _has_control_chars(source_text):
            raise RexLabRefused("invalid_studio_source", "layout", "Studio mode requires a printable source path")
    elif pack is not None or source is not None:
        raise RexLabRefused("invalid_mode", "layout", "pack and source are only valid for studio mode")
    validate_identifier(idempotency_key, "idempotency_key", stage="layout")
    resolved_state = str(state_dir)
    if _has_control_chars(resolved_state):
        raise RexLabRefused("invalid_state_dir", "layout", "state_dir contains control characters")
    argv = [
        *cli_argv,
        "--state",
        resolved_state,
        "rex-view",
        "studio" if mode == "studio" else "pane",
        "--width",
        str(width_cols),
        "--idempotency-key",
        idempotency_key,
    ]
    if mode != "studio":
        argv.extend(["--mode", mode])
        if session_id is not None or block_id is not None:
            session_id, block_id = _scope(session_id, block_id)
            argv.extend(["--anchor-session", session_id, "--anchor-block", block_id])
        if pane_id is not None:
            argv.extend(["--pane-id", validate_identifier(pane_id, "pane_id", stage="layout")])
    if mode == "studio":
        assert pack is not None and source is not None
        argv.extend(["--pack", pack, "--source", str(source)])
    if baseline is not None:
        argv.extend(
            [
                "--baseline-run",
                baseline.run_id,
                "--baseline-trial",
                baseline.trial_id,
                "--baseline-rev",
                str(baseline.revision),
            ]
        )
    argv.extend(["--", coordinate.run_id, coordinate.trial_id, str(coordinate.revision)])
    return argv


def build_pane_marker_argv(
    python_bin: str,
    coordinate: Coordinate,
    *,
    role: str,
    label: str,
    status: PaneStatus,
    width_cols: int,
    hold_seconds: int = _SPLIT_TIMEOUT_SECONDS,
) -> list[str]:
    """Build argv launching this module's concise PTY marker emitter (no shell)."""
    validate_identifier(role, "role", stage="layout")
    if not python_bin or _has_control_chars(python_bin):
        raise RexLabRefused("invalid_python_bin", "layout", "python_bin must be printable")
    if not label.strip() or len(label) > _MAX_LABEL_CHARS or _has_control_chars(label):
        raise RexLabRefused("invalid_label", "layout", "label must be printable")
    return [
        python_bin,
        "-P",
        "-m",
        "synth_code.rex_lab_lua",
        "--role",
        role,
        "--label",
        label,
        "--status",
        status.value,
        "--width",
        str(width_cols),
        "--hold",
        str(hold_seconds),
        "--",
        coordinate.run_id,
        coordinate.trial_id,
        str(coordinate.revision),
    ]


def render_pane_header(label: str, status: PaneStatus, coordinate: Coordinate, width_cols: int) -> str:
    """Render one concise single-line pane status header bounded strictly to `width_cols`."""
    badge = status.value
    if width_cols < _COMPACT_WIDTH_THRESHOLD:
        text = f"{badge} · {coordinate.trial_id} r{coordinate.revision}"
    else:
        text = f"{label} [{badge}] r{coordinate.revision}"
    return fit_cells(text, width_cols)


def layout_plan(
    action: LabAction,
    coordinate: Coordinate,
    *,
    session_id: str,
    block_id: str,
    run_kind: RunKind = RunKind.RESEARCH,
    width_cols: int = 96,
    pinned: Coordinate | None = None,
    worker_ids: Sequence[str] = (),
    cli_argv: Sequence[str] = ("synth-code",),
    state_dir: Path = Path("state"),
    receipt_idempotency_key: str | None = None,
    receipt_pane_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute a deterministic responsive Rex layout plan across target terminal widths."""
    session_id, block_id = _scope(session_id, block_id)
    ratio = compute_split_ratio(width_cols)
    stacked = width_cols < _COMPACT_WIDTH_THRESHOLD
    primary_direction = "below" if stacked else "right"
    tier = "compact" if stacked else "standard" if width_cols < LIMITS.transcript_width else "wide"

    if action is LabAction.COMPARE:
        if pinned is None:
            raise RexLabRefused("missing_pin", "compare", "Cannot plan compare without pinned coordinate")
        idem = derive_idempotency_key(
            action, session_id, block_id, coordinate, extra=(pinned.digest, width_cols)
        )
        entries = [
            ("compare_active", f"Active · {coordinate.trial_id}", coordinate, PaneStatus.WORKING, primary_direction, "compare_active", pinned),
            ("compare_pin", f"Pin · {pinned.trial_id}", pinned, PaneStatus.WAITING, "below" if stacked else "right", "compare_pin", None),
        ]
    elif action is LabAction.FOLLOW:
        idem = derive_idempotency_key(action, session_id, block_id, coordinate, extra=(width_cols,))
        entries = [
            ("follow", f"Follow · {coordinate.trial_id}", coordinate, PaneStatus.WORKING, primary_direction, "follow", None),
        ]
    elif action is LabAction.OPEN:
        clean_workers = tuple(validate_identifier(w, "worker_id", stage="layout") for w in worker_ids)
        idem = derive_idempotency_key(
            action, session_id, block_id, coordinate, extra=(run_kind.value, width_cols, *clean_workers)
        )
        if run_kind is RunKind.TRAINING:
            specs = [("overview", f"Run · {coordinate.run_id}"), ("trial", f"Trial · {coordinate.trial_id}"), ("trace", f"Trace · {coordinate.trial_id}")]
        elif run_kind is RunKind.CODE_POLICY_EVAL:
            specs = [("eval", f"Eval · {coordinate.run_id}"), ("trial", f"Trial · {coordinate.trial_id}"), ("receipt", f"Receipt · r{coordinate.revision}")]
        elif run_kind is RunKind.SWARM:
            specs = [("swarm", f"Swarm · {coordinate.run_id}"), ("trial", f"Trial · {coordinate.trial_id}")]
            specs.extend(("worker", f"Worker · {wid}") for wid in clean_workers)
        else:
            specs = [("overview", f"Run · {coordinate.run_id}"), ("trial", f"Trial · {coordinate.trial_id}")]
        entries = [
            (
                role,
                label,
                coordinate,
                PaneStatus.WORKING,
                primary_direction if idx == 0 else "below",
                "worker" if role == "worker" else "open",
                None,
            )
            for idx, (role, label) in enumerate(specs)
        ]
    else:
        raise RexLabRefused("layout_not_applicable", "layout", f"Action {action.value!r} has no split layout")

    if receipt_idempotency_key is not None:
        idem = receipt_idempotency_key

    panes = []
    for idx, (role, raw_label, coord, pstatus, direction, mode, base) in enumerate(entries):
        label = fit_cells(raw_label, width_cols)
        command = build_viewer_argv(
            cli_argv,
            state_dir,
            coord,
            mode=mode,
            width_cols=width_cols,
            idempotency_key=idem,
            baseline=base,
            session_id=session_id,
            block_id=block_id,
            pane_id=receipt_pane_ids[idx] if receipt_pane_ids else None,
        )
        panes.append(
            {
                "index": idx,
                "role": role,
                "label": label,
                "header": render_pane_header(label, pstatus, coord, width_cols),
                "status": pstatus.value,
                "direction": direction,
                "ratio": ratio,
                "coordinate": coord.to_dict(),
                "osc8_uri": coord.uri,
                "osc7501": pane_osc7501_marker(pstatus, f"rexlab/{role}", title=label),
                "command": command,
            }
        )
    return {
        "schema": REX_LAB_CONTRACT_SCHEMA,
        "action": action.value,
        "run_kind": run_kind.value,
        "width_cols": width_cols,
        "tier": tier,
        "ratio": ratio,
        "idempotency_key": idem,
        "panes": panes,
    }


@dataclass(frozen=True, slots=True)
class CustomActionSpec:
    """Declarative researcher-authored Rex action bound to the typed bridge allowlist."""

    name: str
    title: str
    bridge_action: str
    params: Mapping[str, str | int | bool] = ()  # type: ignore[assignment]

    def __post_init__(self) -> None:
        validate_identifier(self.name, "action_name", stage="lua_emit")
        if self.bridge_action not in LAB_BRIDGE_ACTIONS:
            raise RexLabRefused(
                "unsupported_action",
                "lua_emit",
                f"Custom action must target an allowlisted lab bridge action, got {self.bridge_action!r}",
            )
        if not self.title.strip() or len(self.title) > _MAX_LABEL_CHARS or _has_control_chars(self.title):
            raise RexLabRefused("invalid_title", "lua_emit", "Custom action title must be concise printable text")
        if not isinstance(self.params, Mapping):
            object.__setattr__(self, "params", {})
        for key, value in self.params.items():
            validate_identifier(key, "param_key", stage="lua_emit")
            if isinstance(value, str):
                validate_identifier(value, "param_value", stage="lua_emit")
            elif type(value) not in (int, bool):
                raise RexLabRefused(
                    "invalid_param_value",
                    "lua_emit",
                    f"Unsupported param value type for {key!r}",
                )


def _lua_scalar(value: str | int | bool, field: str) -> str:
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    return lua_quote(value, field=field)


def generate_rex_lab_lua(
    *,
    launcher: Sequence[str] = ("synth-code",),
    key_prefix: str = DEFAULT_KEY_PREFIX,
    bind_keys: bool = False,
    glyph_sock: str | None = None,
    run_kind: RunKind = RunKind.RESEARCH,
    custom_actions: Sequence[CustomActionSpec] = (),
) -> str:
    """Emit a deterministic, opt-in Rex API-24 Lua module (never writes config files)."""
    if not launcher or not all(isinstance(w, str) and w for w in launcher):
        raise RexLabRefused("invalid_launcher", "lua_emit", "launcher must be a non-empty argv sequence")
    if not isinstance(key_prefix, str) or _KEY_PREFIX_RE.fullmatch(key_prefix) is None:
        raise RexLabRefused("invalid_key_prefix", "lua_emit", f"Invalid key_prefix: {key_prefix!r}")
    launcher_items = ", ".join(lua_quote(word, field="launcher_arg") for word in launcher)
    glyph_line = (
        f"local GLYPH_SOCK = {lua_quote(glyph_sock, field='glyph_sock')}\n"
        if glyph_sock is not None
        else "local GLYPH_SOCK = nil\n"
    )
    schema_lit = lua_quote(REX_LAB_CONTRACT_SCHEMA, field="schema")
    kind_lit = lua_quote(run_kind.value, field="run_kind")
    prefix_clean = key_prefix
    bind_prefix = "" if bind_keys else "-- "

    custom_blocks: list[str] = []
    for spec in custom_actions:
        fields = [
            f"schema = {schema_lit}",
            f"action = {lua_quote(spec.bridge_action, field='bridge_action')}",
        ]
        for key in sorted(spec.params):
            fields.append(f"[{lua_quote(key, field='param_key')}] = {_lua_scalar(spec.params[key], key)}")
        action_name = lua_quote(f"synth_code_lab_custom_{spec.name}", field="action_name")
        action_title = lua_quote(spec.title, field="title")
        custom_blocks.append(
            "rex.action {\n"
            f"  name = {action_name},\n"
            f"  title = {action_title},\n"
            '  category = "Synth Code Lab",\n'
            "  run = function(ctx)\n"
            "    require_human(ctx)\n"
            f"    return lab_bridge(ctx, {{ {', '.join(fields)} }})\n"
            "  end,\n"
            "}\n"
        )
    custom_section = ("\n" + "\n".join(custom_blocks)) if custom_blocks else ""

    return (
        "-- Opt-in Synth Code research-lab bindings for Rex.\n"
        f"-- Contract schema: {REX_LAB_CONTRACT_SCHEMA}\n"
        f"local LAB_SCHEMA = {schema_lit}\n"
        f"local DEFAULT_RUN_KIND = {kind_lit}\n"
        f"local LAUNCHER = {{ {launcher_items} }}\n"
        f"{glyph_line}"
        'local TERMINAL_SHELL = "com.superlogical.terminal.shell"\n'
        "\n"
        "local function require_human(ctx)\n"
        '  if ctx.origin ~= "palette" and ctx.origin ~= "key" then\n'
        '    error("Run from palette or keybind", 0)\n'
        "  end\n"
        "end\n"
        "\n"
        "local function lab_bridge(ctx, payload)\n"
        "  if not ctx.session_id or not ctx.block_id or ctx.server then\n"
        '    error("Local Rex session and block required", 0)\n'
        "  end\n"
        "  local argv = {}\n"
        "  for _, word in ipairs(LAUNCHER) do\n"
        "    argv[#argv + 1] = word\n"
        "  end\n"
        '  for _, word in ipairs({ "rex", "bridge", "--session", ctx.session_id, "--block", ctx.block_id }) do\n'
        "    argv[#argv + 1] = word\n"
        "  end\n"
        "  local encoded, encode_err = rex.json.encode(payload)\n"
        "  if not encoded then error(encode_err, 0) end\n"
        "  local res, exec_err = rex.exec(argv, { stdin = encoded, timeout = 25 })\n"
        "  if not res then error(exec_err, 0) end\n"
        "  if not res.ok then\n"
        "    local refused = rex.json.decode(res.stderr)\n"
        '    if type(refused) == "table" and type(refused.error) == "table" then\n'
        '      error(tostring(refused.error.code) .. ": " .. tostring(refused.error.detail or "refused"), 0)\n'
        "    end\n"
        '    error("lab_bridge_failed: exit " .. tostring(res.code), 0)\n'
        "  end\n"
        "  local body, decode_err = rex.json.decode(res.stdout)\n"
        "  if not body then error(decode_err, 0) end\n"
        "  return body\n"
        "end\n"
        "\n"
        "local SPLIT_AXES = {\n"
        '  right = { "horizontal", "after" }, left = { "horizontal", "before" },\n'
        '  below = { "vertical", "after" }, above = { "vertical", "before" },\n'
        "}\n"
        "local function apply_panes(ctx, receipt)\n"
        '  if type(receipt.layout_commands) ~= "table" then return receipt end\n'
        "  local anchor = ctx.block_id\n"
        "  for _, spec in ipairs(receipt.layout_commands) do\n"
        "    local mapped = SPLIT_AXES[spec.direction]\n"
        '    if not mapped then error("invalid_split_direction: " .. tostring(spec.direction), 0) end\n'
        "    local created, err = rex.session.new_split {\n"
        "      anchor_id = anchor, direction = mapped[1], side = mapped[2], focus = false,\n"
        "      layout = { block = {\n"
        "        flavor = TERMINAL_SHELL, label = spec.label,\n"
        '        options = { shell = "none", command = spec.command },\n'
        "      } },\n"
        "    }\n"
        "    if not created then error(err, 0) end\n"
        "    if created.block_ids and created.block_ids[1] then anchor = created.block_ids[1] end\n"
        "  end\n"
        "  return receipt\n"
        "end\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_open",\n'
        '  title = "Synth Code: Open run layout",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    local receipt = lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_open", run_kind = DEFAULT_RUN_KIND })\n'
        "    return apply_panes(ctx, receipt)\n"
        "  end,\n"
        "}\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_follow",\n'
        '  title = "Synth Code: Follow active trial",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    return lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_follow", enabled = "toggle" })\n'
        "  end,\n"
        "}\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_compare",\n'
        '  title = "Synth Code: Compare with pinned",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    local receipt = lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_compare" })\n'
        "    return apply_panes(ctx, receipt)\n"
        "  end,\n"
        "}\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_pin",\n'
        '  title = "Synth Code: Pin active trial",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    return lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_pin", mode = "toggle" })\n'
        "  end,\n"
        "}\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_attention",\n'
        '  title = "Synth Code: Go to waiting pane",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    local receipt = lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_attention" })\n'
        '    if type(receipt.pane) == "table" and type(receipt.pane.block_id) == "string" then\n'
        "      local focused, err = rex.session.focus_block { block_id = receipt.pane.block_id }\n"
        "      if not focused then error(err, 0) end\n"
        "    end\n"
        "    return receipt\n"
        "  end,\n"
        "}\n"
        "\n"
        "rex.action {\n"
        '  name = "synth_code_lab_save_layout",\n'
        '  title = "Synth Code: Save run layout",\n'
        '  category = "Synth Code Lab",\n'
        "  run = function(ctx)\n"
        "    require_human(ctx)\n"
        '    return lab_bridge(ctx, { schema = LAB_SCHEMA, action = "lab_save_arrangement", workflow_id = DEFAULT_RUN_KIND, run_kind = DEFAULT_RUN_KIND })\n'
        "  end,\n"
        "}\n"
        f"{custom_section}\n"
        f"-- Lab keybindings (prefix: {prefix_clean})\n"
        f'{bind_prefix}rex.bind("{prefix_clean} o", "synth_code_lab_open")\n'
        f'{bind_prefix}rex.bind("{prefix_clean} f", "synth_code_lab_follow")\n'
        f'{bind_prefix}rex.bind("{prefix_clean} c", "synth_code_lab_compare")\n'
        f'{bind_prefix}rex.bind("{prefix_clean} p", "synth_code_lab_pin")\n'
        f'{bind_prefix}rex.bind("{prefix_clean} n", "synth_code_lab_attention")\n'
        f'{bind_prefix}rex.bind("{prefix_clean} s", "synth_code_lab_save_layout")\n'
        "return { schema = LAB_SCHEMA, glyph_sock = GLYPH_SOCK }\n"
    )


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    dir_fd = os.open(directory, flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _write_private_atomic(target: Path, data: bytes) -> None:
    parent = target.parent
    tmp_path = parent / f".{target.name}.{uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as staging:
            fd = -1
            staging.write(data)
            staging.flush()
            os.fsync(staging.fileno())
        os.replace(tmp_path, target)
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _read_existing_lua(path: Path, filename: str) -> bytes | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RexLabRefused("config_conflict", "setup", f"Rex lab module {filename!r} must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RexLabRefused("config_conflict", "setup", f"Rex lab module {filename!r} must not be a symlink") from exc
        raise RexLabRefused("setup_io_error", "setup", f"Could not read {filename!r}: {exc}") from exc
    with os.fdopen(fd, "rb") as stream:
        return stream.read()


def install_rex_lab_lua(
    config_dir: Path,
    *,
    contents: str | None = None,
    filename: str = "synth_code_lab.lua",
    force: bool = False,
) -> dict[str, Any]:
    """Atomically install (`0o600`) the generated Lua module without touching `init.lua`."""
    if _LUA_FILENAME_RE.fullmatch(filename) is None or ".." in filename:
        raise RexLabRefused("invalid_filename", "setup", f"Invalid Lua filename: {filename!r}")
    rendered = (contents if contents is not None else generate_rex_lab_lua()).encode("utf-8")
    config_dir = Path(config_dir)
    try:
        dir_info = os.lstat(config_dir)
    except FileNotFoundError:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dir_info = os.lstat(config_dir)
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        raise RexLabRefused("invalid_config_dir", "setup", "Rex config directory must be a real directory")
    target = config_dir / filename
    existing = _read_existing_lua(target, filename)
    module_name = filename.removesuffix(".lua")
    receipt: dict[str, Any] = {
        "module": str(target),
        "enable": f'require("{module_name}")',
        "schema": REX_LAB_CONTRACT_SCHEMA,
    }
    if existing is None:
        _write_private_atomic(target, rendered)
        return receipt
    if existing == rendered:
        return receipt
    if not force:
        raise RexLabRefused(
            "config_conflict",
            "setup",
            f"Rex lab module {filename!r} already exists with different contents",
        )
    backup = target.with_name(f"{filename}.bak")
    _read_existing_lua(backup, backup.name)
    _write_private_atomic(backup, existing)
    _write_private_atomic(target, rendered)
    receipt["upgraded"] = True
    receipt["backup"] = str(backup)
    return receipt


class IsolatedRexHost:
    """Scoped Rex CLI client requiring an explicit isolated `unix:` socket endpoint."""

    def __init__(self, endpoint: str, *, rex_bin: str = "rex") -> None:
        if not isinstance(endpoint, str) or not endpoint.startswith("unix:") or _has_control_chars(endpoint):
            raise RexLabRefused(
                "explicit_endpoint_required",
                "transport",
                "IsolatedRexHost requires an explicit unix: socket endpoint.",
            )
        self.endpoint = endpoint
        self.rex_bin = rex_bin
        self._env = rex_environment(reach=Reach.NAMED)
        self._capabilities: Any = None

    def server_capabilities(self, *, refresh: bool = False):
        from .rex_view import detect_rex_server_capabilities

        if refresh or self._capabilities is None:
            self._capabilities = detect_rex_server_capabilities(
                server=self.endpoint,
                rex_bin=self.rex_bin,
                env=self._env,
                timeout=_CLI_TIMEOUT_SECONDS,
            )
        return self._capabilities

    def _run(self, argv: Sequence[str], *, timeout_seconds: float, stage: str) -> dict[str, Any]:
        try:
            proc = subprocess.run(
                argv,
                env=self._env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RexLabRefused("rex_timeout_in_doubt", stage, "Rex CLI call timed out") from exc
        except OSError as exc:
            raise RexLabRefused("rex_unavailable", stage, f"Could not run rex: {exc}") from exc
        if proc.returncode != 0:
            reason = clip_chars((proc.stderr or proc.stdout).strip(), _REASON_CHARS_MAX)
            raise RexLabRefused("rex_command_failed", stage, f"exit {proc.returncode}: {reason}")
        try:
            body = json.loads(proc.stdout)
        except ValueError as exc:
            raise RexLabRefused("rex_invalid_json", stage, "Rex CLI returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise RexLabRefused("rex_invalid_json", stage, "Rex CLI reply was not an object")
        return body

    def json(self, *args: str, stage: str = "call") -> dict[str, Any]:
        return self._run(
            [self.rex_bin, "--autostart=false", "-S", self.endpoint, *args],
            timeout_seconds=_CLI_TIMEOUT_SECONDS,
            stage=stage,
        )

    def audit(self) -> CapabilitySnapshot:
        return audit_rex_capabilities(
            self.json("whoami", "--json", stage="audit"),
            self.json("api", "describe", "block.close", "--json", stage="audit"),
            self.json("api", "call", "block_creator.list", "{}", stage="audit"),
        )

    def methods(self) -> frozenset[str]:
        """The names this server lists in its own ``help.all``."""
        listed = self.json("api", "call", "help.all", "{}", stage="audit").get("methods")
        if not isinstance(listed, list) or not all(isinstance(row, dict) and type(row.get("name")) is str for row in listed):
            raise RexLabRefused("rex_method_list_invalid", "audit", "Rex did not list its methods")
        return frozenset(row["name"] for row in listed)

    def open_pane(
        self,
        child_cmd: Sequence[str],
        *,
        session_id: str,
        anchor_block: str,
        direction: str = "right",
        ratio: int = 50,
        label: str | None = None,
        focus: bool = False,
        keep_open: bool = True,
        operation_id: str | None = None,
        run_id: str | None = None,
        role: str | None = None,
        target: str | None = None,
        idempotency_key: str | None = None,
        capabilities: Any = None,
        max_attempts: int = 2,
    ) -> dict[str, Any]:
        from .rex_view import (
            build_new_split_payload,
            compute_split_idempotency_key,
            supports_idempotent_split,
        )

        # Validate all split inputs via the strict builder regardless of transport.
        argv = build_rex_split_argv(
            child_cmd,
            endpoint=self.endpoint,
            session_id=session_id,
            anchor_block=anchor_block,
            direction=direction,
            ratio=ratio,
            label=label,
            focus=focus,
            keep_open=keep_open,
            rex_bin=self.rex_bin,
        )
        caps = self.server_capabilities() if capabilities is None else capabilities
        if supports_idempotent_split(caps):
            key = (
                idempotency_key
                if idempotency_key is not None
                else compute_split_idempotency_key(
                    operation_id=operation_id,
                    run_id=run_id,
                    anchor_block=anchor_block,
                    role=role or label or direction,
                    target=target
                    if target is not None
                    else json.dumps(list(child_cmd), separators=(",", ":")),
                    session_id=session_id,
                )
            )
            payload = build_new_split_payload(
                anchor_block,
                child_cmd,
                direction=direction,
                ratio=ratio,
                label=label,
                focus=focus,
                keep_open=keep_open,
                idempotency_key=key,
            )
            api_argv = [
                self.rex_bin,
                "--autostart=false",
                "-S",
                self.endpoint,
                "api",
                "call",
                "-s",
                session_id,
                "session.new_split",
                json.dumps(payload),
            ]
            attempts = max(1, min(LIMITS.rex_split_attempts_max, max_attempts))
            for attempt in range(attempts):
                try:
                    return self._run(api_argv, timeout_seconds=_SPLIT_TIMEOUT_SECONDS, stage="split")
                except RexLabRefused as error:
                    if error.code not in {"rex_timeout_in_doubt", "rex_invalid_json"} or attempt + 1 >= attempts:
                        raise
        return self._run(argv, timeout_seconds=_SPLIT_TIMEOUT_SECONDS, stage="split")

    def resize_pane(self, session_id: str, block_id: str, columns: int, rows: int = 24) -> dict[str, Any]:
        session_id, block_id = _scope(session_id, block_id)
        return self.json(
            "block",
            "call",
            "-s",
            session_id,
            "-b",
            block_id,
            "resize",
            json.dumps({"columns": columns, "rows": rows}),
            stage="resize",
        )

    def set_block_label(self, session_id: str, block_id: str, label: str) -> dict[str, Any]:
        session_id, block_id = _scope(session_id, block_id)
        if not label.strip() or len(label) > _MAX_LABEL_CHARS or _has_control_chars(label):
            raise RexLabRefused("invalid_label", "label", "Invalid block label")
        return self.json(
            "api",
            "call",
            "-s",
            session_id,
            "session.set_block_label",
            json.dumps({"block_id": block_id, "label": label}),
            stage="label",
        )

    def session_view(self, session_id: str) -> dict[str, Any]:
        session_id, _ = _scope(session_id, "block:00000000-0000-0000-0000-000000000000")
        return self.json("api", "call", "-s", session_id, "session.view", "{}", stage="view")

    def close_pane_atomic(self, session_id: str, block_id: str, expected_label: str) -> dict[str, Any]:
        session_id, block_id = _scope(session_id, block_id)
        if not expected_label.strip() or len(expected_label) > _MAX_LABEL_CHARS or _has_control_chars(expected_label):
            raise RexLabRefused("invalid_label", "close_pane", "Invalid expected_label")
        self.audit().require_atomic_close(stage="close_pane")
        return self.json(
            "api",
            "call",
            "-s",
            session_id,
            "block.close",
            json.dumps({"session_id": session_id, "block_id": block_id, "expected_label": expected_label}),
            stage="close_pane",
        )

    def open_webview(self, url: str) -> dict[str, Any]:
        self.audit().require_webview(stage="webview")
        return {"supported": True, "url": url}


def _pane_marker_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="synth_code.rex_lab_lua")
    parser.add_argument("--role", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--status", choices=[item.value for item in PaneStatus], required=True)
    parser.add_argument("--width", type=int, required=True)
    parser.add_argument("--hold", type=int, default=_SPLIT_TIMEOUT_SECONDS)
    parser.add_argument("run_id")
    parser.add_argument("trial_id")
    parser.add_argument("revision", type=int)
    args = parser.parse_args(argv)

    coord = Coordinate(
        run_id=validate_identifier(args.run_id, "run_id"),
        trial_id=validate_identifier(args.trial_id, "trial_id"),
        revision=validate_revision(args.revision),
    )
    role = validate_identifier(args.role, "role")
    pstatus = PaneStatus(args.status)
    header = render_pane_header(args.label, pstatus, coord, args.width)
    osc7501 = pane_osc7501_marker(pstatus, f"rexlab/{role}", title=args.label)
    osc8 = f"\x1b]8;;{coord.uri}\x1b\\{header}\x1b]8;;\x1b\\"
    sys.stdout.write(osc7501 + "\x1b[2J\x1b[H" + osc8 + "\r\n")
    sys.stdout.flush()

    stop = False

    def _handle(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    deadline = time.monotonic() + max(0, args.hold)
    while not stop and time.monotonic() < deadline:
        time.sleep(LIMITS.rex_lua_listener_poll_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(_pane_marker_main())
