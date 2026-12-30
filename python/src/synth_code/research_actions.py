"""Deliver Core's owner-approved Hillclimb and Glyph operations."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import tomllib
from enum import StrEnum
from functools import partial
from importlib.resources import files
from pathlib import Path
from secrets import randbits
from threading import Thread
from uuid import NAMESPACE_URL, UUID, uuid5

from synth_code_plugins._sdk.backend_environment import (
    PUBLIC_PACKS,
    bundled_backend,
    ensure_environment,
    plugin_envs_root,
    verified_environment,
)
from synth_code_plugins._sdk.backend_process import BackendRefused
from synth_code_plugins._sdk.contracts import ContractError
from synth_code_plugins._sdk.manifest import load_manifest
from synth_code_plugins._sdk.public_adapter import owner

from . import (
    craftax_host,
    plugin_commands,
)
from .client import Client, Rejected
from .edition import Feature, feature_available
from .history import events
from .limits import LIMITS
from .plugin_envs import plugins_root


def let_go(descriptor: int) -> None:
    """Release an flock on ``descriptor`` and close it (kept local for pre-notebook scopes)."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
from .research_events import research_event
from .research_receipt import has_operations, operation_root, read_receipt, save_receipt

__all__ = ["MountLiveness", "mount_liveness", "readback", "verify_dispatch"]

_EFFECT = re.compile(r"pack-call-[a-f0-9]{32}")
_SETTING_EFFECT = re.compile(r"pack-setting-[a-f0-9]{32}")
_OPERATION = re.compile(r"[a-f0-9]{64}")
_VIEW_SPEC = "synth-code-view.toml"
_VIEW = "glyph-job"
_ACTIONS = {
    ("hillclimb", "launch"): ("hillclimb_launch", "paid_spend"),
    ("glyph", "mount"): ("glyph_mount", "native_approval"),
    ("workspace", "evaluate"): ("workspace_evaluate", "native_approval"),
    ("workspace", "compare"): ("workspace_compare", "native_approval"),
    ("script", "launch"): ("script_launch", "native_approval"),  # lane:scriptlaunch SYN-6629
}


def readback(client: Client) -> dict:
    described = client.send("describe")
    profile = client.send("snapshot").get("profile") or {}
    return {
        "schema": "synth.craftax-agent-actions.v1",
        "runtime": "temper",
        "model": profile.get("core"),
        "native_sha256": described["runtimeSha256"],
        "run": client.run,
        "actions": described.get("agentActions", {}),
    }


