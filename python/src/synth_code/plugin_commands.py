"""Operator-facing activation and execution of first-party pack backends."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from synth_code_plugins._sdk import runtime_ops
from synth_code_plugins._sdk.backend_environment import (
    INLINE_APPROVAL_PACKS,
    PUBLIC_PACKS,
    Backend,
    builder_missing,
    bundled_backend,
    cannot_start,
    ensure_environment,
    plugin_envs_root,
    verified_environment,
)
from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend
from synth_code_plugins._sdk.contracts import ApprovalTier, Permission

from .client import Rejected
from .default_pack_seals import read_default_on_seal
from .history import events
from .hosted_packs import HostedPack, action_refusal
from .labels import refusal_words
from .limits import LIMITS
from .plugin_envs import plugins_root
from .session_command import session_command
from .side_agents_preference import (
    SideAgentsPreferenceError,
    default_manifest_activation,
    preference_state_dir_for,
    resolve_pack_activation,
)

_RUNTIME_PACKS = ("containers", "harbor")

_EFFECT_HEX = 32
_AR_ALGORITHMS = frozenset({"ar-single", "ar-swarm"})


def refusal_fields(refusal: BackendRefused) -> dict[str, object]:
    """What a refused `plugins` command reports: its code always comes with words, and with the next step it has."""
    fields = {"detail": refusal_words(refusal.code)} | refusal.payload()
    return fields if refusal.next_action is None else fields | {"hint": refusal.next_action}


# These worker refusals are emitted before the Hillclimb CLI can accept a launch.
_HILLCLIMB_PRELAUNCH_REFUSALS = frozenset({
    "hillclimb_absent", "hillclimb_algorithm_unshipped", "hillclimb_approval_required",
    "hillclimb_budget_required", "hillclimb_context_invalid", "hillclimb_effect_conflict",
    "hillclimb_effect_state_unavailable", "hillclimb_optimizer_mismatch",
    "hillclimb_request_changed", "hillclimb_request_invalid", "hillclimb_request_scope",
    "hillclimb_scope_path_too_long", "hillclimb_too_old", "hillclimb_wall_limit_invalid",
    "hillclimb_ar_launch_unavailable", "hillclimb_ar_supervisor_required",
    "glyph_dependency_missing",
    # Hillclimb >= 0.2.1 typed preflight refusals: the CLI exits before any run directory or daemon.
    # Not invalid_request: 0.2.1 maps any ValueError to it, which can follow a daemon start.
    "run_id_not_uuidv7", "shoal_grant_missing", "shoal_origin_unknown",
})


def _definite_launch_refusal(error: BackendRefused) -> bool:
    if error.code == "plugin_backend_refused":
        return error.cause in _HILLCLIMB_PRELAUNCH_REFUSALS
    return error.code in {
        "plugin_backend_invalid", "plugin_request_invalid", "plugin_sandbox_unavailable",
    }


# Hillclimb's refusals for a launch whose detached daemon never served readiness. Each
# settles as refused only when the run's filesystem proves no daemon ran (below).
_DAEMON_NOT_STARTED = frozenset({
    "operation_unavailable",  # readiness timeout, or the run already has an active daemon
    # Hillclimb >= 0.3.0 `DaemonExited`: the daemon exited before readiness, with its own
    # error line as the cause (`client.py` `_daemon_refusal`).
    "daemon_exited",  # a plain engine string error (exit 75)
    "campaign_config_invalid",  # serde could not read the campaign, or an untyped JSON refusal (exit 2)
    # Hillclimb's `DAEMON_TYPED_REFUSAL_CODES` (exit 2).
    "experimental_opt_in_required", "algorithm_not_shipped", "topology_not_temper_backed",
    "temper_backend_mismatch", "temper_backend_required",
})
# What Hillclimb's CLI writes into the run directory before it spawns the daemon.
_CAMPAIGN_FILE = "campaign.json"


# Hillclimb verbs whose CLI spawns the detached daemon and waits for its readiness window.
_HILLCLIMB_DAEMON_SPAWNS = frozenset({("hillclimb", "launch"), ("hillclimb", "resume")})


def spawns_hillclimb_daemon(pack: str, verb: str) -> bool:
    """Whether this backend call gets the longer ``hillclimb_daemon_spawn_seconds`` deadline."""
    return (pack, verb) in _HILLCLIMB_DAEMON_SPAWNS


def launch_refusal(error: BackendRefused, research_operation, state: Path, run_id) -> BackendRefused:
    """How a refused dispatch settles: research launches that may have spent are in doubt."""
    if (
        research_operation is not None
        and not _definite_launch_refusal(error)
        and not daemon_never_started(error, state, run_id)
    ):
        return BackendRefused("hillclimb_outcome_in_doubt", "launch", error.code, error.detail)
    return error


def daemon_never_started(error: BackendRefused, state: Path, run_id: str | None) -> bool:
    """True when a launch's daemon-start refusal provably precedes any rollout or spend.

    The refusal must be one of ``_DAEMON_NOT_STARTED``. The daemon (Hillclimb >= 0.2.1,
    ``hillclimb-daemon`` ``acquire_lock``/``listen``) holds an ``flock`` on
    ``state/sockets/<run>.lock`` and serves ``<run>.sock`` while it lives, and writes run
    state next to the CLI's ``campaign.json``; its log and the CLI's launch claim stay in
    ``state/sockets/`` (``<run>.log``, ``<run>.launch``). With no socket, the lock free and
    nothing but ``campaign.json`` in the run directory, no daemon ran the run, so the
    launch settles as refused. Any other shape stays in doubt.
    """
    if (
        error.code != "plugin_backend_refused"
        or error.cause not in _DAEMON_NOT_STARTED
        or run_id is None
    ):
        return False
    sockets = state / "sockets"
    if (sockets / f"{run_id}.sock").exists():
        return False
    try:
        written = {entry.name for entry in (state / "runs" / run_id).iterdir()}
    except FileNotFoundError:
        written = set()
    except OSError:
        return False
    if not written <= {_CAMPAIGN_FILE}:
        return False
    lock = sockets / f"{run_id}.lock"
    try:
        with lock.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return True
    except OSError:
        return False  # locked by a live daemon, or unreadable: cannot rule out spend
    return True


def launch_docker(pack, verb, effect, research_operation, permissions, *, resolve=None):
    """Docker for the spawn of an owner-approved research ``hillclimb_launch`` only, else None.

    The pack must declare ``Permission.DOCKER``; every other pack, verb or unapproved call
    gets none. Docker that cannot be reached refuses ``docker_unavailable`` here, before
    any grant is minted or claim made.
    """
    if (
        effect is None
        or research_operation is None
        or (pack, verb) != ("hillclimb", "launch")
        or Permission.DOCKER not in permissions
    ):
        return None
    from . import docker_access

    return (docker_access.resolve if resolve is None else resolve)()


def build_lane_offered(*, edition=None, home=None) -> bool:
    """Whether an approved launch on this install would be handed the host build lane.

    A public install never is (the lane is owner infrastructure), and neither is a host whose
    build-lane client is missing. The launch card discloses the lane only when this holds (live14-gepa7).
    """
    from .edition import BUILD_EDITION, Edition

    if (BUILD_EDITION if edition is None else edition) is Edition.PUBLIC:
        return False
    from . import build_lane_access

    return build_lane_access.installed(home)


def launch_build_lane(pack, verb, effect, research_operation, permissions, *, resolve=None):
    """The host build lane for the spawn of an owner-approved research ``hillclimb_launch`` only.

    The pack must declare ``Permission.BUILD_LANE``; every other pack, verb or unapproved
    call gets none. A lane that cannot be reached refuses ``build_lane_unavailable`` here,
    before any grant is minted or claim made.
    """
    if (
        effect is None
        or research_operation is None
        or (pack, verb) != ("hillclimb", "launch")
        or Permission.BUILD_LANE not in permissions
    ):
        return None
    from .edition import BUILD_EDITION, Edition

    if BUILD_EDITION is Edition.PUBLIC:
        return None  # The build lane is owner infrastructure; a public install has none.
    from . import build_lane_access

    return (build_lane_access.resolve if resolve is None else resolve)()


def launch_preflight(state, values):
    """Local checks on the approved request before a grant is minted (stage ``preflight``).

    The scoped request must be readable inside the pack state, match its approved digest
    and be a ``synth.run.request.v2`` TOML. Hillclimb has no separate preflight command,
    so these are the host-side checks that run before any spend can be reserved.
    """
    try:
        path = (state / values["request"]).resolve(strict=True)
        if not path.is_relative_to(state.resolve()):
            raise ValueError("scope")
        contents = path.read_bytes()
        if hashlib.sha256(contents).hexdigest() != values["request_sha256"]:
            raise BackendRefused("hillclimb_request_changed", "preflight", "request_digest")
        document = tomllib.loads(contents.decode("utf-8"))
    except BackendRefused:
        raise
    except (OSError, RuntimeError, KeyError, TypeError, ValueError) as error:
        raise BackendRefused(
            "hillclimb_request_invalid", "preflight", "request_unreadable"
        ) from error
    if document.get("schema_version") != "synth.run.request.v2":
        raise BackendRefused("hillclimb_request_invalid", "preflight", "request_schema")
    return document


_STAGED_HARBOR_WORKSPACE = re.compile(r"harbor/[a-f0-9]{64}/craftax-classic-rust-policy-v1", re.ASCII)


def _temper_wall_seconds_max() -> int:
    # Reserve two shutdown windows inside the one-hour grant for cleanup and settlement (3540 s).
    return LIMITS.hillclimb_glyph_launch_wait_seconds - (
        LIMITS.hillclimb_ar_worker_shutdown_seconds + LIMITS.hillclimb_ar_worker_shutdown_seconds
    )


def _temper_exchange_margin_seconds() -> int:
    return LIMITS.hillclimb_ar_worker_start_seconds + LIMITS.hillclimb_ar_worker_shutdown_seconds


def temper_launch_access(state: Path, workspace: Path, values: dict) -> tuple[Path, int]:
    """Bind the approved Harbor target into the foreground Temper worker (SYN-6606)."""
    document = launch_preflight(state, values)
    try:
        target = document["affordances"]["target"]
        if target["kind"] != "harbor":
            raise ValueError("target_kind")
        supplied = Path(target["workspace"])
        target_path = supplied.resolve(strict=True)
        if supplied != target_path or not target_path.is_relative_to(workspace.resolve()):
            raise ValueError("target_scope")
        evaluator = (target_path / "tests" / "test.sh").resolve(strict=True)
        if not evaluator.is_relative_to(target_path) or not evaluator.is_file():
            raise ValueError("target_evaluator")
        wall = document["limits"]["wall_time_seconds_max"]
        if type(wall) is not int or not 0 < wall <= _temper_wall_seconds_max():
            raise ValueError("wall_limit")
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
        raise BackendRefused(
            "hillclimb_request_invalid",
            "preflight",
            "temper_requires_bounded_harbor_target_in_workspace",
        ) from error
    return target_path, wall + _temper_exchange_margin_seconds()


def prepare_launch(pack, verb, effect, research_operation, values, state, permissions, *,
                   hillclimb_preflight, inspect_image=None, resolve=None, issue=None, before_mint=None):
    """Docker, local checks, Hillclimb's own $0 dry run, then (last) the grant: ``(grant, docker)``.

    Minting reserves the card's cap for up to an hour, so every check that can refuse
    runs first; a refused check strands nothing. ``hillclimb_preflight`` runs the
    sandboxed backend's ``--dry-run`` (no grant, no Docker, no daemon); its refusal is
    definite (``hillclimb_preflight_refused``) and the launch never starts.
    """
    docker = launch_docker(pack, verb, effect, research_operation, permissions, resolve=resolve)
    if effect is not None and research_operation is not None and (pack, verb) == ("hillclimb", "launch"):
        launch_preflight(state, values)
        try:
            hillclimb_preflight()
            if inspect_image is not None:
                inspect_image(docker)
        except BackendRefused as refused:
            raise BackendRefused(
                "hillclimb_preflight_refused", "preflight", refused.cause, refused.detail
            ) from refused
    if before_mint is not None:
        before_mint()
    grant = scoped_launch_grant(pack, verb, effect, research_operation, values, state, issue=issue)
    return grant, docker


def scoped_launch_grant(pack, verb, effect, research_operation, values, state, *, issue=None):
    """The scoped Shoal token for an owner-approved research Hillclimb launch, else None.

    Only the ``hillclimb_launch`` card (paid spend, owner effect, research operation)
    gets a credential; every other dispatch, approved or not, gets none. A launch
    that should get one and cannot is refused typed (``shoal_grant_missing``).
    """
    if effect is None or research_operation is None or (pack, verb) != ("hillclimb", "launch"):
        return None
    from . import launch_grant

    issue = launch_grant.issue if issue is None else issue
    try:
        request_path = (state / values["request"]).resolve(strict=True)
        if not request_path.is_relative_to(state.resolve()):
            raise launch_grant.LaunchGrantRefused(launch_grant.Cause.REQUEST_UNREADABLE, "scope")
        return issue(effect, values["cost_usd_max"], request_path, values["request_sha256"]).token
    except (OSError, RuntimeError, KeyError, TypeError) as error:
        raise BackendRefused(
            launch_grant.REFUSAL_CODE, "grant", launch_grant.Cause.REQUEST_UNREADABLE.value
        ) from error
    except launch_grant.LaunchGrantRefused as refused:
        raise BackendRefused(
            refused.code, "grant", refused.cause.value, refused.detail or None
        ) from refused


def parsers(sub):
    actions = sub.add_subparsers(dest="plugin_action", required=True)
    runtime = actions.add_parser(
        "runtime", help="Owner commands for a pack's host-brokered runtime"
    )
    runtime_actions = runtime.add_subparsers(dest="runtime_action", required=True)
    for action in ("register", "show", "revoke", "revocation-status", "retry-revocation"):
        command = runtime_actions.add_parser(action)
        if action in ("revocation-status", "retry-revocation"):
            command.add_argument("pack")
        else:
            command.add_argument("pack", choices=_RUNTIME_PACKS)
        if action == "register":
            command.add_argument("--endpoint", required=True)
            # The credential is read from a 0600 file by the registry; never argv.
            command.add_argument("--credential-file")
            command.add_argument("--effect")
    stage = actions.add_parser("stage-harbor", help="Stage the canonical Craftax Harbor task")
    stage.set_defaults(pack="hillclimb")
    stage.add_argument("--task-dir", type=Path, required=True)
    download = actions.add_parser("download", help="Download a pinned, reviewed Synth pack")
    download.add_argument("pack")
    download.add_argument("--commit", required=True, help="Exact commit from the Synth release lock")
    download.add_argument("--sha256", required=True, help="SHA-256 from the Synth release lock")
    list_cmd = actions.add_parser("list", help="List all plugins from the unified registry")
    list_cmd.set_defaults(pack=None)
    list_cmd.add_argument("--origin", choices=("built_in", "user", "project", "session", "community"))
    list_cmd.add_argument("--edition", dest="edition_scope", choices=("public", "development"))
    list_cmd.add_argument("--experimental", action="store_true", default=None)
    inspect_cmd = actions.add_parser("inspect", help="Inspect one plugin package, capabilities, permissions and activity")
    inspect_cmd.add_argument("pack")
    perms_cmd = actions.add_parser("permissions", help="Inspect declared and effective permissions for a plugin")
    perms_cmd.add_argument("pack")
    activity_cmd = actions.add_parser("activity", help="Inspect observed runtime and approval activity")
    activity_cmd.add_argument("pack", nargs="?", default=None)
    activity_cmd.add_argument("--limit", type=int, default=50)
    for action, target in (("install", "source"), ("remove", "pack")):
        command = actions.add_parser(action, help=f"{action.capitalize()} a plugin package in this project")
        command.add_argument("pack", metavar=target.upper())
        command.add_argument("--confirm", dest="digest", help="Digest of the change shown without this option")
    for action in ("enable", "disable", "undo", "status", "call"):
        command = actions.add_parser(action)
        command.add_argument("pack")
        if action in ("enable", "disable", "undo"):
            command.add_argument("--confirm", dest="digest", help="Digest of the change shown without this option")
        if action == "call":
            command.add_argument("verb")
            command.add_argument("--arguments", default="{}")
            command.add_argument("--effect")
            command.add_argument(
                "--request-effect",
                action="store_true",
                help="Request approval for a read operation that needs declared process or network access",
            )


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


SETTING_PREFIX = "pack-setting-"
# An undo's effect id carries this marker, so the next undo steps further back instead of
# toggling the undo itself (SYN-6451).
_UNDO_PREFIX = SETTING_PREFIX + "undo-"


_DIGEST_HEX = re.compile(r"[0-9a-f]{64}")


def _scan_setting_events(client, pack, *, rows=None):
    """Scan journal events for authorized committed settings and pending enable candidates."""
    # The marker file is only the native effect destination. Authority comes
    # from the committed proposal and its successful delivery in this run.
    name = f"synth-plugin-{pack}.json"
    owner_proposals = set()
    core_proposals = {}
    approved_core = set()
    owner_approved = {}
    candidates = []
    terminal = set()
    committed = []
    committed_order = 0
    for order, row in enumerate(events(client) if rows is None else rows, start=1):
        payload = row["payload"]
        effect = payload.get("effect")
        if not isinstance(effect, str) or not effect.startswith(SETTING_PREFIX):
            continue
        kind = row["kind"]
        if kind == "effect.proposed" and payload.get("target") == name:
            actor = row.get("actor_ref")
            if actor == {"kind": "owner"}:
                owner_proposals.add(effect)
                if not effect.startswith(_UNDO_PREFIX):
                    candidates.append(
                        (order, "owner", effect, payload.get("digest"), "before" in payload, payload.get("before"))
                    )
            elif (
                actor == {"kind": "agent", "id": "core"}
                and payload.get("action") == "enable_pack"
                and isinstance(payload.get("digest"), str)
            ):
                core_proposals[effect] = payload["digest"]
                candidates.append((order, "core", effect, payload["digest"], False, None))
        elif kind == "effect.approved":
            digest = payload.get("digest")
            if row.get("actor_ref") == {"kind": "owner"} and isinstance(digest, str):
                owner_approved[effect] = digest
                if effect in core_proposals and digest == core_proposals[effect]:
                    approved_core.add(effect)
        elif kind == "effect.succeeded" or (
            kind == "effect.reconciled" and payload.get("result") == "succeeded"
        ):
            terminal.add(effect)
            if effect in owner_proposals or effect in approved_core:
                committed.append(effect)
                committed_order = order
        elif kind in ("effect.denied", "effect.deferred", "effect.superseded", "effect.refused") or (
            kind == "effect.reconciled" and payload.get("result") == "refused"
        ):
            terminal.add(effect)
    return committed, committed_order, candidates, owner_approved, terminal


def _committed(client, pack):
    """Effect ids of authorized succeeded setting changes for PACK, in journal order."""
    return _scan_setting_events(client, pack)[0]


def _undo_stack(committed):
    """The changes still in force: each committed undo cancels the change before it."""
    stack = []
    for effect in committed:
        if not effect.startswith(_UNDO_PREFIX):
            stack.append(effect)
        elif stack:
            stack.pop()
    return stack


def _setting(client, pack, effect):
    name = f"synth-plugin-{pack}.json"
    preview = client.send("preview", effect=effect)
    if preview["phase"] != "succeeded" or preview["name"] != name:
        raise BackendRefused("plugin_approval_invalid", "activate", "effect_mismatch")
    if preview.get("action") == "enable_pack":
        value = preview.get("output")
        digest = value.get("digest") if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("pack") != pack
            or value.get("enabled") is not True
            or not isinstance(digest, str)
            or _DIGEST_HEX.fullmatch(digest) is None
        ):
            raise BackendRefused("plugin_approval_invalid", "activate", "invalid_setting")
        return {
            **preview,
            "content": _encoded({"pack": pack, "enabled": True, "digest": digest}),
        }
    value = json.loads(preview["content"])
    if (
        not isinstance(value, dict)
        or value.get("pack") != pack
        or type(value.get("enabled")) is not bool
    ):
        raise BackendRefused("plugin_approval_invalid", "activate", "invalid_setting")
    return preview


def cannot_start_line(pack: str) -> str | None:
    """Why PACK would not start on this computer once it is approved, with the step that helps."""
    if pack not in PUBLIC_PACKS or (refusal := cannot_start(bundled_backend(pack))) is None:
        return None
    step = "" if refusal.next_action is None else f". {refusal.next_action}"
    return f"{pack} cannot start here yet: {refusal_words(refusal.code)}{step}"


@dataclass(frozen=True, slots=True)
class PackInstall:
    """What became of the pack that an applied approval switched on: installed, or REFUSED here."""

    pack: str
    environment: str | None = None
    refused: BackendRefused | None = None

    @property
    def installed(self) -> dict[str, object] | None:
        return None if self.refused else {"pack": self.pack, "enabled": True, "environment": self.environment}

    @property
    def fault(self) -> str:
        """`econ cannot start: cannot find uv`; empty once the pack is installed."""
        return "" if self.refused is None else f"{self.pack} cannot start: {refusal_words(self.refused.code)}"


@dataclass(frozen=True, slots=True)
class ApprovedPack:
    """A pack that the owner switched on, with the digest of the program that was approved."""

    pack: str
    digest: str


def _wanted(setting: dict[str, object]) -> ApprovedPack | None:
    pack, digest = setting.get("pack"), setting.get("digest")
    if setting.get("enabled") is not True or pack not in PUBLIC_PACKS:
        return None
    return ApprovedPack(pack, digest if isinstance(digest, str) else "")


def approved_pack(client, effect: str) -> ApprovedPack | None:
    """The pack that the owner's applied EFFECT switched on. None: EFFECT switched on no such pack, or is not applied."""
    if not effect.startswith(SETTING_PREFIX) or client.viewer is not None:
        return None
    preview = client.send("preview", effect=effect)
    if preview.get("phase") != "succeeded" or preview.get("action") == "enable_pack":
        return None  # The runtime installs the pack of Core's card itself.
    return _wanted(json.loads(preview["content"]))


