"""Operator-facing activation and execution of first-party pack backends."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from uuid import uuid4

from synth_code_plugins._sdk.backend_environment import (
    PUBLIC_PACKS,
    bundled_backend,
    ensure_environment,
    verified_environment,
)
from synth_code_plugins._sdk import runtime_ops
from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend
from synth_code_plugins._sdk.contracts import ApprovalTier

from .client import Rejected
from .history import events


_RUNTIME_PACKS = ("containers", "harbor")
_EFFECT_HEX = 32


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


def _latest(client, pack):
    # The marker file is only the native effect destination. Authority comes
    # from the committed proposal and its successful delivery in this run.
    name = f"synth-plugin-{pack}.json"
    proposals = set()
    latest = None
    for row in events(client):
        payload = row["payload"]
        effect = payload.get("effect")
        if not isinstance(effect, str) or not effect.startswith("pack-setting-"):
            continue
        if (
            row["kind"] == "effect.proposed"
            and payload.get("target") == name
            and row.get("actor_ref") == {"kind": "owner"}
        ):
            proposals.add(effect)
        if row["kind"] == "effect.succeeded" and effect in proposals:
            latest = effect
    if latest is None:
        return None
    preview = client.send("preview", effect=latest)
    if preview["phase"] != "succeeded" or preview["name"] != name:
        raise BackendRefused("plugin_approval_invalid", "activate", "effect_mismatch")
    value = json.loads(preview["content"])
    if (
        not isinstance(value, dict)
        or value.get("pack") != pack
        or type(value.get("enabled")) is not bool
    ):
        raise BackendRefused("plugin_approval_invalid", "activate", "invalid_setting")
    return preview


def _propose(client, name, content, previous=None, prefix="pack-setting-"):
    arguments = {
        "effect": prefix + uuid4().hex,
        "name": name,
        "content": _encoded(content),
    }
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
    # Preserve existing custody. Compact allocation fits native Unix socket paths
    # even when the full cryptographic scope key would exceed sockaddr_un.
    previous = root / "state" / scope
    if previous.is_dir():
        return previous
    base = root.parent / "p"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(base / "scopes.sqlite", timeout=5)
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
        if previous is None:
            raise BackendRefused(
                "plugin_undo_unavailable", "activate", "no_previous_setting"
            )
        plugin_action = "disable" if enabled else "enable"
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
    from synth_code_plugins._sdk.public_adapter import _invoke
    from synth_code_plugins._sdk.schemas import SchemaCatalog
    from synth_code_plugins._sdk.contracts import ContractError

    description = _invoke(pack, "describe", {})
    try:
        schemas = SchemaCatalog(pack, description["schemas"])
        if verb == "status":
            if (
                set(values) != {"source"}
                or not isinstance(values["source"], str)
                or not 0 < len(values["source"]) <= 128
            ):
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
            )
        _verify_owner_effect(
            client, effect, intent, prefix="pack-call-", name_prefix="synth-pack-call-"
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
        )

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
    if receipt_path is not None:
        staging = receipt_path.with_suffix(".partial")
        staging.unlink(missing_ok=True)  # left by an interrupted earlier attempt
        with staging.open("x") as saved:
            saved.write(_encoded(result))
            saved.flush()
            os.fsync(saved.fileno())
        staging.replace(receipt_path)
    return result