def verify_dispatch(
    client: Client, effect: str, operation: str | None
) -> tuple[dict, str]:
    """Require a Core proposal and its exact owner-approved dispatch attempt."""
    is_call_effect = bool(_EFFECT.fullmatch(effect))
    is_setting_effect = bool(_SETTING_EFFECT.fullmatch(effect))
    if not (is_call_effect or is_setting_effect):
        raise BackendRefused(
            "plugin_approval_invalid", "dispatch", "research_effect_id"
        )
    preview = client.send("preview", effect=effect)
    phase = "dispatching" if operation is not None else "succeeded"
    if preview["phase"] != phase:
        raise BackendRefused(
            "plugin_approval_invalid", "dispatch", "research_effect_phase"
        )
    intent = json.loads(preview["content"])
    if intent.get("verb") == "enable":
        pack = intent.get("pack")
        expected_target = f"synth-plugin-{pack}.json" if isinstance(pack, str) else None
        if (
            not is_setting_effect
            or pack not in PUBLIC_PACKS
            or intent.get("approval") != "native_approval"
            or intent.get("arguments") != {"pack": pack}
            or preview.get("name") != expected_target
        ):
            raise BackendRefused(
                "plugin_approval_invalid", "dispatch", "research_action_contract"
            )
        expected_action = "enable_pack"
    else:
        key = (intent["pack"], intent["verb"])
        label = _ACTIONS.get(key)
        if not is_call_effect or label is None or intent["approval"] != label[1]:
            raise BackendRefused(
                "plugin_approval_invalid", "dispatch", "research_action_contract"
            )
        expected_action = label[0]
        expected_target = None
    authorization = intent.get("authorization_event")
    comparison = expected_action == "workspace_compare"
    expected_preparation = {
        "schema": "synth.workspace-comparison.prepared.v1",
        "scope": intent.get("scope"),
        "arguments": intent.get("arguments"),
    }
    rows = {}
    prepared = None
    for row in events(client):
        if row["seq"] == authorization:
            prepared = research_event(row)
        if row["payload"].get("effect") == effect and row["kind"] in {
            "effect.proposed", "effect.approved", "effect.dispatching",
        }:
            rows[row["kind"]] = row
    proposed, approved, dispatched = (
        rows.get(kind, {})
        for kind in ("effect.proposed", "effect.approved", "effect.dispatching")
    )
    dispatch_id = dispatched.get("payload", {}).get("op_id")
    proposer = {"kind": "agent", "id": "core"}
    if comparison and "authorization_event" not in intent:
        proposer = {"kind": "owner"}
    elif "authorization_event" in intent:
        from .research_jobs import encode

        if (
            not comparison
            or type(authorization) is not int
            or prepared is None
            or prepared["kind"] != "core.decision"
            or prepared["actor_ref"] != {"kind": "owner"}
            or type(prepared["cause"]) is not int
            or not 0 < prepared["cause"] < authorization < proposed.get("seq", 0)
            or prepared["payload"] != {
                "id": f"compare-ready-{effect}",
                "summary": encode(expected_preparation).decode(),
            }
        ):
            raise BackendRefused(
                "plugin_approval_invalid", "dispatch", "owner_comparison_preparation_required"
            )
    if (
        proposed.get("actor_ref") != proposer
        or proposed["payload"].get("action") != expected_action
        or (expected_target is not None and proposed["payload"].get("target") != expected_target)
        or approved.get("actor_ref") != {"kind": "owner"}
        or approved["payload"].get("digest") != preview["digest"]
        or dispatched.get("actor_ref") != {"kind": "engine"}
        or not proposed["seq"] < approved["seq"] < dispatched["seq"]
        or not isinstance(dispatch_id, str)
        or not _OPERATION.fullmatch(dispatch_id)
        or (operation is not None and operation != dispatch_id)
    ):
        raise BackendRefused(
            "plugin_approval_invalid", "dispatch", "core_owner_dispatch_required"
        )
    if operation is not None and expected_action == "script_launch":
        from .command_launch import person_decided
        from .script_launch import require_person

        require_person(Path(client.send("describe")["target"]), intent["arguments"], by_person=person_decided(approved))
    return intent, dispatch_id


def _read_spec(workspace: Path, digest: str) -> bytes:
    from synth_code_plugins.glyph.specs import read_locked_spec

    try:
        return read_locked_spec(workspace, digest)
    except OSError as error:
        raise BackendRefused("glyph_view_invalid", "mount", "regular_file_required") from error
    except ValueError as error:
        raise BackendRefused(
            "glyph_view_changed", "mount", "approved_view_spec_digest_required"
        ) from error


def _stage_workspace_request(workspace: Path, target: Path, request_sha256: str) -> bool:
    """Copy a digest-matching top-level regular .toml from WORKSPACE to private TARGET.

    Only bytes whose SHA-256 exactly equals the owner-approved REQUEST_SHA256 are staged.
    """
    if not workspace.is_dir():
        return False
    limit = LIMITS.hillclimb_manifest_bytes_max
    for candidate in sorted(workspace.iterdir()):
        if candidate.suffix != ".toml" or candidate.is_symlink() or not candidate.is_file():
            continue
        with candidate.open("rb") as stream:
            contents = stream.read(limit + 1)
        if len(contents) > limit:
            continue
        if hashlib.sha256(contents).hexdigest() != request_sha256:
            continue
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.{os.getpid()}.partial")
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(contents)
                out.flush()
                os.fsync(out.fileno())
            partial.replace(target)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return True
    return False