def install_pack(approved: ApprovedPack) -> PackInstall:
    """Install APPROVED. The approval stands either way, so what stops the installation is part of the answer."""
    try:
        backend = bundled_backend(approved.pack)
        if approved.digest != backend.digest:
            raise BackendRefused("plugin_approval_invalid", "activate", "backend_digest_mismatch")
        ensure_environment(backend, plugin_envs_root())
    except BackendRefused as refusal:
        return PackInstall(approved.pack, refused=refusal)
    except OSError as error:
        return PackInstall(approved.pack, refused=BackendRefused("plugin_backend_unavailable", "build", type(error).__name__))
    return PackInstall(approved.pack, backend.digest)


def install_approved(client, effect: str) -> PackInstall | None:
    """Install the pack that the owner's applied EFFECT switched on. None: EFFECT switched on no such pack."""
    approved = approved_pack(client, effect)
    return None if approved is None else install_pack(approved)


def environment_sealed(approved: ApprovedPack) -> bool:
    """Whether an install of APPROVED was finished. Each use verifies the files themselves."""
    return (plugin_envs_root() / f"{approved.digest}.sha256").is_file()


def unfinished_packs(client, shipped: Callable[[str], Backend] = bundled_backend) -> list[tuple[str, ApprovedPack]]:
    """The packs that are switched on in this run and were never installed, each with its effect."""
    if client.viewer is not None:
        return []
    rows, left = list(events(client)), []
    for pack in PUBLIC_PACKS:
        if not (committed := _scan_setting_events(client, pack, rows=rows)[0]):
            continue
        approved = _wanted(json.loads(_setting(client, pack, committed[-1])["content"]))
        # A changed program needs a new approval, which the list of plugins asks for.
        if approved is not None and not environment_sealed(approved) and shipped(pack).digest == approved.digest:
            left.append((committed[-1], approved))
    return left


