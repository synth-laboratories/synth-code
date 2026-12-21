"""Open a specific saved event in an explicitly selected Rex pane, without shell injection."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

from .history import events
from .limits import LIMITS
from .rex_client_ops import (
    DEFAULT_UNDOABLE_CLOSE_SECS,
    close_block_undoable,
    make_rex_idempotency_key,
    reverse_focus_history,
)
from .rex_client_ops import (
    RexApiCaller as RexClientApiCaller,
)
from .rex_layers import (
    Bounds,
    LayerState,
    MoveBlockResult,
    RevisionResult,
    RexLayerClient,
    RexLayerError,
    RexTransportError,
    SplitDirection,
    SplitSide,
    attach_detached_block,
    detach_block,
    open_floating_layer,
    set_floating_layer_state,
)
from .rex_layers import (
    RexApiCaller as RexLayerApiCaller,
)
from .rex_panel_count import remember_panel
from .rex_protocol import OSC7577_TOKEN_ENV, scrub_osc7577_env
from .view_intent import ViewIntent

IDEMPOTENT_SPLIT_MIN_API_REVISION = 37
FLOATING_LAYERS_MIN_API_REVISION = 37
IDEMPOTENCY_KEY_MAX_BYTES = LIMITS.rex_operation_key_bytes
DEFAULT_SPLIT_RETRY_ATTEMPTS = LIMITS.rex_split_attempts
_MAX_SPLIT_RETRY_ATTEMPTS = LIMITS.rex_split_attempts_max
REX_TERMINAL_SHELL_FLAVOR = "com.superlogical.terminal.shell"
_SPLIT_DIRECTION_AXES: Mapping[str, tuple[str, str]] = {
    "right": ("horizontal", "after"),
    "left": ("horizontal", "before"),
    "below": ("vertical", "after"),
    "above": ("vertical", "before"),
}
_RETRYABLE_SPLIT_REFUSAL_CODES = frozenset(
    {"rex_tool_outcome_in_doubt", "rex_tool_reply_in_doubt", "rex_tool_split_in_doubt"}
)


@dataclass(frozen=True, slots=True)
class RexServerCapabilities:
    """Detected Rex server version and API capabilities."""

    rex_version: str | None = None
    api_revision: int | None = None
    idempotent_split: bool = False
    floating_layers: bool = False
    new_layer: bool = False
    float_block: bool = False
    detach_block: bool = False
    reachable: bool = False
    endpoint: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reachable": self.reachable,
            "endpoint": self.endpoint,
            "rex_version": self.rex_version,
            "api_revision": self.api_revision,
            "idempotent_split": self.idempotent_split,
            "floating_layers": self.floating_layers,
            "floating_layer_methods": {
                "session.new_layer": self.new_layer,
                "session.float_block": self.float_block,
                "session.detach_block": self.detach_block,
            },
        }


def supports_idempotent_split(capabilities: RexServerCapabilities | None) -> bool:
    """Return True when the connected Rex server supports `session.new_split` `idempotency_key`."""
    if capabilities is None:
        return False
    return bool(
        capabilities.idempotent_split
        or (
            capabilities.api_revision is not None
            and capabilities.api_revision >= IDEMPOTENT_SPLIT_MIN_API_REVISION
        )
    )


def supports_floating_layers(capabilities: RexServerCapabilities | None) -> bool:
    """Return True when the connected Rex server supports native floating layer APIs."""
    if capabilities is None:
        return False
    return bool(
        capabilities.floating_layers
        or (
            capabilities.api_revision is not None
            and capabilities.api_revision >= FLOATING_LAYERS_MIN_API_REVISION
        )
    )


def _extract_api_revision(info: Mapping[str, Any]) -> int | None:
    for key in ("api_revision", "api_version", "protocol_version"):
        value = info.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def _schema_has_property(schema: Any, prop: str) -> bool:
    if not isinstance(schema, Mapping):
        return False
    props = schema.get("properties")
    if isinstance(props, Mapping) and prop in props:
        return True
    for nested_key in ("input_schema", "input", "params", "schema"):
        nested = schema.get(nested_key)
        if isinstance(nested, Mapping) and _schema_has_property(nested, prop):
            return True
    return False


def capabilities_from_server_info(
    info: Mapping[str, Any] | None,
    *,
    endpoint: str | None = None,
    schema_methods: Mapping[str, Any] | None = None,
) -> RexServerCapabilities:
    """Build `RexServerCapabilities` from a `server.version` / `whoami` payload."""
    if not isinstance(info, Mapping):
        return RexServerCapabilities(reachable=False, endpoint=endpoint)
    raw_version = info.get("rex_version") or info.get("version")
    rex_version = raw_version if isinstance(raw_version, str) and raw_version else None
    api_revision = _extract_api_revision(info)

    explicit_idempotent = False
    explicit_floating = False
    explicit_new_layer = False
    explicit_float_block = False
    explicit_detach_block = False

    advertised = info.get("capabilities")
    if isinstance(advertised, Mapping):
        if advertised.get("idempotent_split") is True:
            explicit_idempotent = True
        split_cap = advertised.get("session.new_split")
        if isinstance(split_cap, Mapping) and split_cap.get("idempotency_key") is True:
            explicit_idempotent = True
        if advertised.get("floating_layers") is True:
            explicit_floating = True
        if advertised.get("session.new_layer") is True:
            explicit_new_layer = True
        if advertised.get("session.float_block") is True:
            explicit_float_block = True
        if advertised.get("session.detach_block") is True:
            explicit_detach_block = True
    elif isinstance(advertised, (list, tuple, set, frozenset)):
        cap_set = {item for item in advertised if isinstance(item, str)}
        explicit_idempotent = "idempotent_split" in cap_set or "session.new_split.idempotency_key" in cap_set
        explicit_floating = "floating_layers" in cap_set
        explicit_new_layer = "session.new_layer" in cap_set
        explicit_float_block = "session.float_block" in cap_set
        explicit_detach_block = "session.detach_block" in cap_set

    if isinstance(schema_methods, Mapping):
        if _schema_has_property(schema_methods.get("session.new_split"), "idempotency_key"):
            explicit_idempotent = True
        if "session.new_layer" in schema_methods:
            explicit_new_layer = True
        if "session.float_block" in schema_methods:
            explicit_float_block = True
        if "session.detach_block" in schema_methods:
            explicit_detach_block = True

    rev_idempotent = api_revision is not None and api_revision >= IDEMPOTENT_SPLIT_MIN_API_REVISION
    rev_floating = api_revision is not None and api_revision >= FLOATING_LAYERS_MIN_API_REVISION

    idempotent_split = rev_idempotent or explicit_idempotent
    new_layer = rev_floating or explicit_floating or explicit_new_layer
    float_block = rev_floating or explicit_floating or explicit_float_block
    detach_block = rev_floating or explicit_floating or explicit_detach_block
    floating_layers = rev_floating or explicit_floating or (new_layer and float_block and detach_block)

    return RexServerCapabilities(
        rex_version=rex_version,
        api_revision=api_revision,
        idempotent_split=idempotent_split,
        floating_layers=floating_layers,
        new_layer=new_layer,
        float_block=float_block,
        detach_block=detach_block,
        reachable=True,
        endpoint=endpoint,
        raw=dict(info),
    )


def _rex_probe_env(env: Mapping[str, str] | None = None, *, keep_server_env: bool = False) -> dict[str, str]:
    scrubbed = scrub_osc7577_env(env)
    scrubbed.pop("REX_BLOCK", None)
    if not keep_server_env:
        scrubbed.pop("REX_SERVER", None)
    return scrubbed


def _parse_json_object(raw: str | bytes | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def detect_rex_server_capabilities(
    *,
    server: str | None = None,
    rex_bin: str = "rex",
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    runner: Callable[..., Any] | None = None,
) -> RexServerCapabilities:
    """Probe the connected Rex server's API revision and capabilities without autostart."""
    probe_timeout = LIMITS.rex_view_cli_timeout_seconds if timeout is None else timeout
    probe_env = _rex_probe_env(env, keep_server_env=server is None and env is not None)
    run_cmd = subprocess.run if runner is None else runner
    base = [rex_bin, "--autostart=false"]
    if server is not None:
        base.extend(["-S", server])

    for probe_args in (
        ("api", "call", "server.version", "{}"),
        ("whoami", "--json"),
    ):
        try:
            result = run_cmd(
                [*base, *probe_args],
                env=probe_env,
                capture_output=True,
                text=True,
                timeout=probe_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return RexServerCapabilities(reachable=False, endpoint=server)
        if result.returncode == 0:
            data = _parse_json_object(result.stdout)
            if data is not None:
                return capabilities_from_server_info(data, endpoint=server)
    return RexServerCapabilities(reachable=False, endpoint=server)


def compute_split_idempotency_key(
    *,
    operation_id: str | None = None,
    run_id: str | None = None,
    anchor_block: str | None = None,
    role: str | None = None,
    target: str | None = None,
    session_id: str | None = None,
) -> str:
    """Compute a deterministic, <=128-byte Rex `session.new_split` idempotency key."""
    payload = {
        "anchor_block": anchor_block or "",
        "operation_id": operation_id or "",
        "role": role or "",
        "run_id": run_id or "",
        "session_id": session_id or "",
        "target": target or "",
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    key = f"synth-split-v1-{digest}"
    assert len(key.encode("ascii")) <= IDEMPOTENCY_KEY_MAX_BYTES
    return key


def _validate_idempotency_key(key: str) -> str:
    if (
        not isinstance(key, str)
        or not key
        or len(key.encode("utf-8")) > IDEMPOTENCY_KEY_MAX_BYTES
        or any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in key)
    ):
        raise ValueError("Invalid Rex split idempotency_key")
    return key


def build_new_split_payload(
    anchor_block: str,
    command: Sequence[str],
    *,
    direction: str = "right",
    ratio: int = 50,
    label: str | None = None,
    focus: bool = False,
    keep_open: bool = False,
    cwd: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Build a Rex `session.new_split` JSON payload; omits `idempotency_key` unless supplied."""
    if direction not in _SPLIT_DIRECTION_AXES:
        raise ValueError(f"Unsupported Rex split direction: {direction!r}")
    if type(ratio) is not int or not 1 <= ratio <= 99:
        raise ValueError("Rex split ratio must be an integer between 1 and 99")
    if not command or not all(isinstance(arg, str) and arg for arg in command):
        raise ValueError("Rex split command must be a non-empty sequence of strings")
    axis, side = _SPLIT_DIRECTION_AXES[direction]
    before_ratio = ratio / 100.0 if side == "before" else (100 - ratio) / 100.0
    options: dict[str, Any] = {
        "shell": "none",
        "command": list(command),
    }
    if cwd is not None:
        options["cwd"] = cwd
    if keep_open:
        options["exit"] = {"on_completion": False}
    block_spec: dict[str, Any] = {
        "flavor": REX_TERMINAL_SHELL_FLAVOR,
        "options": options,
    }
    if label is not None:
        block_spec["label"] = label
    payload: dict[str, Any] = {
        "anchor_id": anchor_block,
        "direction": axis,
        "side": side,
        "focus": focus,
        "ratio": before_ratio,
        "layout": {"block": block_spec},
    }
    if idempotency_key is not None:
        payload["idempotency_key"] = _validate_idempotency_key(idempotency_key)
    return payload


def _build_legacy_split_argv(
    session_id: str,
    anchor_block: str,
    command: Sequence[str],
    *,
    direction: str = "right",
    ratio: int = 50,
    label: str | None = None,
    focus: bool = False,
    keep_open: bool = False,
    cwd: str | None = None,
) -> list[str]:
    argv = [
        "split",
        "-s",
        session_id,
        "-b",
        anchor_block,
        "--json",
        "--focus" if focus else "--focus=false",
    ]
    if direction != "right":
        argv.append(f"--split={direction}")
    if ratio != 50:
        argv.extend(["--ratio", str(ratio)])
    if keep_open:
        argv.append("--keep-open")
    if label is not None:
        argv.extend(["--label", label])
    if cwd is not None:
        argv.extend(["-c", cwd])
    argv.extend(["--shell", "none", "--", *command])
    return argv


def reconcile_split_by_label(
    session_id: str,
    label: str,
    *,
    server: str | None = None,
    rex_bin: str = "rex",
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    runner: Callable[..., Any] | None = None,
) -> str | None:
    """Read-only custody reconciliation fallback for API < 37 splits after uncertain ack."""
    if not label:
        return None
    run_cmd = subprocess.run if runner is None else runner
    cmd = [rex_bin, "--autostart=false"]
    if server is not None:
        cmd.extend(["-S", server])
    cmd.extend(["api", "call", "-s", session_id, "session.list_blocks", "{}"])
    try:
        result = run_cmd(
            cmd,
            env=_rex_probe_env(env),
            capture_output=True,
            text=True,
            timeout=LIMITS.rex_view_cli_timeout_seconds if timeout is None else timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    data = _parse_json_object(result.stdout)
    blocks = data.get("blocks") if data is not None else None
    if not isinstance(blocks, list):
        return None
    matches = [
        blk.get("block_id")
        for blk in blocks
        if isinstance(blk, Mapping)
        and blk.get("label") == label
        and blk.get("placement") == "placed"
        and isinstance(blk.get("block_id"), str)
        and blk["block_id"].startswith("block:")
    ]
    return matches[0] if len(matches) == 1 else None


def open_split(
    session_id: str,
    anchor_block: str,
    command: Sequence[str],
    *,
    direction: str = "right",
    ratio: int = 50,
    label: str | None = None,
    focus: bool = False,
    keep_open: bool = False,
    cwd: str | None = None,
    operation_id: str | None = None,
    run_id: str | None = None,
    role: str | None = None,
    target: str | None = None,
    idempotency_key: str | None = None,
    server: str | None = None,
    rex_bin: str = "rex",
    env: Mapping[str, str] | None = None,
    capabilities: RexServerCapabilities | None = None,
    max_attempts: int = DEFAULT_SPLIT_RETRY_ATTEMPTS,
    reconcile_on_doubt: bool = False,
    stage: str = "split",
    timeout: float | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Open a Rex split, using idempotent `session.new_split` on API >= 37 and custody fallback below."""
    if not session_id.startswith("session:") or not anchor_block.startswith("block:"):
        raise ValueError("Explicit Rex session and pane IDs are required")
    if type(max_attempts) is not int or not 1 <= max_attempts <= _MAX_SPLIT_RETRY_ATTEMPTS:
        raise ValueError(f"max_attempts must be between 1 and {_MAX_SPLIT_RETRY_ATTEMPTS}")

    clean_env = _rex_probe_env(env)
    call_timeout = LIMITS.rex_view_cli_timeout_seconds if timeout is None else timeout
    run_cmd = subprocess.run if runner is None else runner
    caps = (
        detect_rex_server_capabilities(
            server=server,
            rex_bin=rex_bin,
            env=clean_env,
            timeout=call_timeout,
            runner=run_cmd,
        )
        if capabilities is None
        else capabilities
    )

    base = [rex_bin, "--autostart=false"]
    if server is not None:
        base.extend(["-S", server])

    def _invoke(args: Sequence[str]) -> dict[str, Any]:
        try:
            result = run_cmd(
                [*base, *args],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=call_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise RexJobRefused("rex_tool_outcome_in_doubt", stage) from error
        except OSError as error:
            raise RexJobRefused("rex_tool_rex_unavailable", stage) from error
        if result.returncode:
            raise RexJobRefused("rex_tool_request_refused", stage)
        reply = _parse_json_object(result.stdout)
        if reply is None:
            raise RexJobRefused("rex_tool_reply_in_doubt", stage)
        blocks = reply.get("block_ids")
        if not isinstance(blocks, list) or not blocks or not all(
            isinstance(item, str) and item.startswith("block:") for item in blocks
        ):
            raise RexJobRefused("rex_tool_split_in_doubt", stage)
        return reply

    if supports_idempotent_split(caps):
        key = (
            _validate_idempotency_key(idempotency_key)
            if idempotency_key is not None
            else compute_split_idempotency_key(
                operation_id=operation_id,
                run_id=run_id,
                anchor_block=anchor_block,
                role=role,
                target=target,
                session_id=session_id,
            )
        )
        payload = build_new_split_payload(
            anchor_block,
            command,
            direction=direction,
            ratio=ratio,
            label=label,
            focus=focus,
            keep_open=keep_open,
            cwd=cwd,
            idempotency_key=key,
        )
        argv = ["api", "call", "-s", session_id, "session.new_split", json.dumps(payload)]
        last_error: RexJobRefused | None = None
        for attempt in range(max_attempts):
            try:
                return _invoke(argv)
            except RexJobRefused as error:
                if error.code not in _RETRYABLE_SPLIT_REFUSAL_CODES or attempt + 1 >= max_attempts:
                    raise
                last_error = error
        if last_error is not None:
            raise last_error
        raise RexJobRefused("rex_tool_outcome_in_doubt", stage)

    # API < 37 (e.g. API 24): never pass `idempotency_key` and never resend split
    # creation after an uncertain acknowledgement. Reconcile read-only if requested.
    legacy_argv = _build_legacy_split_argv(
        session_id,
        anchor_block,
        command,
        direction=direction,
        ratio=ratio,
        label=label,
        focus=focus,
        keep_open=keep_open,
        cwd=cwd,
    )
    try:
        return _invoke(legacy_argv)
    except RexJobRefused as error:
        if (
            reconcile_on_doubt
            and label is not None
            and error.code in _RETRYABLE_SPLIT_REFUSAL_CODES
        ):
            reconciled = reconcile_split_by_label(
                session_id,
                label,
                server=server,
                rex_bin=rex_bin,
                env=clean_env,
                timeout=call_timeout,
                runner=run_cmd,
            )
            if reconciled is not None:
                return {"block_ids": [reconciled], "reconciled": True}
        raise


def show(
    client,
    seq,
    session,
    block,
    *,
    capabilities: RexServerCapabilities | None = None,
    server: str | None = None,
):
    if not session.startswith("session:") or not block.startswith("block:"):
        raise ValueError("Explicit Rex session and pane IDs are required")
    event = next(events(client, after=seq - 1, until=seq), None)
    if event is None:
        raise ValueError("Unknown source cursor")
    cli = Path(sys.executable).parent / "synth-code"
    child_command = [
        str(cli),
        "--state",
        str(client.state.resolve()),
        "--run",
        client.run,
        "attach",
        "--event",
        str(seq),
    ]
    caps = (
        detect_rex_server_capabilities(server=server)
        if capabilities is None
        else capabilities
    )
    if supports_idempotent_split(caps):
        viewer = open_split(
            session,
            block,
            child_command,
            focus=False,
            operation_id=f"attach-event-{seq}",
            run_id=client.run,
            role="event-viewer",
            target=f"seq:{seq}",
            server=server,
            capabilities=caps,
            stage="show",
            timeout=LIMITS.rex_view_attach_timeout_seconds,
        )
    else:
        result = subprocess.check_output(
            [
                "rex",
                "split",
                "-s",
                session,
                "-b",
                block,
                "--json",
                "--focus=false",
                "--shell",
                "none",
                "--",
                *child_command,
            ],
            env=scrub_osc7577_env(),
            text=True,
            timeout=LIMITS.rex_view_attach_timeout_seconds,
        )
        viewer = json.loads(result)
    for child in viewer["block_ids"]:
        remember_panel(client, session, child)
    return {
        "run": client.run,
        "seq": seq,
        "session": session,
        "anchor": block,
        "viewer": viewer,
    }


def _build_panel_layer_client(
    *,
    server: str | None = None,
    rex_bin: str = "rex",
    caller: RexLayerApiCaller | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> RexLayerClient:
    call_timeout = (
        float(LIMITS.rex_view_cli_timeout_seconds) if timeout is None else float(timeout)
    )
    if caller is not None:
        return RexLayerClient(caller=caller, timeout_seconds=call_timeout)
    clean_env = _rex_probe_env(env)
    return RexLayerClient(
        server=server,
        rex_bin=rex_bin,
        timeout_seconds=call_timeout,
        environ=clean_env,
    )


def detach_panel(
    session_id: str,
    block_id: str,
    *,
    server: str | None = None,
    rex_bin: str = "rex",
    caller: RexLayerApiCaller | None = None,
    check_capability: bool = True,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> RevisionResult:
    """Detach a placed Rex block into the background while keeping its process alive."""
    layer_client = _build_panel_layer_client(
        server=server,
        rex_bin=rex_bin,
        caller=caller,
        timeout=timeout,
        env=env,
    )
    return detach_block(
        session_id,
        block_id,
        check_capability=check_capability,
        client=layer_client,
    )


def reattach_panel(
    session_id: str,
    block_id: str,
    anchor_id: str,
    *,
    direction: SplitDirection | str = SplitDirection.HORIZONTAL,
    side: SplitSide | str = SplitSide.AFTER,
    ratio: float | None = None,
    server: str | None = None,
    rex_bin: str = "rex",
    caller: RexLayerApiCaller | None = None,
    check_capability: bool = True,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> MoveBlockResult:
    """Reattach a detached Rex block beside ``anchor_id`` via ``session.move_block``."""
    resolved_direction: SplitDirection | str = direction
    resolved_side: SplitSide | str = side
    if isinstance(direction, str) and direction in _SPLIT_DIRECTION_AXES:
        resolved_direction, resolved_side = _SPLIT_DIRECTION_AXES[direction]
    layer_client = _build_panel_layer_client(
        server=server,
        rex_bin=rex_bin,
        caller=caller,
        timeout=timeout,
        env=env,
    )
    return attach_detached_block(
        session_id,
        block_id,
        anchor_id,
        direction=resolved_direction,
        side=resolved_side,
        ratio=ratio,
        check_capability=check_capability,
        client=layer_client,
    )


def minimize_panel(
    session_id: str,
    layer_id: str,
    *,
    server: str | None = None,
    rex_bin: str = "rex",
    caller: RexLayerApiCaller | None = None,
    check_capability: bool = True,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> RevisionResult:
    """Minimize a Rex floating layer without killing its running process."""
    layer_client = _build_panel_layer_client(
        server=server,
        rex_bin=rex_bin,
        caller=caller,
        timeout=timeout,
        env=env,
    )
    return set_floating_layer_state(
        session_id,
        layer_id,
        LayerState.MINIMIZED,
        focus=False,
        check_capability=check_capability,
        client=layer_client,
    )


def restore_panel(
    session_id: str,
    layer_id: str,
    *,
    focus: bool = False,
    server: str | None = None,
    rex_bin: str = "rex",
    caller: RexLayerApiCaller | None = None,
    check_capability: bool = True,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> RevisionResult:
    """Restore a minimized Rex floating layer back to normal presentation."""
    layer_client = _build_panel_layer_client(
        server=server,
        rex_bin=rex_bin,
        caller=caller,
        timeout=timeout,
        env=env,
    )
    return set_floating_layer_state(
        session_id,
        layer_id,
        LayerState.NORMAL,
        focus=focus,
        check_capability=check_capability,
        client=layer_client,
    )


def return_to_previous_block(
    *,
    session_id: str | None = None,
    window_id: str | None = None,
    not_session_id: str | None = None,
    not_window_id: str | None = None,
    cursor: int | None = None,
    server: str | None = None,
    client: str | None = None,
    caller: RexClientApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Jump focus back to the previous Rex block via ``focus_history.reverse``."""
    return reverse_focus_history(
        session_id=session_id,
        window_id=window_id,
        not_session_id=not_session_id,
        not_window_id=not_window_id,
        cursor=cursor,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def close_panel_undoable(
    session_id: str,
    block_id: str | None = None,
    *,
    window_id: str | None = None,
    undoable_for_secs: int = DEFAULT_UNDOABLE_CLOSE_SECS,
    keep_last: bool = False,
    server: str | None = None,
    client: str | None = None,
    caller: RexClientApiCaller | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Close a Rex block with an undo window via ``block.close(undoable_for_secs=...)``."""
    return close_block_undoable(
        session_id,
        block_id,
        window_id=window_id,
        undoable_for_secs=undoable_for_secs,
        keep_last=keep_last,
        server=server,
        client=client,
        caller=caller,
        timeout=timeout,
    )


def float_tool(
    client,
    sequence: int,
    block: str,
    *,
    capabilities: RexServerCapabilities | None = None,
    max_attempts: int = DEFAULT_SPLIT_RETRY_ATTEMPTS,
    bounds: Bounds | Sequence[float] | Mapping[str, float] = (0.1, 0.1, 0.8, 0.8),
    label: str = "Tool output",
    server: str | None = None,
    rex_bin: str = "rex",
) -> str:
    """Open a read-only tool stream as a native API 37 floating layer or fallback split."""
    from .rex_lua import _scope

    if client.viewer is not None:
        raise RexJobRefused("rex_tool_output_not_owned", "float_tool")
    _tool_start(client, sequence)
    anchor = _native_job_runner(block)("anchor", client.state)
    session, block = _scope(anchor["session_id"], block)
    if anchor["block_id"] != block:
        raise RexJobRefused("rex_tool_anchor_mismatch", "float_tool")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
    }
    child_command = [
        sys.executable,
        "-m",
        "synth_code.rex_view",
        str(client.state.resolve()),
        client.run,
        str(client.version),
        str(sequence),
    ]
    if capabilities is None:
        if (
            _rex_output is _DEFAULT_REX_OUTPUT
            or detect_rex_server_capabilities is not _DEFAULT_DETECT_CAPABILITIES
        ):
            capabilities = detect_rex_server_capabilities(
                server=server, rex_bin=rex_bin, env=environment
            )
        else:
            capabilities = RexServerCapabilities()

    attempts = max(1, min(_MAX_SPLIT_RETRY_ATTEMPTS, max_attempts))
    if supports_floating_layers(capabilities):
        layer_bounds = Bounds.from_any(bounds)
        key = make_rex_idempotency_key(
            "session.new_layer",
            f"tool-output-{sequence}",
            str(client.run),
            session,
            block,
        )
        retries = attempts - 1
        if _rex_output is not _DEFAULT_REX_OUTPUT:
            def _compat_caller(
                method: str,
                args: Mapping[str, Any] | None,
                sid: str | None,
            ) -> dict[str, Any]:
                argv: list[str] = []
                if server is not None:
                    argv.extend(["-S", server])
                argv.extend(["api", "call"])
                if sid is not None:
                    argv.extend(["-s", sid])
                argv.append(method)
                if args is not None:
                    argv.append(json.dumps(dict(args), separators=(",", ":")))
                try:
                    return _rex_output(argv, environment, stage="float_tool")
                except RexJobRefused as error:
                    raise RexTransportError(
                        error.code,
                        method,
                        str(error),
                        retryable=error.code in _RETRYABLE_SPLIT_REFUSAL_CODES,
                    ) from error

            layer_client = RexLayerClient(
                caller=_compat_caller,
                max_retries=retries,
                retry_delay_seconds=0.0,
            )
        else:
            layer_client = RexLayerClient(
                server=server,
                rex_bin=rex_bin,
                timeout_seconds=float(LIMITS.rex_view_cli_timeout_seconds),
                max_retries=retries,
                environ=environment,
            )

        try:
            layer_result = open_floating_layer(
                session,
                layer_bounds,
                command=child_command,
                label=label,
                shell="none",
                keep_open=True,
                focus=False,
                idempotency_key=key,
                max_retries=retries,
                retry_delay_seconds=0.0 if _rex_output is not _DEFAULT_REX_OUTPUT else None,
                check_capability=False,
                client=layer_client,
            )
        except RexLayerError as error:
            raise RexJobRefused(error.code, "float_tool") from error
        if len(layer_result.block_ids) != 1:
            raise RexJobRefused("rex_tool_split_in_doubt", "float_tool")
        _, viewer_block = _scope(session, layer_result.block_ids[0])
        remember_panel(client, session, viewer_block)
        return viewer_block

    server_prefix = ["-S", server] if server is not None else []
    if supports_idempotent_split(capabilities):
        key = compute_split_idempotency_key(
            operation_id=f"tool-output-{sequence}",
            run_id=client.run,
            anchor_block=block,
            role="tool-output",
            target=f"seq:{sequence}",
            session_id=session,
        )
        payload = build_new_split_payload(
            block,
            child_command,
            label=label,
            focus=False,
            keep_open=True,
            idempotency_key=key,
        )
        split_argv = [
            *server_prefix,
            "api",
            "call",
            "-s",
            session,
            "session.new_split",
            json.dumps(payload),
        ]
        reply: dict[str, Any] | None = None
        for attempt in range(attempts):
            try:
                reply = _rex_output(split_argv, environment, stage="split_tool")
                blocks = reply.get("block_ids")
                if not isinstance(blocks, list) or len(blocks) != 1:
                    raise RexJobRefused("rex_tool_split_in_doubt", "split_tool")
                break
            except RexJobRefused as error:
                if error.code not in _RETRYABLE_SPLIT_REFUSAL_CODES or attempt + 1 >= attempts:
                    raise
        assert reply is not None
    else:
        reply = _rex_output(
            [
                *server_prefix,
                "split",
                "-s",
                session,
                "-b",
                block,
                "--json",
                "--focus=false",
                "--keep-open",
                "--label",
                label,
                "--shell",
                "none",
                "--",
                *child_command,
            ],
            environment,
            stage="split_tool",
        )
    blocks = reply.get("block_ids")
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise RexJobRefused("rex_tool_split_in_doubt", "split_tool")
    _, viewer_block = _scope(session, blocks[0])
    remember_panel(client, session, viewer_block)
    normalized_bounds = Bounds.from_any(bounds).to_list()
    _rex_output(
        [
            *server_prefix,
            "api",
            "call",
            "-s",
            session,
            "session.float_block",
            json.dumps({"block_id": viewer_block, "bounds": normalized_bounds}),
        ],
        environment,
        stage="float_tool",
    )
    return viewer_block


def _rex_output(argv, environment, *, stage):
    try:
        result = subprocess.run(
            ["rex", "--autostart=false", *argv],
            env=environment,
            capture_output=True,
            timeout=LIMITS.rex_view_cli_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RexJobRefused("rex_tool_outcome_in_doubt", stage) from error
    except OSError as error:
        raise RexJobRefused("rex_tool_rex_unavailable", stage) from error
    if result.returncode:
        raise RexJobRefused("rex_tool_request_refused", stage)
    try:
        reply = json.loads(result.stdout)
    except ValueError as error:
        raise RexJobRefused("rex_tool_reply_in_doubt", stage) from error
    if not isinstance(reply, dict):
        raise RexJobRefused("rex_tool_reply_in_doubt", stage)
    return reply


_DEFAULT_REX_OUTPUT = _rex_output
_DEFAULT_DETECT_CAPABILITIES = detect_rex_server_capabilities


def _tool_start(client, sequence: int):
    event = client.event(sequence)
    if event["kind"] != "tool.started" or not event["turn"]:
        raise RexJobRefused("rex_tool_start_required", "follow_tool")
    return event


def follow_tool(client, sequence: int, stream) -> None:
    """Read one recorded tool's live tail and settle on its durable receipt."""
    from .tool_follow import ToolRecords
    from .transcript_frames import LiveTranscript
    from .view import sanitize_text

    start = _tool_start(client, sequence)
    key = start["turn"], start["payload"]["tool_id"]
    transcript = LiveTranscript()
    journal = [start]
    cursor = sequence
    previous = ""
    notice = ""
    finished = False
    wake = Event()
    with client.subscribe(sequence, wake=wake.set) as subscription:
        while not finished:
            wake.clear()
            for frame in subscription.drain():
                kind = frame["type"]
                if kind == "refused":
                    raise RexJobRefused(
                        "rex_tool_follow_refused", "follow_tool"
                    ) from frame["error"]
                if kind in {"disconnected", "resyncing"}:
                    transcript.reset()
                    notice = "Reconnecting to journal"
                if kind == "caught_up":
                    notice = ""
                if kind == "event":
                    event = frame["event"]
                    cursor = event["seq"]
                    if event["turn"] == key[0] and (
                        event["kind"] == "turn.finished"
                        or (
                            event["kind"] == "tool.finished"
                            and event["payload"]["tool_id"] == key[1]
                        )
                    ):
                        journal.append(event)
                        transcript.commit(event)
                        finished = True
                        break
                if kind == "live":
                    live = frame["frame"]
                    if live.get("turn") == key[0]:
                        transcript.observe(live, cursor)
            text = ToolRecords(journal, (key,)).text(transcript.tools, details=False)
            if finished and journal[-1]["kind"] == "turn.finished":
                notice = "Tool receipt unavailable"
            if notice:
                text += "\n" + notice
            text = "".join(
                c for c in sanitize_text(text) if c.isprintable() or c == "\n"
            )
            if text != previous:
                previous = text
                stream.write(("\x1b[2J\x1b[H" if stream.isatty() else "") + text + "\n")
                stream.flush()
            if not finished:
                # The pane emits at most one observational repaint per quarter second.
                # Waiting on the event preserves idle sleep while the next batch coalesces.
                wake.wait()
                wake.clear()
                from time import sleep

                sleep(0.25)


def custody(client, action, effect_id, **binding):
    """Route every managed source-view split through native effect custody."""
    if action not in {"open", "lookup", "close"}:
        raise ValueError("Unknown Rex view action")
    return client.send(f"rex_{action}_view", effect_id=effect_id, **binding)


def record_view_intent(
    client,
    raw_intent: ViewIntent | Mapping[str, Any],
    *,
    panel_id: str,
    approval_digest: str | None = None,
) -> dict[str, Any]:
    """Validate a hosted ``ViewIntent`` and record it via ``glyph.view_intent.record``."""
    if client.viewer is not None:
        raise RexJobRefused("rex_view_intent_not_owned", "record_view_intent")
    intent = raw_intent if isinstance(raw_intent, ViewIntent) else ViewIntent.from_dict(raw_intent)
    body: dict[str, Any] = {
        "schema": intent.schema,
        "intent_id": intent.intent_id,
        "idempotency_key": intent.idempotency_key,
        "action": intent.action.value,
        "panel_id": panel_id,
        "run_id": client.run,
        "source_revision": intent.source_revision,
        "payload": dict(intent.payload),
    }
    if approval_digest is not None:
        body["approval_digest"] = approval_digest
    return client.send("glyph.view_intent.record", **body)


def resolve_view_intent(
    client,
    *,
    intent_id: str,
    idempotency_key: str,
    action: str,
    panel_id: str,
    outcome: str,
    refusal_code: str | None = None,
    approval_digest: str | None = None,
    approval_seq: int | None = None,
    receipt: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a terminal ``glyph.view_intent.resolve`` custody transition for ``client.run``."""
    if client.viewer is not None:
        raise RexJobRefused("rex_view_intent_not_owned", "resolve_view_intent")
    body: dict[str, Any] = {
        "intent_id": intent_id,
        "idempotency_key": idempotency_key,
        "action": action,
        "panel_id": panel_id,
        "run_id": client.run,
        "outcome": outcome,
        "receipt": {} if receipt is None else dict(receipt),
    }
    if refusal_code is not None:
        body["refusal_code"] = refusal_code
    if approval_digest is not None:
        body["approval_digest"] = approval_digest
    if approval_seq is not None:
        body["approval_seq"] = approval_seq
    return client.send("glyph.view_intent.resolve", **body)


class RexJobRefused(ValueError):
    """A typed refusal from the Rex research job custody boundary."""

    def __init__(self, code: str, stage: str, *, cause: str | None = None):
        super().__init__(f"{stage}: {code}")
        self.cause = cause
        self.code = code
        self.stage = stage

    def payload(self) -> dict:
        payload = {"service": "rex", "stage": self.stage, "code": self.code}
        if self.cause is not None:
            payload["cause"] = self.cause
        return payload


def job_action(
    client,
    workspace: Path,
    *,
    action: str,
    operation: str | None = None,
    anchor_block: str | None = None,
    session_id: str | None = None,
    **arguments,
):
    from uuid import uuid4

    from .research_job_cli import _require_workspace
    from .research_jobs import Job, Runner

    if client.viewer is not None:
        raise RexJobRefused("rex_job_not_owned", action)
    if sys.platform != "darwin":
        raise RexJobRefused("rex_job_unavailable", action)
    _require_workspace(client, workspace)
    native = _native_job_runner(anchor_block)
    anchor = native("anchor", client.state)
    if session_id is not None and (
        anchor_block is None or anchor["session_id"] != session_id
    ):
        raise RexJobRefused("rex_job_not_owned", action)
    if action == "list":
        return _list_jobs(client, workspace, anchor)
    job = Job(client.state, client.run, workspace, operation)
    if action in {"launch", "harbor", "modal-logs"}:
        turn, tool = arguments.get("turn"), arguments.get("tool_id")
        if (turn is None) != (tool is None):
            raise ValueError("Job pins require both --turn and --tool-id")

        def dispatch(owned: Job):
            intent = owned.read("rex-intent")
            if intent is not None and (
                intent["anchor"]["session_id"] != anchor["session_id"]
                or intent["anchor"]["host_id"] != anchor["host_id"]
            ):
                raise RexJobRefused("rex_job_not_owned", action)
            if owned.read("rex-block") is not None:
                return
            if intent is None:
                owned.write(
                    "rex-intent",
                    {"anchor": anchor, "label": f"synth-job-{uuid4().hex}"},
                )
                receipt = native("launch", owned.directory, sys.executable)
            else:
                # A retained intent without a receipt may already have created a
                # terminal. Never resend creation after an ambiguous transport.
                try:
                    receipt = native("lookup", owned.directory)
                except RexJobRefused as error:
                    if error.code != "rex_job_not_owned":
                        raise
                    raise RexJobRefused("rex_job_in_doubt", action) from error
            owned.write("rex-block", receipt)

        match action:
            case "launch":
                runner, argv = Runner.LOCAL, arguments["argv"]
            case "harbor":
                runner, argv = Runner.HARBOR, (arguments["task"], arguments["agent"])
            case "modal-logs":
                tail = arguments.get("tail")
                mode = (
                    "follow"
                    if arguments.get("follow")
                    else str(100 if tail is None else tail)
                )
                runner, argv = Runner.MODAL_LOGS, (mode,)
        from .research_job_feed import start

        status = job.launch(
            runner,
            tuple(argv),
            timeout_seconds=arguments["timeout_seconds"],
            rex_dispatch=dispatch,
        )
        start(client, job, turn, tool)
        return status
    job.read_request()
    if job.read("rex-block") is None:
        raise RexJobRefused("rex_job_binding_invalid", action)
    if action in {"pull", "events"}:
        from .rex_events import follow

        retained = job.read("rex-block")
        located = native("lookup", job.directory)
        if retained != located or located["session_id"] != anchor["session_id"]:
            raise RexJobRefused("rex_job_not_owned", action)
        if action == "pull":
            from .rex_artifacts import pull

            return pull(
                job,
                located["session_id"],
                arguments["artifact"],
                arguments["destination"],
            )
        for row in follow(job, located["session_id"], located["block_id"]):
            print(json.dumps(row), flush=True)
        return None
    return native(action, job.directory)


def _list_jobs(client, workspace: Path, anchor: dict) -> dict:
    """List owned jobs; one unreadable job directory becomes a typed error row."""
    jobs = []
    errors = []
    for directory in sorted((client.state / "research-jobs").glob("*")):
        if not (directory / "rex-block.json").is_file():
            continue
        try:
            row = _job_row(client, workspace, anchor, directory)
        except RexJobRefused as refusal:
            errors.append({"directory": directory.name, **refusal.payload()})
            continue
        if row is not None:
            jobs.append(row)
    return {"jobs": sorted(jobs, key=lambda job: job["operation"]), "errors": errors}


def _job_row(client, workspace: Path, anchor: dict, directory: Path) -> dict | None:
    from .research_jobs import Job

    try:
        request = json.loads((directory / "request.json").read_bytes())
        if (
            request["run"] != client.run
            or Path(request["workspace"]) != workspace.resolve()
        ):
            return None
        job = Job(client.state, client.run, workspace, request["operation"])
        if directory.resolve() != job.directory:
            raise RexJobRefused("rex_job_binding_invalid", "list")
        block = job.read("rex-block")
        if block["session_id"] != anchor["session_id"]:
            return None
        status = job.status()
        return {
            "operation": status["operation"],
            "job": status["job"],
            "state": status["state"],
            **block,
        }
    except RexJobRefused:
        raise
    # The on-disk job record is untrusted input: any decode fault is a row refusal.
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RexJobRefused(
            "rex_job_record_invalid", "list", cause=type(error).__name__
        ) from error


def _native_job_runner(anchor_block: str | None):
    from .native import NativeRuntimeRefused, installed_runtime

    try:
        runtime = installed_runtime()
    except NativeRuntimeRefused as error:
        raise RexJobRefused(error.code, "runtime") from error
    return _job_runner(runtime.path, anchor_block)


# Refusal codes are closed snake_case identifiers, never free text.
_REFUSAL_CODE_MAX = LIMITS.rex_refusal_code_chars_max


def _refusal_code(receipt: object, action: str) -> str:
    """Read ``error.code`` from a failed native reply, or refuse the reply as invalid."""
    error = receipt.get("error") if isinstance(receipt, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str) or not 0 < len(code) <= _REFUSAL_CODE_MAX:
        raise RexJobRefused("rex_job_reply_invalid", action, cause="refusal_shape")
    return code


def _job_runner(runtime_path: str | Path, anchor_block: str | None):
    environment = scrub_osc7577_env()
    if anchor_block is not None:
        environment["REX_BLOCK"] = anchor_block

    def run(action: str, directory: Path, *arguments: str):
        command = [runtime_path, "rex-job", action, directory, *arguments]
        try:
            if action in {"tunnel", "remote-tunnel"}:
                result = subprocess.run(command, env=environment, check=False)
                if result.returncode:
                    raise SystemExit(result.returncode)
                return None
            result = subprocess.run(
                command, capture_output=True, env=environment, check=False, timeout=LIMITS.rex_view_job_action_timeout_seconds
            )
        except subprocess.TimeoutExpired as error:
            raise RexJobRefused("rex_job_in_doubt", action) from error
        except OSError as error:
            raise RexJobRefused("rex_job_unavailable", action) from error
        try:
            receipt = json.loads(result.stdout)
        except ValueError as error:
            raise RexJobRefused("rex_job_reply_invalid", action) from error
        if result.returncode:
            raise RexJobRefused(_refusal_code(receipt, action), action)
        return receipt

    return run


def _follow_main() -> int:
    import argparse

    from .client import Client

    parser = argparse.ArgumentParser(prog="Synth Code tool output")
    parser.add_argument("state", type=Path)
    parser.add_argument("run")
    parser.add_argument("version", type=int)
    parser.add_argument("sequence", type=int)
    args = parser.parse_args()
    try:
        with Client(args.state, args.run, args.version) as client:
            follow_tool(client, args.sequence, sys.stdout)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Tool output unavailable: {error}\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(_follow_main())