def _mount(client: Client, workspace: Path, arguments: dict, root: Path) -> dict:
    from synth_code_plugins.glyph.specs import read_spec

    request_sha256 = arguments["request_sha256"]
    run_id = str(
        UUID(
            int=(
                ((time.time_ns() // 1_000_000) << 80)
                | (7 << 76)
                | (randbits(12) << 64)
                | (2 << 62)
                | randbits(62)
            )
        )
    )
    scope = plugin_commands._scope(client, workspace, "hillclimb")
    state = plugin_commands._state_directory(plugins_root(), scope)
    request = state / f"craftax-{request_sha256[:16]}.toml"
    if (not request.is_file() or request.is_symlink()) and not _stage_workspace_request(
        workspace, request, request_sha256
    ):
        raise BackendRefused(
            "glyph_request_missing", "mount", "staged_request_required"
        )
    limit = LIMITS.hillclimb_manifest_bytes_max
    with request.open("rb") as stream:
        contents = stream.read(limit + 1)
    if len(contents) > limit or hashlib.sha256(contents).hexdigest() != request_sha256:
        raise BackendRefused(
            "glyph_request_changed", "mount", "staged_request_digest_required"
        )
    run = state / "runs" / run_id
    hillclimb = _hillclimb_executable()
    if hillclimb is None:
        raise BackendRefused(
            "plugin_backend_absent", "mount", "hillclimb_environment_missing"
        )

    output = root / "glyph"
    output.mkdir(mode=0o700)
    spec = _read_spec(workspace, arguments["view_spec_sha256"])
    (output / _VIEW_SPEC).write_bytes(spec)
    try:
        read_spec(output, "job")
    except (ContractError, ValueError) as error:
        raise BackendRefused(
            "glyph_view_invalid", "mount", "approved_view_spec_schema"
        ) from error
    panel_id = f"craftax-{request_sha256[:32]}"
    source = f"craftax-{request_sha256[:16]}-{UUID(run_id).hex}"
    feed = _start_feed(client, workspace, run, output, hillclimb, source, run_id)
    try:
        _wait_for_source(client, source, run_id, feed)
        layout = client.send("ui_manage", action="observe", args={})
        mounted = client.send(
            "ui_manage",
            action="apply",
            args={
                "expected_revision": layout["revision"],
                "changes": [
                    {
                        "change": "mount",
                        "mount": {
                            "id": panel_id,
                            "source_id": source,
                            "view_id": _VIEW,
                            "slot": "right.top",
                            "density": "full",
                            "full_rows": LIMITS.research_actions_glyph_full_rows,
                            **{field: arguments[field] for field in ("review_criterion", "review_checks") if field in arguments},
                        },
                    }
                ],
            },
        )
    except BaseException:
        if feed.poll() is None:
            os.killpg(feed.pid, signal.SIGTERM)
            feed.wait(timeout=LIMITS.research_actions_child_exit_seconds)
        raise
    return {
        "run_id": run_id,
        "source": source,
        "view": _VIEW,
        "layout_revision": mounted["revision"],
        "mounted_ms": time.time_ns() // 1_000_000,
        "request_sha256": request_sha256,
        "view_spec_sha256": arguments["view_spec_sha256"],
        "glyph_path": str(output),
    }


def _hillclimb_executable() -> Path | None:
    envs = plugin_envs_root()
    backend = bundled_backend("hillclimb")
    if not verified_environment(backend, envs):
        return None
    return envs / backend.digest / "bin/hillclimb"


def _start_feed(
    client, workspace, dataset, output, hillclimb, source, run_id, *, resume=False
):
    command = [
        sys.executable,
        "-I",
        "-m",
        "synth_code.research_actions",
        "feed",
        str(client.state),
        client.run,
        str(workspace),
        str(dataset),
        str(output),
        str(hillclimb),
        source,
        run_id,
    ]
    if resume:
        command.append("--resume")
    with (output.parent / "feed.log").open("ab") as log:
        return subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def resume_glyph_feeds(client: Client, workspace: Path) -> None:
    """Reconnect read-only observers for confirmed launches in still-mounted views."""
    if client.viewer is not None or not has_operations(client.state):
        return
    layout = client.send("ui_manage", action="observe", args={})["layout"]
    sources = {
        mount["source_id"] for mount in layout["mounts"] if mount["view_id"] == _VIEW
    }
    if not sources:
        return

    rows = list(events(client))
    by_sequence = {row["seq"]: row for row in rows}
    mounts = {
        row["payload"]["source"]: row
        for row in rows
        if row["kind"] == "view.mounted"
        and row["payload"].get("plugin") == "glyph"
        and row["payload"]["source"] in sources
    }
    launch_effects = {
        row["payload"]["effect"]
        for row in rows
        if row["kind"] == "effect.proposed"
        and row["payload"].get("action") == "hillclimb_launch"
    }
    confirmed = {}
    for row in rows:
        payload = row["payload"]
        succeeded = row["kind"] == "effect.succeeded" or (
            row["kind"] == "effect.reconciled" and payload.get("result") == "succeeded"
        )
        if succeeded and payload.get("effect") in launch_effects:
            path = operation_root(client.state, payload["op_id"]) / "result.json"
            try:
                launch = read_receipt(path)
            except FileNotFoundError:
                continue
            if launch["effect"] == payload["effect"]:
                confirmed[launch["run_id"]] = launch

    plugins = plugins_root()
    for source, mounted in mounts.items():
        run_id = mounted["payload"]["producer_run"]
        if run_id not in confirmed:
            continue
        scope = plugin_commands._scope(client, workspace, "hillclimb")
        dataset = plugin_commands._state_directory(plugins, scope) / "runs" / run_id
        snapshot = client.send("source.snapshot", source=source)
        if (snapshot.get("live") or {}).get("health") == "connected":
            continue
        fact = snapshot.get("facts", {}).get("state", {}).get("fact", {}).get("payload", {})
        ar = fact.get("ar_single") or fact.get("ar_swarm") or {}
        if fact.get("run") == run_id and ar.get("lifecycle") in {
            "completed", "failed", "cancelled", "stopped", "in_doubt",
        }:
            continue
        progress = fact.get("hillclimb") or {}
        if (
            fact.get("run") == run_id
            and progress.get("lifecycle") == "completed"
            and progress.get("held_out") is not None
        ):
            continue
        operation = by_sequence[mounted["cause"]]["payload"]["op_id"]
        output = operation_root(client.state, operation) / "glyph"
        hillclimb = _hillclimb_executable()
        if hillclimb is not None and output.is_dir():
            feed = _start_feed(
                client,
                workspace,
                dataset,
                output,
                hillclimb,
                source,
                run_id,
                resume=True,
            )
            Thread(target=feed.wait, daemon=True, name="glyph-feed-reaper").start()


def _wait_for_source(
    client: Client, source: str, run_id: str, feed: subprocess.Popen
) -> None:
    deadline = time.monotonic() + LIMITS.research_actions_feed_revive_seconds
    while time.monotonic() < deadline:
        if feed.poll() is not None:
            raise BackendRefused("glyph_feed_exited", "mount", "observer_log_retained")
        try:
            snapshot = client.send("source.snapshot", source=source)
        except Rejected as error:
            if (error.refusal or {}).get("code") != "unknown_source":
                raise
        else:
            fact = snapshot.get("facts", {}).get("state", {}).get("fact", {})
            if fact.get("payload", {}).get("run") == run_id:
                return
        time.sleep(0.2)
    raise BackendRefused("glyph_feed_unavailable", "mount", "run_bound_source_required")


def _runtime_active(state: Path) -> bool:
    # The runtime keeps an exclusive lock even while there are no attached terminals.
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(state / "writer.lock", flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("unsafe writer lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        let_go(fd)


def _feed(
    state: Path,
    run: str,
    workspace: Path,
    dataset: Path,
    output: Path,
    cli: Path,
    source: str,
    run_id: str,
    *,
    resume: bool = False,
) -> None:
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(output / ".observer.lock", flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("unsafe observer lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # Another terminal already owns the source observer.
        _observe_and_publish(
            state, run, workspace, dataset, output, cli, source, run_id, resume=resume
        )
    finally:
        let_go(fd)


_OBSERVED_SOURCE = re.compile(r"craftax-(?:(?P<legacy>[0-9a-f]{32})|(?P<per_run>[0-9a-f]{16})-[0-9a-f]{32})")


def _observer_request(dataset: Path, source: str) -> dict:
    """The approved request the observer follows, verified against the mounted source.

    ``dataset`` is ``<scope>/runs/<run_id>``; the approved request is staged beside ``runs``
    as ``craftax-<sha[:16]>.toml``. A legacy source is ``craftax-<sha[:32]>``; a per-run source
    (``_mount``) is ``craftax-<sha[:16]>-<run uuid hex>``. Both begin with the staged digest prefix.
    """
    match = _OBSERVED_SOURCE.fullmatch(source)
    if match is None:
        raise ValueError("Invalid mounted Hillclimb request digest")
    digest = match["legacy"] or match["per_run"]
    path = dataset.parent.parent / f"craftax-{digest[:16]}.toml"
    with path.open("rb") as stream:
        contents = stream.read(LIMITS.hillclimb_manifest_bytes_max + 1)
    if len(contents) > LIMITS.hillclimb_manifest_bytes_max:
        raise ValueError("Staged Hillclimb request exceeds its byte limit")
    if not hashlib.sha256(contents).hexdigest().startswith(digest):
        raise ValueError("Staged Hillclimb request differs from the mounted source")
    return tomllib.loads(contents.decode())


def _observer_timeout_seconds(request: dict) -> int:
    wall = request.get("limits", {}).get("wall_time_seconds_max")
    if type(wall) is not int or wall <= 0:
        raise ValueError("Invalid staged Hillclimb wall_time_seconds_max")
    return min(wall + LIMITS.hillclimb_glyph_observer_margin_seconds, LIMITS.hillclimb_glyph_observer_timeout_max_seconds)


def _observe_and_publish(
    state: Path,
    run: str,
    workspace: Path,
    dataset: Path,
    output: Path,
    cli: Path,
    source: str,
    run_id: str,
    *,
    resume: bool = False,
) -> None:
    from .pack_source import attach_source

    request = _observer_request(dataset, source)
    algorithm = request.get("execution_override", {}).get("algorithm", "gepa")
    declared = load_manifest(
        files("synth_code_plugins.hillclimb").joinpath("plugin.toml").read_text(encoding="utf-8")
    ).observers
    observer_spec = next((row for row in declared if row.algorithm == algorithm), None)
    if observer_spec is not None:
        module, options = observer_spec.module, list(observer_spec.options)
    else:
        module = "synth_code.hillclimb_glyph"
        options = ["--hillclimb-cli", str(cli)]
        if resume:
            options.append("--resume")
    with subprocess.Popen(
        [sys.executable, "-I", "-m", module, str(dataset), str(output),
         "--expected-run", run_id, "--timeout-seconds", str(_observer_timeout_seconds(request)), *options],
        stdin=subprocess.DEVNULL,
    ) as observer:
        try:
            startup = time.monotonic() + 14
            while not any(output.glob("producers/*/*.ndjson")):
                if observer.poll() is not None or time.monotonic() >= startup:
                    raise ValueError("Hillclimb observer did not publish its producer")
                time.sleep(0.1)

            def retire_after_observation():
                try:
                    while observer.poll() is None:
                        if not _runtime_active(state):
                            return
                        time.sleep(0.25)
                    if observer.returncode:
                        print(
                            f"Hillclimb observer exited {observer.returncode}",
                            file=sys.stderr,
                        )
                    time.sleep(3)  # Retain the final frame before closing the source.
                finally:
                    os.kill(os.getpid(), signal.SIGTERM)

            Thread(
                target=retire_after_observation,
                daemon=True,
                name="glyph-observer-watch",
            ).start()
            with Client(state, run) as client:
                token = owner.set((client, workspace))
                try:
                    attach_source(
                        client, "glyph", source, str(output), source_spec="glyph"
                    )
                finally:
                    owner.reset(token)
        finally:
            if observer.poll() is None:
                observer.terminate()
                observer.wait(timeout=LIMITS.research_actions_child_exit_seconds)


class MountLiveness(StrEnum):
    """How an approved Glyph mount stands when its launch is delivered."""

    LIVE = "live"
    # The mount's run-bound board survives, but its observer is gone (a runtime restart
    # retires it; an unlaunched observer gives up after its wait) and no producer ever
    # attached. Launch revives the observer for the same approved run before dispatch.
    AWAITING_PRODUCER = "awaiting_producer"
    # The board is bound to another run, or a producer already attached: never revived.
    GONE = "gone"


def mount_liveness(snapshot: dict, producer_run: str) -> MountLiveness:
    live = snapshot.get("live") or {}
    payload = snapshot.get("facts", {}).get("state", {}).get("fact", {}).get("payload", {})
    if payload.get("run") != producer_run:
        return MountLiveness.GONE
    if live.get("health") == "connected":
        return MountLiveness.LIVE
    ar = payload.get("ar_single") or payload.get("ar_swarm") or {}
    if ar and ar.get("lifecycle") != "awaiting_producer":
        return MountLiveness.GONE
    if payload.get("hillclimb") is None:
        return MountLiveness.AWAITING_PRODUCER
    return MountLiveness.GONE


def _revive_awaiting_mount(client: Client, mount: dict, operation: str) -> subprocess.Popen:
    workspace = Path(client.send("describe")["target"])
    plugins = plugins_root()
    hillclimb = _hillclimb_executable()
    output = operation_root(client.state, operation) / "glyph"
    if hillclimb is None or not output.is_dir():
        raise BackendRefused(
            "glyph_mount_required", "launch", "awaiting_producer_feed_unrecoverable"
        )
    scope = plugin_commands._scope(client, workspace, "hillclimb")
    dataset = plugin_commands._state_directory(plugins, scope) / "runs" / mount["producer_run"]
    return _start_feed(
        client, workspace, dataset, output, hillclimb, mount["source"],
        mount["producer_run"], resume=True,
    )


def _await_live(client: Client, source: str, producer_run: str, feed) -> None:
    deadline = time.monotonic() + LIMITS.research_actions_feed_revive_seconds
    while time.monotonic() < deadline:
        if feed.poll() is not None:
            raise BackendRefused("glyph_feed_exited", "launch", "observer_log_retained")
        snapshot = client.send("source.snapshot", source=source)
        if mount_liveness(snapshot, producer_run) is MountLiveness.LIVE:
            return
        time.sleep(0.2)
    raise BackendRefused("glyph_feed_unavailable", "launch", "awaiting_producer_reconnect")


def _approved_mount(client: Client, request_sha256: str, revive=_revive_awaiting_mount, *, launch_effect=None) -> dict:
    rows = list(events(client))
    by_sequence = {row["seq"]: row for row in rows}
    matching = [
        row
        for row in rows
        if row["kind"] == "view.mounted"
        and row["payload"].get("plugin") == "glyph"
        and row["payload"].get("request_sha256") == request_sha256
    ]
    if launch_effect is not None:
        proposed = next(
            (row for row in rows if row["kind"] == "effect.proposed"
             and row["payload"]["effect"] == launch_effect), None,
        )
        if proposed is None:
            raise BackendRefused("glyph_mount_required", "launch", "launch_proposal_missing")
        matching = [row for row in matching if row["seq"] < proposed["seq"]]
    if not matching:
        raise BackendRefused("glyph_mount_required", "launch", "one_approved_mount_for_request")
    layout = client.send("ui_manage", action="observe", args={})["layout"]
    visible = {view["source_id"] for view in layout["mounts"] if view["view_id"] == _VIEW}
    matching = [row for row in matching if row["payload"]["source"] in visible]
    if not matching:
        raise BackendRefused("glyph_mount_required", "launch", "approved_mount_is_no_longer_present")
    if len(matching) != 1:
        raise BackendRefused("glyph_mount_required", "launch", "one_approved_mount_for_request")
    mount = matching[0]["payload"]
    verify_dispatch(client, mount["effect"], None)
    snapshot = client.send("source.snapshot", source=mount["source"])
    match mount_liveness(snapshot, mount["producer_run"]):
        case MountLiveness.LIVE:
            pass
        case MountLiveness.AWAITING_PRODUCER:
            operation = by_sequence[matching[0]["cause"]]["payload"]["op_id"]
            feed = revive(client, mount, operation)
            try:
                _await_live(client, mount["source"], mount["producer_run"], feed)
            except BaseException:
                if feed.poll() is None:
                    os.killpg(feed.pid, signal.SIGTERM)
                    feed.wait(timeout=LIMITS.research_actions_child_exit_seconds)
                raise
        case MountLiveness.GONE:
            raise BackendRefused(
                "glyph_mount_required", "launch", "approved_source_is_no_longer_live"
            )
    return mount


def _supervise_craftax(state: Path, run: str, effect: str, operation: str) -> None:
    # The host writer must survive the native adapter deadline to retain an accepted launch.
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "synth_code.research_actions", "craftax-host",
             str(state), run, effect, operation],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        raise BackendRefused(
            "hillclimb_host_unavailable", "launch", "craftax_supervisor_could_not_start"
        ) from error
    try:
        data, _ = process.communicate(timeout=LIMITS.craftax_supervisor_timeout_seconds)
    except subprocess.TimeoutExpired as error:
        if process.stdout is not None:
            process.stdout.close()
        raise BackendRefused(
            "hillclimb_outcome_in_doubt", "launch", "craftax_supervisor_retains_custody"
        ) from error
    if process.returncode == 0:
        return
    if process.returncode == 2:
        try:
            failure = json.loads(data)
            code, stage, cause = (failure[key] for key in ("code", "stage", "cause"))
        except (KeyError, TypeError, ValueError):
            raise BackendRefused(
                "hillclimb_outcome_in_doubt", "launch", "craftax_supervisor_refusal_invalid"
            ) from None
        if all(isinstance(value, str) and re.fullmatch(r"[a-z_]{1,88}", value)
               for value in (code, stage, cause)):
            raise BackendRefused(code, stage, cause)
    raise BackendRefused(
        "hillclimb_outcome_in_doubt", "launch", "craftax_supervisor_acceptance_unconfirmed"
    )


def _deliver(
    state: Path, run: str, effect: str, operation: str, *, host_worker: bool = False
) -> None:
    with Client(state, run) as client:
        intent, _ = verify_dispatch(client, effect, operation)
        workspace = Path(client.send("describe")["target"])
        pack, verb, args = intent["pack"], intent["verb"], intent["arguments"]
        if intent["scope"] != plugin_commands._scope(client, workspace, pack):
            raise BackendRefused(
                "plugin_approval_invalid", "dispatch", "research_scope"
            )
        selected = None
        scope = None
        plugins = plugins_root()
        if (pack, verb) == ("hillclimb", "launch"):
            scope = plugin_commands._state_directory(plugins, intent["scope"])
            selected = craftax_host.select(scope, workspace, args)
        if host_worker and selected is None:
            raise BackendRefused("plugin_approval_invalid", "launch", "native_craftax_effect_required")
        if selected is not None and not host_worker:
            _supervise_craftax(state, run, effect, operation)
            return
        root = operation_root(state, operation)
        root.parent.mkdir(mode=0o700, exist_ok=True)
        root.mkdir(
            mode=0o700
        )  # Exclusive claim. An interrupted effect is reconciled, never rerun.
        if (pack, verb) == ("hillclimb", "launch"):
            mount = _approved_mount(client, args["request_sha256"], launch_effect=effect)
            if selected is not None:
                assert scope is not None
                activation = plugin_commands.run(
                    client, workspace, plugin_action="status", pack="hillclimb"
                )
                executable = _hillclimb_executable()
                if activation.get("status") != "active" or executable is None:
                    raise BackendRefused("plugin_disabled", "launch", "approved_hillclimb_enable_required")

                def reconfirm() -> None:
                    current_intent, _ = verify_dispatch(client, effect, operation)
                    current_mount = _approved_mount(client, args["request_sha256"], launch_effect=effect)
                    if current_intent != intent or current_mount != mount:
                        raise BackendRefused("plugin_approval_invalid", "launch", "craftax_approval_changed")

                start = partial(
                    craftax_host.launch, selected, executable=executable, scope=scope, arguments=args, effect=effect,
                    run_id=mount["producer_run"], reconfirm=reconfirm,
                )
                launch = start()
            else:
                launch = plugin_commands.run(
                    client,
                    workspace,
                    plugin_action="call",
                    pack=pack,
                    verb=verb,
                    arguments=json.dumps(args),
                    effect=effect,
                    research_operation=operation,
                    research_run_id=mount["producer_run"],
                )
            assert scope is not None
            operation_id = uuid5(NAMESPACE_URL, "synth-code/hillclimb/" + effect)
            binding = read_receipt(scope / f".hillclimb-{operation_id}.json")
            run_id = str(UUID(binding["run_id"]))
            if run_id != mount["producer_run"]:
                raise ValueError(
                    "Hillclimb launch disagrees with the approved Glyph run"
                )
            result = {"effect": effect, "run_id": run_id, "launch": launch}
            if "review" in intent:
                result["review"] = intent["review"]
        elif (pack, verb) == ("workspace", "compare"):
            if not feature_available(Feature.REVIEW_WORKFLOW):
                raise BackendRefused("edition_unavailable", "compare", "review_workflow is unavailable")
            from .native_workspace_comparison import launch

            result = launch(client, workspace, effect, operation, args)
        elif (pack, verb) == ("workspace", "evaluate"):
            from .workspace_evaluation_glyph import Split, write_evaluation
            from .workspace_evaluator import run_evaluator

            evaluation = run_evaluator(workspace, args, root)
            result = {"effect": effect, "evaluation": evaluation}
            # Core's receipt is train-only; the bridge follows the same scores as Glyph rows (SYN-6431).
            # Rows that cannot be written never fail the evaluation: the settle journals the fault.
            try:
                write_evaluation(state, run, operation, {Split.TRAIN: evaluation["result"]})
            except (OSError, ValueError) as error:
                result["glyph_fault"] = f"{type(error).__name__}: {error}"
        elif (pack, verb) == ("script", "launch"):
            from .script_launch import start

            # Credentials resolve from this process's environment (the daemon's), by name only.
            result = {"effect": effect, **start(workspace, args, root, operation, environ=os.environ)}
        elif verb == "enable":
            if pack not in PUBLIC_PACKS or args != {"pack": pack}:
                raise BackendRefused(
                    "plugin_approval_invalid", "enable", "pack_id"
                )
            backend = bundled_backend(pack)
            ensure_environment(backend, plugin_envs_root())
            result = {
                "pack": pack,
                "enabled": True,
                "digest": backend.digest,
                "environment": backend.digest,
            }
        else:
            activation = plugin_commands.run(
                client, workspace, plugin_action="status", pack="glyph"
            )
            if activation.get("status") != "active":
                raise BackendRefused(
                    "plugin_disabled", "mount", "approved_glyph_enable_required"
                )
            result = _mount(client, workspace, args, root)
        save_receipt(root, result)


def main() -> int:
    verb, *rest = sys.argv[1:]
    if verb == "bootstrap-default-packs":
        from .default_pack_seals import bootstrap_default_on_packs

        if not rest:
            raise ValueError("bootstrap-default-packs requires state directory")
        state_arg, *pack_args = rest
        try:
            bootstrap_default_on_packs(Path(state_arg), packs=pack_args or None)
        except BackendRefused as error:
            print(json.dumps(error.payload()), file=sys.stderr, flush=True)
            return 2
        return 0
    state, run, *args = rest
    if verb == "feed":
        workspace, dataset, output, cli, source, run_id, *options = args
        if options not in ([], ["--resume"]):
            raise ValueError("Invalid research feed options")
        _feed(
            Path(state),
            run,
            Path(workspace),
            Path(dataset),
            Path(output),
            Path(cli),
            source,
            run_id,
            resume=bool(options),
        )
        return 0
    if verb not in {"deliver", "craftax-host"}:
        raise ValueError("Unknown research effect process command")
    try:
        if verb == "craftax-host":
            _deliver(Path(state), run, *args, host_worker=True)
        else:
            _deliver(Path(state), run, *args)
    except BackendRefused as error:
        print(json.dumps(error.payload()), flush=True)
        # A transport failure or an ambiguous Hillclimb command must be reconciled.
        return (
            3
            if error.code.endswith(("in_doubt", "timeout", "transport_unavailable"))
            else 2
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