def _being_installed(backend, envs_root: Path) -> bool:
    """Whether some session builds BACKEND now: `ensure_environment` holds this lock meanwhile."""
    try:
        with (envs_root / f"{backend.digest}.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False
    return False


def _latest(client, pack):
    committed = _committed(client, pack)
    return _setting(client, pack, committed[-1]) if committed else None


def _undo(client, pack, previous):
    """Propose the setting recorded before the last change still in force; refuse with none."""
    stack = _undo_stack(_committed(client, pack))
    if not stack:
        raise BackendRefused("plugin_undo_unavailable", "activate", "no_previous_setting")
    restored = (
        json.loads(_setting(client, pack, stack[-2])["content"])
        if len(stack) > 1
        else {"pack": pack, "enabled": False}  # the state before the first change: off
    )
    return _propose(client, f"synth-plugin-{pack}.json", restored, previous, prefix=_UNDO_PREFIX)


def _marker(client, name):
    """The checkout's current marker file, or None when there is none."""
    try:
        return client.send("read", name=name)
    except Rejected as error:
        if (error.refusal or {}).get("code") == "target_not_found" or str(error) == "target_not_found":
            return None
        raise


def _expected_before(client, name, previous):
    base = (
        _marker(client, name)
        if (previous is None or previous.get("action") == "enable_pack")
        else previous
    )
    if base is None:
        return None, None
    content = base["content"]
    return content, hashlib.sha256(content.encode()).hexdigest()


def _finalize_approved_enable(client, pack, effect, backend, new_setting, envs_root):
    client.send("execute", effect=effect)
    settled = client.send("preview", effect=effect)
    phase = settled.get("phase")
    if phase == "succeeded":
        validated = _setting(client, pack, effect)
        if json.loads(validated["content"]) != new_setting:
            raise BackendRefused("plugin_approval_invalid", "activate", "invalid_setting")
        ensure_environment(backend, envs_root)
        return {"pack": pack, "enabled": True, "environment": backend.digest}
    if phase in ("approved", "claimed", "dispatching", "in_doubt"):
        return {"status": phase, "effect": effect, "digest": settled["digest"]}
    raise BackendRefused("plugin_enable_refused", "activate", str(phase))


def _resume_pending_enable(client, pack, name, backend, new_setting, previous, envs_root, scan):
    """Reuse a matching pending enable proposal or execute an owner-approved one instead of re-queuing."""
    _, committed_order, candidates, owner_approved, terminal = scan
    encoded_setting = _encoded(new_setting)
    expected_before = None
    for order, origin, effect, proposed_digest, has_before, before_hash in reversed(candidates):
        if order <= committed_order or effect in terminal:
            continue
        preview = client.send("preview", effect=effect)
        if preview.get("name") != name:
            continue
        phase = preview.get("phase")
        if phase in ("denied", "refused", "succeeded", "superseded"):
            continue
        digest = preview.get("digest")
        if origin == "owner":
            if preview.get("content") != encoded_setting:
                continue
            if proposed_digest is not None and digest != proposed_digest:
                continue
        elif preview.get("action") != "enable_pack" or digest != proposed_digest:
            continue
        if phase == "proposed":
            if origin == "owner":
                if expected_before is None:
                    expected_before = _expected_before(client, name, previous)
                expected_content, expected_hash = expected_before
                if has_before:
                    if before_hash != expected_hash:
                        continue
                elif preview.get("before_content") != expected_content:
                    continue
            return {"status": "approval_required", "effect": effect, "digest": digest}
        if phase in ("approved", "claimed", "dispatching", "in_doubt"):
            if owner_approved.get(effect) != digest:
                continue
            return _finalize_approved_enable(
                client, pack, effect, backend, new_setting, envs_root
            )
    return None


def _default_on_status(state_dir, pack, envs_root):
    seal_entry = read_default_on_seal(state_dir, pack)
    if seal_entry is None:
        return None, {
            "pack": pack,
            "enabled": True,
            "activation": "default_on",
            "status": "awaiting_environment",
        }
    if seal_entry["status"] == "failed":
        error_payload = {key: value for key, value in seal_entry.items() if key != "status"}
        return None, {
            "pack": pack,
            "enabled": True,
            "activation": "default_on",
            "status": "awaiting_environment",
            "error": error_payload,
        }
    backend = bundled_backend(pack)
    if seal_entry["digest"] != backend.digest:
        return None, {
            "pack": pack,
            "enabled": True,
            "activation": "default_on",
            "status": "awaiting_environment",
            "error": {
                "code": "plugin_environment_stale",
                "stage": "activate",
                "cause": "backend_digest_mismatch",
            },
        }
    if verified_environment(backend, envs_root):
        return backend, {
            "pack": pack,
            "enabled": True,
            "activation": "default_on",
            "status": "active",
            "environment": backend.digest,
        }
    return None, {
        "pack": pack,
        "enabled": True,
        "activation": "default_on",
        "status": "awaiting_environment",
    }


def _propose(client, name, content, previous=None, prefix=SETTING_PREFIX, *, fresh_name=False):
    """Propose writing ``name``. ``fresh_name`` marks a per-proposal uuid name no checkout
    can already hold, so it is a create; a stable marker name replaces what is there."""
    arguments = {
        "effect": prefix + uuid4().hex,
        "name": name,
        "content": _encoded(content),
    }
    if (previous is None or previous.get("action") == "enable_pack") and not fresh_name:
        # The marker lives in the checkout and outlives the run whose journal authorized it;
        # a later run's first setting (or a change after Core's enable_pack) replaces the
        # file that is there, if any (SYN-6247).
        previous = _marker(client, name)
    if previous is not None:
        arguments.update(
            action="replace",
            before=hashlib.sha256(previous["content"].encode()).hexdigest(),
        )
    receipt = client.send("propose", **arguments)
    return {"status": "approval_required", **receipt}


def _verify_owner_effect(client, effect, intent, *, prefix, name_prefix, stage="dispatch"):
    """The owner proposed exactly this intent under ``effect`` and it was committed."""
    if (
        not isinstance(effect, str)
        or not effect.startswith(prefix)
        or len(effect) != len(prefix) + _EFFECT_HEX
        or not all(c in "0123456789abcdef" for c in effect[len(prefix) :])
    ):
        raise BackendRefused("plugin_approval_invalid", stage, "effect_id")
    if not any(
        row["kind"] == "effect.proposed"
        and row.get("actor_ref") == {"kind": "owner"}
        and row["payload"].get("effect") == effect
        for row in events(client)
    ):
        raise BackendRefused("plugin_approval_invalid", stage, "owner_proposal_required")
    grant = client.send("preview", effect=effect)
    if (
        grant["phase"] != "succeeded"
        or grant["content"] != _encoded(intent)
        or not grant["name"].startswith(name_prefix)
    ):
        raise BackendRefused("plugin_approval_invalid", stage, "committed_intent_required")


def answer_text(result: dict[str, object], *, terminal: bool) -> str:
    """What a `plugins` command prints: JSON, but on a terminal an empty job list is words."""
    return "No jobs" if terminal and result == {"jobs": []} else json.dumps(result, ensure_ascii=True)








def _scope(client, workspace, pack):
    return hashlib.sha256(
        _encoded(
            [str(workspace.resolve()), str(client.state.resolve()), client.run, pack]
        ).encode()
    ).hexdigest()


def _runtime_broker(registry):
    """The host broker (SYN-6385 S2b). Unsandboxed; runs as the owner."""
    from .runtime_broker import RuntimeBroker

    return RuntimeBroker(registry, registry.root / "ledger.sqlite")


def _runtime_registry():
    from .runtime_registry import RuntimeRegistry

    return RuntimeRegistry()


def dispatch_runtime(
    invoke, broker, *, scope, pack, pack_digest, verb, owner_effect, approved_arguments
):
    """Plan -> broker -> project for a runtime-backed verb (SYN-6385 section 5).

    ``invoke(phase, operation_result)`` runs one fresh sandboxed worker process.
    ``owner_effect`` is the already-verified committed owner effect, or None for
    an unapproved read dispatch. ``approved_arguments`` are the verb arguments the
    owner approved (or, for a read, requested); the broker refuses any planned
    operation they do not determine exactly. Returns the worker's project-phase
    result; the caller validates it against the verb's declared output schema.
    """
    spec = runtime_ops.OPS_BY_VERB[(pack, verb)]
    plan = runtime_ops.parse_plan_reply(invoke("plan", None), pack=pack, verb=verb)
    if plan.operation is None:
        # Only verbs that need no runtime may answer in plan; every mapped verb does.
        raise runtime_ops.RuntimeOpRefused(
            runtime_ops.RuntimeRefusalCode.OP_INVALID, "plan", "operation_required"
        )
    operation = plan.operation
    # C1: the approved arguments alone determine the operation; the broker repeats this.
    expected = runtime_ops.parse_operation({"op": spec.op, "args": dict(approved_arguments)})
    if runtime_ops.canonical_json(expected.to_json()) != runtime_ops.canonical_json(
        operation.to_json()
    ):
        raise runtime_ops.RuntimeOpRefused(
            runtime_ops.RuntimeRefusalCode.OP_INVALID,
            operation.op,
            "operation_differs_from_approval",
        )
    mutating = spec.approval is runtime_ops.Approval.MUTATE
    if mutating and owner_effect is None:
        raise runtime_ops.RuntimeOpRefused(
            runtime_ops.RuntimeRefusalCode.APPROVAL_REQUIRED,
            operation.op,
            "owner_effect_required",
        )
    raw = broker.execute(
        scope=scope,
        pack=pack,
        pack_digest=pack_digest,
        verb=verb,
        operation=operation,
        owner_effect=owner_effect if mutating else None,
        approved_arguments=approved_arguments,
    )
    result = runtime_ops.parse_operation_result(raw, operation)
    if result.status != "ok":
        raise runtime_ops.RuntimeOpRefused(
            result.code, result.stage or operation.op, "runtime_refused_operation"
        )
    return invoke("project", raw)


def run_runtime(client, workspace, *, runtime_action, pack, endpoint=None,
                credential_file=None, effect=None, registry=None):
    """Owner-only registration and explicit local revocation follow-up."""
    from . import plugin_revocation_notice as notices

    if runtime_action in ("revocation-status", "retry-revocation"):
        if client.viewer is not None:
            raise BackendRefused("plugin_not_allowed", "runtime", "owner_required")
        if runtime_action == "revocation-status":
            return {"pending": notices.pending_revocation(client, pack)}
        target = str(workspace.resolve())
        review = notices.review_revocation(client, pack, workspace=target)
        result = notices.retry_revocation(client, pack, review, confirmed=True, workspace=target)
        return {"pending": result.pending, "acknowledged": result.sent,
                "invalidated_effects": list(result.invalidated),
                "warning_code": result.warning.code if result.warning else None}
    if pack not in _RUNTIME_PACKS or client.viewer is not None:
        raise BackendRefused(
            "plugin_not_allowed", "runtime", "owner_and_runtime_pack_required"
        )
    if runtime_action == "register" and notices.pending_revocation(client, pack):
        raise BackendRefused("plugin_not_allowed", "runtime", "revocation_pending")
    if runtime_action != "revoke":
        client.send("start")
    registry = registry or _runtime_registry()
    digest = bundled_backend(pack).digest
    scope = _scope(client, workspace, pack)
    if runtime_action == "show":
        return registry.show(scope, pack, digest)
    if runtime_action == "revoke":
        target = str(workspace.resolve())
        # Do not put a never-registered package on hold. A crash after the
        # registry commit can leave an unfinished notice for an already revoked pack.
        from .runtime_registry import RuntimeCode, RuntimeRegistry

        already_revoked = False
        if isinstance(registry, RuntimeRegistry):
            try:
                registry.resolve(scope, pack, digest, stage="revoke")
            except BackendRefused as refusal:
                if refusal.code != RuntimeCode.REVOKED or not notices.pending_revocation(client, pack):
                    raise
                already_revoked = True
        prepared = notices.prepare_revocation(client, pack, workspace=target)
        revoked = {"revoked": True} if already_revoked else registry.revoke(scope, pack, digest)
        notice = notices.notify_access_revoked(client, pack, workspace=target, prepared=prepared)
        revoked = {**revoked, "runtime_revocation_pending": notice.pending}
        if notice.warning is not None:
            return {**revoked, "warning": notice.warning.line, "warning_code": notice.warning.code}
        return {**revoked, "invalidated_effects": list(notice.invalidated)}
    if runtime_action != "register":
        raise BackendRefused("plugin_request_invalid", "runtime", "runtime_action")
    source = None
    credential_sha256 = None
    if credential_file is not None:
        # The registry opens it (O_NOFOLLOW, 0600). Only the path and a content digest
        # enter the intent (C7): registration refuses if the content changed since approval.
        from .runtime_registry import credential_file_digest

        source = str(Path(credential_file).expanduser().absolute())
        credential_sha256 = credential_file_digest(Path(source))
    intent = {
        "pack": pack,
        "environment": digest,
        "scope": scope,
        "runtime": "register",
        "endpoint": endpoint,
        "credential_file": source,
        "credential_sha256": credential_sha256,
    }
    if effect is None:
        return _propose(
            client,
            "synth-pack-runtime-" + uuid4().hex + ".json",
            intent,
            prefix="pack-runtime-",
            fresh_name=True,
        )
    _verify_owner_effect(
        client,
        effect,
        intent,
        prefix="pack-runtime-",
        name_prefix="synth-pack-runtime-",
        stage="runtime",
    )
    if notices.pending_revocation(client, pack):
        raise BackendRefused("plugin_not_allowed", "runtime", "revocation_pending")
    record = registry.register(
        scope=scope,
        pack=pack,
        pack_digest=digest,
        endpoint=endpoint,
        registered_effect=effect,
        credential_file=Path(source) if source else None,
        credential_sha256=credential_sha256,
    )
    return record.redacted()


def validate_output(schemas, declared, verb, result):
    """The worker's final result must match the verb's declared output schema."""
    from synth_code_plugins._sdk.contracts import ContractError

    try:
        schemas.encode(declared.output_schema_ref, verb, result, 65536)
    except ContractError as error:
        raise BackendRefused(
            "plugin_output_invalid", "validate", "declared_schema"
        ) from error


def _state_directory(root, scope):
    # The sandbox binds the resolved state directory, so its request must use the
    # same path even when the operator's home is a symlink.
    root = root.resolve()
    # Preserve existing custody. Compact allocation fits native Unix socket paths
    # even when the full cryptographic scope key would exceed sockaddr_un.
    previous = root / "state" / scope
    if previous.is_dir():
        return previous
    base = root.parent / "p"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(base / "scopes.sqlite", timeout=LIMITS.plugin_scopes_db_timeout_seconds)
    try:
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS scopes (id INTEGER PRIMARY KEY, scope TEXT UNIQUE NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO scopes(scope) VALUES (?)", (scope,))
            (number,) = db.execute(
                "SELECT id FROM scopes WHERE scope = ?", (scope,)
            ).fetchone()
    finally:
        db.close()
    return base / str(number)


def status_arguments_valid(values):
    """A plugin `status` request's arguments: exactly a source id within the cap."""
    return (
        set(values) == {"source"}
        and isinstance(values["source"], str)
        and 0 < len(values["source"]) <= LIMITS.plugin_command_source_id_chars_max
    )


def inline_pack_status(client, pack, *, previous=None):
    """Read explicit native owner approval for this run and these installed pack bytes."""
    from synth_code_plugins._sdk.backend_environment import inline_pack_digest

    if client.viewer is not None:
        raise BackendRefused("plugin_not_allowed", "dispatch", "owner_and_bundled_pack_required")
    digest = inline_pack_digest(pack)
    if previous is None:
        previous = _latest(client, pack)
    setting = json.loads(previous["content"]) if previous else {}
    enabled = ((previous or {}).get("action") != "enable_pack"
               and setting == {"pack": pack, "enabled": True, "digest": digest})
    return {"pack": pack, "enabled": enabled,
            "status": "active" if enabled else "approval_required", "digest": digest}


class InlineApproval:
    """One owner grant for an already installed, in-process adapter and one run."""

    def __init__(self, client, pack):
        from synth_code_plugins._sdk.backend_environment import inline_pack

        if client.viewer is not None:
            raise BackendRefused("plugin_not_allowed", "source", "owner_required")
        self.client, self.run, self.pack = client, client.run, pack
        self.installed = inline_pack(pack)
        self.cursor = 0
        self.effect = self._approved_effect()
        self.require_current()

    def _approved_effect(self):
        def rows():
            for row in events(self.client):
                self.cursor = row["seq"]
                yield row

        committed, *_ = _scan_setting_events(self.client, self.pack, rows=rows())
        if committed:
            setting = _setting(self.client, self.pack, committed[-1])
            if (setting.get("action") != "enable_pack" and json.loads(setting["content"]) ==
                    {"pack": self.pack, "enabled": True, "digest": self.installed.digest}):
                return committed[-1]
        raise BackendRefused("plugin_disabled", "source", "approved_enable_required")

    def require_current(self):
        """Read only new events between frames. Even re-enabling the same bytes needs a new feed."""
        if self.client.viewer is not None or self.client.run != self.run or self.effect is None:
            raise BackendRefused("plugin_disabled", "source", "approval_changed")
        original, self.effect = self.effect, None
        self.installed.require_current()
        for row in events(self.client, after=self.cursor):
            self.cursor = row["seq"]
            if row["kind"] in ("effect.succeeded", "effect.reconciled") and str(
                row["payload"].get("effect", "")
            ).startswith(SETTING_PREFIX):
                if self._approved_effect() != original:
                    raise BackendRefused("plugin_disabled", "source", "approval_changed")
                break
        self.effect = original


def _inline_pack_action(client, pack, action, *, verb, arguments):
    client.send("start")
    scan = _scan_setting_events(client, pack)
    committed, order, candidates, _, terminal = scan
    previous = _setting(client, pack, committed[-1]) if committed else None
    name = f"synth-plugin-{pack}.json"
    if action == "disable":
        # Revoking a recorded grant must also work after an upgrade or removal.
        if previous and json.loads(previous["content"]).get("enabled") is True:
            return _propose(client, name, {"pack": pack, "enabled": False}, previous)
        return {"pack": pack, "enabled": False, "status": "disabled"}
    status = inline_pack_status(client, pack, previous=previous)
    if action == "status":
        return status
    if action == "undo":
        return _undo(client, pack, previous)
    if action == "enable":
        if status["enabled"]:
            return status
        proposed = {"pack": pack, "enabled": True, "digest": status["digest"]}
        for sequence, origin, effect, *_ in reversed(candidates):
            if sequence <= order or origin != "owner" or effect in terminal:
                continue
            preview = client.send("preview", effect=effect)
            if preview.get("content") == _encoded(proposed) and preview["phase"] in ("proposed", "approved"):
                return {"status": "approval_required", "effect": effect, "digest": preview["digest"]}
        return _propose(client, name, proposed, previous)
    if not status["enabled"]:
        raise BackendRefused("plugin_disabled", "dispatch", "approved_enable_required")
    from synth_code_plugins._sdk.tools import packs

    try:
        values = json.loads(arguments)
        if verb != "status" or not status_arguments_valid(values):
            raise ValueError
    except (TypeError, ValueError, RecursionError) as error:
        raise BackendRefused("plugin_request_invalid", "validate", "declared_schema") from error
    approval = InlineApproval(client, pack)
    adapter = packs(include={pack})[pack]
    approval.require_current()
    result = adapter.manage(client, verb, values["source"]).result
    approval.require_current()
    return result


def _not_allowed(client, workspace, plugin_action, pack) -> BackendRefused:
    """An unknown name is not found; a known extension without this action is named."""
    from . import plugin_registry

    cause = "owner_and_bundled_pack_required"
    if client.viewer is not None:
        return BackendRefused("plugin_not_allowed", "dispatch", cause)
    try:
        plugin_registry.inspect_plugin(plugin_registry.RegistryContext(workspace=workspace, client=client), pack)
    except plugin_registry.PluginNotFoundError as error:
        return BackendRefused(error.code, error.stage, error.cause, error.detail)
    return BackendRefused("plugin_not_allowed", "dispatch", cause, f"{pack} has no `plugins {plugin_action}`")


def _status_from_registry(client, workspace, pack):
    """Project CLI `plugins status` from the unified registry while preserving legacy pack shapes."""
    from . import plugin_registry

    ctx = plugin_registry.RegistryContext(workspace=workspace, client=client)
    try:
        inspected = plugin_registry.inspect_plugin(ctx, pack)
    except plugin_registry.PluginRegistryError as error:
        raise BackendRefused(error.code, error.stage, error.cause, error.detail) from error
    record = inspected.plugin
    if pack in INLINE_APPROVAL_PACKS:
        if client.viewer is not None:
            raise BackendRefused("plugin_not_allowed", "dispatch", "owner_and_bundled_pack_required")
        if record.last_error is not None and not record.present:
            raise BackendRefused(
                record.last_error.code, record.last_error.stage, record.last_error.cause, record.last_error.detail
            )
        return {
            "pack": pack,
            "enabled": record.enabled,
            "status": "active" if record.enabled else "approval_required",
            "digest": record.identity.revision,
        }
    if pack in PUBLIC_PACKS:
        if client.viewer is not None:
            raise BackendRefused("plugin_not_allowed", "dispatch", "owner_and_bundled_pack_required")
        if (
            record.last_error is not None
            and record.eligibility is plugin_registry.EligibilityState.UNVERIFIED
            and record.last_error.code.startswith("preference_")
        ):
            raise BackendRefused(record.last_error.code, record.last_error.stage, record.last_error.cause)
        if not record.enabled:
            if record.readiness is plugin_registry.ReadinessState.AWAITING_APPROVAL and record.refusal_reason == "approval_required":
                return {"pack": pack, "enabled": False, "status": "approval_required"}
            return {"pack": pack, "enabled": False}
        if record.activation_preference is plugin_registry.ActivationPreference.DEFAULT_ON:
            payload = {
                "pack": pack,
                "enabled": True,
                "activation": "default_on",
                "status": "active" if record.ready else "awaiting_environment",
            }
            if record.ready and record.identity.revision:
                payload["environment"] = record.identity.revision
            if "seal_error" in record.owner_metadata:
                payload["error"] = dict(record.owner_metadata["seal_error"])
            return payload
        shown = {
            "pack": pack,
            "enabled": record.ready,
            "status": "active" if record.ready else "awaiting_environment",
        }
        missing = None if record.ready else builder_missing()
        return shown if missing is None else shown | {"error": missing.payload()}
    return {"pack": pack, **record.to_dict(agent_facing=ctx.is_agent_facing)}


def _registry_query(client, workspace, plugin_action, pack, *, origin=None, edition_scope=None, experimental=None, limit=50):
    from . import plugin_registry

    ctx = plugin_registry.RegistryContext(workspace=workspace, client=client)
    try:
        if plugin_action == "list":
            return plugin_registry.list_plugins(
                ctx,
                origin=plugin_registry.PluginOrigin(origin) if origin else None,
                edition_scope=plugin_registry.EditionScope(edition_scope) if edition_scope else None,
                experimental=experimental,
            ).to_dict()
        if plugin_action == "inspect":
            return plugin_registry.inspect_plugin(ctx, pack).to_dict()
        if plugin_action == "permissions":
            return plugin_registry.plugin_permissions(ctx, pack).to_dict()
        if plugin_action == "activity":
            return plugin_registry.plugin_activity(ctx, pack, limit=limit).to_dict()
    except (plugin_registry.PluginRegistryError, ValueError) as error:
        if isinstance(error, plugin_registry.PluginRegistryError):
            raise BackendRefused(error.code, error.stage, error.cause, error.detail) from error
        raise BackendRefused("plugin_request_invalid", "registry", str(error)) from error
    raise BackendRefused("plugin_request_invalid", "registry", str(plugin_action))


def run(
    client,
    workspace,
    *,
    plugin_action,
    pack=None,
    verb=None,
    arguments="{}",
    effect=None,
    request_effect=False,
    broker=None,
    runtime_action=None,
    endpoint=None,
    credential_file=None,
    research_operation=None,
    research_run_id=None,
    task_dir=None,
    origin=None,
    edition_scope=None,
    experimental=None,
    limit=50,
    digest=None,
):
    if plugin_action in ("install", "remove", "enable", "disable", "undo"):
        from .plugin_package_cli import change_package, is_package
        from .plugins_ui.models import PluginMutationAction

        if plugin_action == "install":
            return change_package(client, workspace, PluginMutationAction.INSTALL_LOCAL, pack, digest=digest)
        if plugin_action == "remove" or is_package(Path(workspace), pack):
            return change_package(client, workspace, PluginMutationAction(plugin_action), pack, digest=digest)
    if pack == "local-index" and plugin_action in ("enable", "disable"):
        setup = "index-preview" if plugin_action == "enable" else "index-disable"
        raise BackendRefused(
            "local_index_own_command", plugin_action, "grant_names_one_file",
            detail="Local Index reads one file of this project and has its own command",
            next_action=session_command(client, workspace, "side-angel", setup),
        )
    if plugin_action in ("list", "inspect", "permissions", "activity"):
        return _registry_query(
            client,
            workspace,
            plugin_action,
            pack,
            origin=origin,
            edition_scope=edition_scope,
            experimental=experimental,
            limit=limit,
        )
    if plugin_action == "runtime":
        return run_runtime(
            client,
            workspace,
            runtime_action=runtime_action,
            pack=pack,
            endpoint=endpoint,
            credential_file=credential_file,
            effect=effect,
        )
    if plugin_action == "status":
        if pack in PUBLIC_PACKS or pack in INLINE_APPROVAL_PACKS:
            if client.viewer is not None:
                raise BackendRefused(
                    "plugin_not_allowed", "dispatch", "owner_and_bundled_pack_required"
                )
            client.send("start")
        return _status_from_registry(client, workspace, pack)
    if pack in INLINE_APPROVAL_PACKS and client.viewer is None:
        return _inline_pack_action(client, pack, plugin_action, verb=verb, arguments=arguments)
    if pack in tuple(HostedPack) and client.viewer is None:
        raise action_refusal(HostedPack(pack), verb or plugin_action)
    if pack not in PUBLIC_PACKS or client.viewer is not None:
        raise _not_allowed(client, workspace, plugin_action, pack)
    client.send("start")
    scan = _scan_setting_events(client, pack)
    committed = scan[0]
    previous = _setting(client, pack, committed[-1]) if committed else None
    setting = json.loads(previous["content"]) if previous else {}
    try:
        pref_dir = preference_state_dir_for(client.state)
        enabled = resolve_pack_activation(
            pack,
            default_manifest_activation(pack),
            state_dir=pref_dir,
            committed_enabled=setting.get("enabled") if previous else None,
        )
    except SideAgentsPreferenceError as error:
        raise BackendRefused(error.code, "activate", error.detail) from error
    root, envs_root = plugins_root(), plugin_envs_root()
    if plugin_action == "stage-harbor":
        if not enabled:
            raise BackendRefused("plugin_disabled", "stage-harbor", "approved_enable_required")
        from synth_code_plugins.hillclimb.backend.synth_hillclimb_harbor import (
            HarborBindingError,
            stage_harbor_workspace,
        )

        state = _state_directory(root, _scope(client, workspace, pack))
        try:
            target = stage_harbor_workspace(task_dir.absolute(), state)
        except HarborBindingError as error:
            raise BackendRefused(error.code, "stage-harbor", str(error)) from error
        return {"kind": "harbor", "workspace": target}
    if plugin_action == "status":
        if not enabled:
            return {"pack": pack, "enabled": False}
        if previous is None:
            return _default_on_status(client.state, pack, envs_root)[1]
        backend = bundled_backend(pack)
        if setting.get("digest") != backend.digest:
            return {"pack": pack, "enabled": False, "status": "approval_required"}
        ready = verified_environment(backend, envs_root)
        return {
            "pack": pack,
            "enabled": ready,
            "status": "active" if ready else "awaiting_environment",
        }
    if plugin_action == "undo":
        return _undo(client, pack, previous)
    name = f"synth-plugin-{pack}.json"
    if plugin_action == "disable":
        if not enabled:
            return {"pack": pack, "enabled": False}
        return _propose(client, name, {"pack": pack, "enabled": False}, previous)
    default_backend = None
    if previous is None and enabled:
        default_backend, _ = _default_on_status(client.state, pack, envs_root)
    backend = default_backend if default_backend is not None else bundled_backend(pack)
    new_setting = {"pack": pack, "enabled": True, "digest": backend.digest}
    if setting != new_setting and default_backend is None:
        if plugin_action == "enable":
            resumed = _resume_pending_enable(
                client, pack, name, backend, new_setting, previous, envs_root, scan
            )
            if resumed is not None:
                return resumed
            return _propose(client, name, new_setting, previous)
        raise BackendRefused("plugin_disabled", "dispatch", "approved_enable_required")
    if plugin_action == "enable":
        if default_backend is not None:
            return {
                "pack": pack,
                "enabled": True,
                "activation": "default_on",
                "environment": backend.digest,
            }
        ensure_environment(backend, envs_root)
        return {"pack": pack, "enabled": True, "environment": backend.digest}
    env = envs_root / backend.digest
    if not verified_environment(backend, envs_root):
        if _being_installed(backend, envs_root):
            raise BackendRefused("plugin_installing", "dispatch", "environment_installing",
                                 next_action=f"Installing {pack}. Call it again when that is done.")
        raise BackendRefused("plugin_backend_absent", "dispatch", "environment_missing")
    declared = (
        next((v for v in backend.manifest.tool.verbs if v.id == verb), None)
        if backend.manifest.tool
        else None
    )
    if declared is None:
        raise BackendRefused("plugin_verb_denied", "dispatch", "undeclared_verb")
    try:
        if len(arguments.encode()) > 65536:
            raise ValueError
        values = json.loads(arguments)
        if not isinstance(values, dict):
            raise TypeError
    except (ValueError, TypeError, RecursionError) as error:
        raise BackendRefused(
            "plugin_request_invalid", "decode", "arguments_object"
        ) from error
    from synth_code_plugins._sdk.contracts import ContractError
    from synth_code_plugins._sdk.public_adapter import _invoke
    from synth_code_plugins._sdk.schemas import SchemaCatalog

    description = _invoke(pack, "describe", {})
    try:
        schemas = SchemaCatalog(pack, description["schemas"])
        if verb == "status":
            if not status_arguments_valid(values):
                raise ValueError("source")
        else:
            schemas.encode(declared.input_schema_ref, verb, values, 65536)
    except (ContractError, TypeError, KeyError, ValueError) as error:
        raise BackendRefused(
            "plugin_request_invalid", "validate", "declared_schema"
        ) from error
    scope = _scope(client, workspace, pack)
    state = _state_directory(root, scope)
    request = {
        "version": 1,
        "pack": pack,
        "verb": verb,
        "arguments": values,
        "context": {"state_dir": str(state), "effect_id": None},
    }

    receipt_path = None
    launch_fence = None
    already_claimed = False
    scoped_grant = None
    docker = None
    build_lane = None
    ar_admission = None
    temper_access = {}
    read_only = declared.approval is ApprovalTier.READ
    privileged = not read_only or request_effect or effect is not None
    if not privileged:
        if verb == "status" and pack != "glyph":
            from synth_code_plugins._sdk.public_adapter import load_public

            if set(values) != {"source"} or not isinstance(values["source"], str):
                raise BackendRefused(
                    "plugin_request_invalid", "dispatch", "registered_source_required"
                )
            projected = load_public(pack)
            if projected is None:
                raise BackendRefused(
                    "plugin_disabled", "dispatch", "approved_enable_required"
                )
            try:
                return projected.manage(client, "status", values["source"]).result
            except (ValueError, Rejected) as error:
                raise BackendRefused(
                    "plugin_source_invalid", "status", "registered_source_required"
                ) from error
        if (pack, verb) == ("hillclimb", "follow"):
            from . import hillclimb_ar_worker

            try:
                supervision = hillclimb_ar_worker.worker_directory(root, scope, values["run_id"])
            except ValueError as error:
                raise BackendRefused(
                    "hillclimb_run_id_invalid", "follow", "canonical_run_uuid_required"
                ) from error
            if supervision.is_dir():
                result = hillclimb_ar_worker.status(supervision, state, values["run_id"])
                validate_output(schemas, declared, verb, result)
                return result
    else:
        intent = {
            "pack": pack,
            "environment": backend.digest,
            "verb": verb,
            "arguments": values,
            "scope": scope,
            "approval": declared.approval.value,
            "permissions": sorted(p.value for p in backend.manifest.permissions),
        }
        if effect is None:
            return _propose(
                client,
                "synth-pack-call-" + uuid4().hex + ".json",
                intent,
                prefix="pack-call-",
                fresh_name=True,
            )
        if research_operation is None:
            _verify_owner_effect(
                client, effect, intent, prefix="pack-call-", name_prefix="synth-pack-call-"
            )
        else:
            from .research_actions import verify_dispatch

            approved, _ = verify_dispatch(client, effect, research_operation)
            expected = {key: value for key, value in intent.items() if key not in ("environment", "permissions")}
            # The native proposal validates its optional source receipt before owner approval.
            # Only the signed envelope carries that receipt; it is never a backend argument.
            if "review" in approved:
                expected["review"] = approved["review"]
            if research_run_id is None or (pack, verb) != ("hillclimb", "launch") or approved != expected:
                raise BackendRefused("plugin_approval_invalid", "dispatch", "exact_research_intent")
            request["context"]["reserved_run_id"] = research_run_id
            # GEPA must still have the activation the owner saw. Reserve its
            # effect exclusively after dry-run checks and before minting.
            if values["algorithm"] == "gepa":
                from synth_code_plugins.hillclimb.approval import LaunchFence

                if not committed:
                    raise BackendRefused("plugin_disabled", "launch", "explicit_activation_required")
                launch_fence = LaunchFence(effect, research_operation, committed[-1], backend.digest,
                                           tuple(intent["permissions"]), approved)
                launch_fence.check(client, envs_root)
            # A retry of an already-claimed effect mints nothing.
            if not (root / "claims" / scope / effect).exists():
                ar = values["algorithm"] in _AR_ALGORITHMS
                if values["algorithm"] == "ar-swarm":
                    doc = launch_preflight(state, values)
                    raw_target = (doc.get("affordances") or {}).get("target") if isinstance(doc.get("affordances"), dict) else None
                    raw_ws = raw_target.get("workspace") if isinstance(raw_target, dict) else None
                    if not (isinstance(raw_ws, str) and _STAGED_HARBOR_WORKSPACE.fullmatch(raw_ws)):
                        target_path, temper_timeout = temper_launch_access(state, workspace, values)
                        temper_access = {"read_paths": (target_path,), "timeout": temper_timeout}
                if not ar:
                    build_lane = launch_build_lane(
                        pack, verb, effect, research_operation, backend.manifest.permissions
                    )
                checked = {**request, "context": {**request["context"], "preflight": True}}
                checked["context"]["effect_id"] = effect

                def preflight():
                    nonlocal ar_admission
                    result = invoke_backend(
                        env / "bin/python", (env / "bin/python").resolve().parent.parent,
                        backend.module, state, backend.manifest.permissions, checked,
                        timeout=LIMITS.hillclimb_preflight_seconds,
                        read_paths=temper_access.get("read_paths", ()),
                    )
                    if ar:
                        if values["algorithm"] == "ar-swarm" and result == {"preflight": "passed"}:
                            if not temper_access:
                                target_path, temper_timeout = temper_launch_access(state, workspace, values)
                                temper_access.update({"read_paths": (target_path,), "timeout": temper_timeout})
                        else:
                            from .hillclimb_ar_worker import require_admission

                            ar_admission = require_admission(result.get("ar_admission"), research_run_id)
                    return result

                def check_ar_image(access):
                    if ar_admission is None:
                        return
                    from .docker_access import require_image

                    require_image(access, ar_admission["image_tag"], ar_admission["image_digest"])

                def reserve_gepa():
                    nonlocal already_claimed
                    if launch_fence is not None:
                        launch_fence.check(client, envs_root)
                        launch_fence.claim(root / "claims" / scope)
                        already_claimed = True

                scoped_grant, docker = prepare_launch(
                    pack, verb, effect, research_operation, values, state,
                    backend.manifest.permissions, hillclimb_preflight=preflight,
                    inspect_image=check_ar_image if ar else None,
                    **({"before_mint": reserve_gepa} if launch_fence is not None else {}),
                )
        if not read_only:
            request["context"]["effect_id"] = effect
        # Claim outside the worker's writable state. An interrupted dispatch is
        # deliberately in doubt; repeating a paid or mutating call is unsafe.
        claims = root / "claims" / scope
        claims.mkdir(mode=0o700, parents=True, exist_ok=True)
        receipt_path = claims / (effect + ".json")
        try:
            if not already_claimed:
                (claims / effect).touch(mode=0o600, exist_ok=False)
        except FileExistsError as error:
            if receipt_path.is_file():
                return json.loads(receipt_path.read_text())
            # A runtime op's custody lives in the broker ledger, which can prove a
            # receipt (Idempotency-Key / GET) or refuses runtime_effect_in_doubt
            # with no new mutating send. Everything else stays in doubt here.
            if (pack, verb) not in runtime_ops.OPS_BY_VERB:
                raise BackendRefused(
                    "plugin_call_in_doubt", "dispatch", "effect_already_claimed"
                ) from error
    def invoke(phase=None, operation_result=None):
        if launch_fence is not None:
            launch_fence.check(client, envs_root)
        return invoke_backend(
            env / "bin/python",
            (env / "bin/python").resolve().parent.parent,
            backend.module,
            state,
            backend.manifest.permissions if privileged else (),
            request,
            writable_state=not read_only,
            phase=phase,
            operation_result=operation_result,
            scoped_grant=scoped_grant,
            docker=docker,
            build_lane=build_lane,
            **(
                temper_access
                if temper_access
                else (
                    {"timeout": LIMITS.hillclimb_daemon_spawn_seconds}
                    if spawns_hillclimb_daemon(pack, verb)
                    else {}
                )
            ),
        )

    try:
        if (pack, verb) in runtime_ops.OPS_BY_VERB:
            result = dispatch_runtime(
                invoke,
                broker or _runtime_broker(_runtime_registry()),
                scope=scope,
                pack=pack,
                pack_digest=backend.digest,
                verb=verb,
                # Verified above against the committed owner intent; None when unapproved.
                owner_effect=effect if privileged and not read_only else None,
                approved_arguments=values,
            )
        elif ar_admission is not None:
            from . import hillclimb_ar_worker

            request["context"]["foreground"] = True
            result = hillclimb_ar_worker.launch(
                root, scope, state, backend.digest, request, ar_admission,
                scoped_grant=scoped_grant, docker=docker, envs_root=envs_root,
            )
        else:
            result = invoke()
        validate_output(schemas, declared, verb, result)
    except BackendRefused as error:
        settled = launch_refusal(error, research_operation, state, research_run_id)
        if settled is not error:
            raise settled from error
        raise
    if receipt_path is not None:
        staging = receipt_path.with_suffix(".partial")
        staging.unlink(missing_ok=True)  # left by an interrupted earlier attempt
        with staging.open("x") as saved:
            saved.write(_encoded(result))
            saved.flush()
            os.fsync(saved.fileno())
        staging.replace(receipt_path)
    return result
