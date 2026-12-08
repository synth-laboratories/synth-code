"""Operator-facing activation and execution of first-party pack backends."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import tomllib
from pathlib import Path
from uuid import uuid4

from synth_code_plugins._sdk import runtime_ops
from synth_code_plugins._sdk.backend_environment import (
    PUBLIC_PACKS,
    bundled_backend,
    ensure_environment,
    verified_environment,
)
from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend
from synth_code_plugins._sdk.contracts import ApprovalTier, Permission

from .client import Rejected
from .history import events
from .limits import LIMITS

_RUNTIME_PACKS = ("containers", "harbor")
_EFFECT_HEX = 32


# These worker refusals are emitted before the Hillclimb CLI can accept a launch.
_HILLCLIMB_PRELAUNCH_REFUSALS = frozenset({
    "hillclimb_absent", "hillclimb_algorithm_unshipped", "hillclimb_approval_required",
    "hillclimb_budget_required", "hillclimb_context_invalid", "hillclimb_effect_conflict",
    "hillclimb_effect_state_unavailable", "hillclimb_optimizer_mismatch",
    "hillclimb_request_changed", "hillclimb_request_invalid", "hillclimb_request_scope",
    "hillclimb_scope_path_too_long", "hillclimb_too_old",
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


# Hillclimb's refusal when its detached daemon could not start (exit 75).
_DAEMON_UNAVAILABLE = "operation_unavailable"
# What Hillclimb's CLI writes into the run directory before it spawns the daemon.
_CAMPAIGN_FILE = "campaign.json"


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
    """True when a launch's ``operation_unavailable`` provably precedes any rollout or spend.

    The daemon (Hillclimb 0.2.1, ``hillclimb-daemon`` ``acquire_lock``/``listen``) holds an
    ``flock`` on ``state/sockets/<run>.lock`` and serves ``<run>.sock`` while it lives, and
    writes run state next to the CLI's ``campaign.json``. With no socket, the lock free and
    nothing but ``campaign.json`` in the run directory, no daemon ran the run, so the
    launch settles as refused. Any other shape stays in doubt.
    """
    if (
        error.code != "plugin_backend_refused"
        or error.cause != _DAEMON_UNAVAILABLE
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


def prepare_launch(pack, verb, effect, research_operation, values, state, permissions, *,
                   hillclimb_preflight, resolve=None, issue=None):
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
        except BackendRefused as refused:
            raise BackendRefused(
                "hillclimb_preflight_refused", "preflight", refused.cause, refused.detail
            ) from refused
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
    for action in ("register", "show", "revoke"):
        command = runtime_actions.add_parser(action)
        command.add_argument("pack", choices=_RUNTIME_PACKS)
        if action == "register":
            command.add_argument("--endpoint", required=True)
            # The credential is read from a 0600 file by the registry; never argv.
            command.add_argument("--credential-file")
            command.add_argument("--effect")
    for action in ("enable", "disable", "undo", "status", "call"):
        command = actions.add_parser(action)
        command.add_argument("pack", choices=PUBLIC_PACKS)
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


_SETTING_PREFIX = "pack-setting-"
# An undo's effect id carries this marker, so the next undo steps further back instead of
# toggling the undo itself (SYN-6451).
_UNDO_PREFIX = _SETTING_PREFIX + "undo-"


_DIGEST_HEX = re.compile(r"[0-9a-f]{64}")


def _committed(client, pack):
    """Effect ids of authorized succeeded setting changes for PACK, in journal order."""
    # The marker file is only the native effect destination. Authority comes
    # from the committed proposal and its successful delivery in this run.
    name = f"synth-plugin-{pack}.json"
    owner_proposals = set()
    core_proposals = {}
    approved_core = set()
    committed = []
    for row in events(client):
        payload = row["payload"]
        effect = payload.get("effect")
        if not isinstance(effect, str) or not effect.startswith(_SETTING_PREFIX):
            continue
        if row["kind"] == "effect.proposed" and payload.get("target") == name:
            actor = row.get("actor_ref")
            if actor == {"kind": "owner"}:
                owner_proposals.add(effect)
            elif (
                actor == {"kind": "agent", "id": "core"}
                and payload.get("action") == "enable_pack"
                and isinstance(payload.get("digest"), str)
            ):
                core_proposals[effect] = payload["digest"]
        elif (
            row["kind"] == "effect.approved"
            and effect in core_proposals
            and row.get("actor_ref") == {"kind": "owner"}
            and payload.get("digest") == core_proposals[effect]
        ):
            approved_core.add(effect)
        elif (
            row["kind"] == "effect.succeeded"
            or (row["kind"] == "effect.reconciled" and payload.get("result") == "succeeded")
        ) and (effect in owner_proposals or effect in approved_core):
            committed.append(effect)
    return committed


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


def _propose(client, name, content, previous=None, prefix=_SETTING_PREFIX, *, fresh_name=False):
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
    """``plugins runtime register|show|revoke``: owner-only; never echoes credentials."""
    if pack not in _RUNTIME_PACKS or client.viewer is not None:
        raise BackendRefused(
            "plugin_not_allowed", "runtime", "owner_and_runtime_pack_required"
        )
    client.send("start")
    registry = registry or _runtime_registry()
    digest = bundled_backend(pack).digest
    scope = _scope(client, workspace, pack)
    if runtime_action == "show":
        return registry.show(scope, pack, digest)
    if runtime_action == "revoke":
        return registry.revoke(scope, pack, digest)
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


def run(
    client,
    workspace,
    *,
    plugin_action,
    pack,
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
):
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
    if pack not in PUBLIC_PACKS or client.viewer is not None:
        raise BackendRefused(
            "plugin_not_allowed", "dispatch", "owner_and_bundled_pack_required"
        )
    client.send("start")
    previous = _latest(client, pack)
    setting = json.loads(previous["content"]) if previous else {}
    enabled = setting.get("enabled", False)
    root = Path.home() / ".synth-code" / "plugins"
    if plugin_action == "status":
        if not enabled:
            return {"pack": pack, "enabled": False}
        backend = bundled_backend(pack)
        if setting.get("digest") != backend.digest:
            return {"pack": pack, "enabled": False, "status": "approval_required"}
        ready = verified_environment(backend, root / "envs")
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
    backend = bundled_backend(pack)
    new_setting = {"pack": pack, "enabled": True, "digest": backend.digest}
    if setting != new_setting:
        if plugin_action == "enable":
            return _propose(client, name, new_setting, previous)
        raise BackendRefused("plugin_disabled", "dispatch", "approved_enable_required")
    if plugin_action == "enable":
        ensure_environment(backend, root / "envs")
        return {"pack": pack, "enabled": True, "environment": backend.digest}
    env = root / "envs" / backend.digest
    if not verified_environment(backend, root / "envs"):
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
    scoped_grant = None
    docker = None
    build_lane = None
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
            if research_run_id is None or (pack, verb) != ("hillclimb", "launch") or approved != {
                key: value for key, value in intent.items() if key not in ("environment", "permissions")
            }:
                raise BackendRefused("plugin_approval_invalid", "dispatch", "exact_research_intent")
            request["context"]["reserved_run_id"] = research_run_id
            # Only this approved paid launch gets a credential (a fresh Shoal session
            # capped at the card's cost_usd_max) and Docker. Checks run first and the
            # mint last, all before the claim, so a refusal here is definite and strands
            # no reservation. A retry of an already-claimed effect mints nothing.
            if not (root / "claims" / scope / effect).exists():
                build_lane = launch_build_lane(
                    pack, verb, effect, research_operation, backend.manifest.permissions
                )
                checked = {**request, "context": {**request["context"], "preflight": True}}
                checked["context"]["effect_id"] = effect
                scoped_grant, docker = prepare_launch(
                    pack, verb, effect, research_operation, values, state,
                    backend.manifest.permissions,
                    hillclimb_preflight=lambda: invoke_backend(
                        env / "bin/python", (env / "bin/python").resolve().parent.parent,
                        backend.module, state, backend.manifest.permissions, checked,
                        timeout=LIMITS.hillclimb_preflight_seconds,
                    ),
                )
        if not read_only:
            request["context"]["effect_id"] = effect
        # Claim outside the worker's writable state. An interrupted dispatch is
        # deliberately in doubt; repeating a paid or mutating call is unsafe.
        claims = root / "claims" / scope
        claims.mkdir(mode=0o700, parents=True, exist_ok=True)
        receipt_path = claims / (effect + ".json")
        try:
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
