"""Workspace-bound session bootstrap and operator message operations."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from uuid import uuid4

from . import edition, native
from .client import Client, Rejected
from .limits import LIMITS


def state_for(workspace):
    key = hashlib.sha256(os.fsencode(workspace.resolve(strict=True))).hexdigest()[:16]
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "synth-code" / key


def daemon_command():
    return [Path(sys.executable).parent / "synth-code-daemon"]


def expected_runtime_sha256(state: Path) -> str:
    """Identity of the runtime ``daemon_command`` launches; a launcher replaces both together."""
    return native.installed_runtime().sha256


class RuntimeIdentityMismatch(Rejected):
    """The daemon serving this state runs different native bytes than the installed runtime."""

    def __init__(self, state: Path, expected: str, actual: object):
        super().__init__(
            f"runtime_identity_mismatch: daemon for {state} runs {actual}, installed runtime is "
            f"{expected}; stop it once its work finishes: synth-code runtimes stop --workspace <workspace>",
            refusal={
                "code": "runtime_identity_mismatch",
                "stage": "attach",
                "retryable": False,
                "failed_check": "daemon_runtime_sha256_matches_installed",
                "expected": expected,
                "actual": actual,
                "ids": {"state": str(state)},
            },
        )


def check_runtime_identity(state: Path, status: dict, expected: str) -> None:
    actual = status.get("runtimeSha256")
    if actual != expected:
        raise RuntimeIdentityMismatch(state, expected, actual)


def connect_runtime(client, target):
    """Reach the pinned workspace daemon without creating or configuring a run."""
    target = target.resolve(strict=True)
    state = client.state.resolve()
    if state.is_relative_to(target) or target.is_relative_to(state):
        raise Rejected(
            "overlapping_roots",
            refusal={
                "code": "overlapping_roots",
                "detail": "The workspace and private runtime state must be separate directories.",
                "hint": "Open a project directory with --workspace or choose a separate --state.",
            },
        )
    client.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected_runtime = expected_runtime_sha256(client.state)

    def describe():
        status = client.send("describe")
        if Path(status["target"]).resolve() != target:
            raise ValueError("State belongs to a different workspace")
        check_runtime_identity(client.state, status, expected_runtime)

    def spawn():
        from .rex_protocol import scrub_osc7577_env

        with (client.state / "daemon.log").open("ab") as log:
            return subprocess.Popen(
                [*daemon_command(), client.state, target],
                env=scrub_osc7577_env(),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )

    try:
        describe()
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
        # A reset means the runtime exited idle (SYN-6658) as this client connected.
        _await_daemon(spawn, describe, client.state)


def connect(client, target, profile, *, require_capability=None):
    connect_runtime(client, target)
    if require_capability and require_capability not in client.capabilities:
        raise ValueError("incompatible_runtime")
    client.send("start")
    if client.send("snapshot")["profile"] is None:
        configure_new_run(client, profile)


def configure_new_run(client, profile):
    """Commit the starter profile and its saved model overrides together."""
    from .side_agents_preference import saved_side_models_for

    bindings = [
        binding.to_payload()
        for binding in saved_side_models_for(client.state)
        if binding.provider == profile.get("side")
    ]
    if bindings:
        return client.send("configure", profile=profile, initial_side_models=bindings)
    return client.send("configure", profile=profile)


DAEMON_STARTUP_TIMEOUT_SECONDS = LIMITS.daemon_startup_timeout_seconds
DAEMON_CONNECT_RETRY_SECONDS = LIMITS.daemon_connect_retry_seconds


def _writer_held(state):
    """Report whether a live daemon holds this state's writer lock."""
    try:
        descriptor = os.open(state / "writer.lock", os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def _await_daemon(spawn, describe, state):
    """Spawn a daemon and wait for it to accept connections, or for startup to fail.

    The daemon publishes no readiness signal, so the socket probe is the only
    readiness source. Between probes the wait blocks on the spawned daemon: its
    exit ends the wait at once unless a sibling daemon (spawned by a concurrent
    client) holds the writer lock and is still starting. A sibling that held the
    lock while exiting idle (SYN-6658) releases it without a socket; the daemon is
    then spawned once more.
    """
    deadline = time.monotonic() + DAEMON_STARTUP_TIMEOUT_SECONDS
    proc = spawn()
    respawned = False
    waited_on_sibling = False
    while True:
        try:
            describe()
            return
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            interval = min(DAEMON_CONNECT_RETRY_SECONDS, remaining)
            if proc.poll() is None:
                try:
                    proc.wait(timeout=interval)
                except subprocess.TimeoutExpired:
                    pass
            elif _writer_held(state):
                # No handle on the sibling daemon; its socket is the only signal.
                waited_on_sibling = True
                time.sleep(interval)
            elif waited_on_sibling and not respawned:
                proc = spawn()
                respawned = True
            else:
                break
    raise RuntimeError(
        f"Daemon startup failed, exit {proc.poll()}. See {state / 'daemon.log'}"
    )


_SAVED_ROLE_NAMES = {"horst": "core", "hengis": "side"}


def saved_role(role):
    return _SAVED_ROLE_NAMES.get(role, role)


def saved_profile(config):
    # Cold journal reads preserve the exact bytes of older profile revisions.
    profile = json.loads(config)
    for old, current in _SAVED_ROLE_NAMES.items():
        if old in profile:
            profile.setdefault(current, profile.pop(old))
    return profile


def starter():
    return json.loads(Path(__file__).with_name("starter.json").read_text())


USER_MESSAGE_BYTES_MAX = LIMITS.user_message_bytes_max
INPUT_COMPLETION_TIMEOUT_SECONDS = LIMITS.input_completion_timeout_seconds


def validate_message(text):
    """Apply the runtime's user message size limit before submission."""
    if not text.strip():
        raise ValueError("Empty message")
    size = len(text.encode("utf-8"))
    if size > USER_MESSAGE_BYTES_MAX:
        raise ValueError(f"Message is {size} UTF-8 bytes. Maximum is {USER_MESSAGE_BYTES_MAX}.")


def message(
    client: Client, role: str, text: str, identity: str | None = None, *, cause: int | None = None
) -> dict:
    role = {"agent": "core", "side-agent": "side"}.get(role, role)
    if role == "side" and not edition.feature_available(edition.Feature.MULTI_AGENT):
        raise edition.EditionUnavailable(edition.Feature.MULTI_AGENT)
    identity = identity or uuid4().hex
    validate_message(text)
    origin = {"cause_seq": cause} if cause is not None else {}
    receipt = client.send(
        "submit_input", id=identity, target=role, parts=[{"type": "text", "text": text}], **origin
    )
    return _await_input_result(client, identity, receipt["seq"])


def _await_input_result(client: Client, identity: str, after: int) -> dict:
    result = _input_result(client, identity)
    if result is not None:
        return result

    ready = Event()
    deadline = time.monotonic() + INPUT_COMPLETION_TIMEOUT_SECONDS
    # A side-agent command can share the terminal's Client, which already
    # owns its subscription. A separate socket keeps both subscriptions live.
    with (
        Client(client.state, client.run, client.version) as listener,
        listener.subscribe(after=after, wake=ready.set) as changes,
    ):
        while time.monotonic() < deadline:
            ready.clear()
            for frame in changes.drain():
                if frame["type"] == "refused":
                    raise frame["error"]
                if frame["type"] != "event":
                    continue
                event = frame["event"]
                completed = event["kind"] == "turn.finished" and event["turn"] == identity
                refused = (
                    event["kind"] in {"input.withdrawn", "input.not_delivered", "input.quarantined"}
                    and event["payload"]["id"] == identity
                )
                if completed or refused:
                    result = _input_result(client, identity)
                    if result is None:
                        raise ConnectionError(f"Committed input {identity} has no terminal receipt")
                    return result
            ready.wait(max(0, deadline - time.monotonic()))
    result = _input_result(client, identity)
    if result is not None:
        return result
    raise TimeoutError(
        f"Input {identity} is pending after {INPUT_COMPLETION_TIMEOUT_SECONDS} seconds"
    )


def _input_result(client: Client, identity: str) -> dict | None:
    receipt = client.send("get_input_result", id=identity)
    disposition = receipt["input"]
    if disposition["status"] in {"withdrawn", "not_delivered", "quarantined"}:
        status = disposition["status"]
        raise Rejected(
            f"Input {identity} {status}",
            refusal={
                "code": f"input_{status}",
                "stage": "admission",
                "retryable": False,
                "failed_check": "input_admitted_or_pending",
                "expected": "admitted_or_pending",
                "actual": status,
                "ids": {"run": client.run, "input": identity},
            },
        )
    return receipt["result"]


def edit(client, identity, name, instruction, *, create=False, expected=None, cause=1):
    """Propose a single explicitly selected target from Core's returned file text."""
    if not instruction.strip() or len(instruction.encode()) > 1000:
        raise ValueError("Use an edit instruction of 1–1000 bytes")
    # Bind a retry to the originally admitted file and bytes, including after it changed.
    claim = client.send(
        "edit_request",
        id=identity,
        name=name,
        instruction=instruction,
        create=create,
        expected=expected,
        cause=cause,
    )
    turn = client.send("turn", id=identity, role="core", cause=claim["seq"])
    if not turn.get("messages"):
        return turn
    if turn.get("proposal_error"):
        raise ValueError(turn["proposal_error"])
    proposal = client.send("preview", effect=identity)
    if proposal["digest"] != turn["proposal"]["digest"]:
        raise ValueError("Edit proposal identity changed")
    return {k: proposal[k] for k in ("effect", "name", "content", "digest", "phase")} | {
        "before": claim["before"]
    }


def revise(client, kind, scope, key, expected, text, operation=None, cause=1):
    return client.send(
        "revise",
        edit={
            "kind": kind,
            "scope": scope,
            "id": key,
            "expected": expected,
            "text": text,
            "operation": operation or uuid4().hex,
            "cause": cause,
        },
    )


def latest(client, scope, key):
    rows = client.send("documents", scope=scope, id=key)
    return rows[0] if rows else None


def project_id_for(workspace: Path | str) -> str:
    """Return the canonical project namespace ID for ``workspace``."""
    from .provider_runtime_hooks import workspace_project_id

    return workspace_project_id(workspace)


def resolve_project_model_context(
    *,
    workspace: Path | str | None = None,
    project_id: str | None = None,
    preference_store_path: Path | str | None = None,
    recall_store_path: Path | str | None = None,
    recall_sources: tuple[str, ...] = ("owner", "local"),
    recall_task_tags: tuple[str, ...] = (),
    recall_query: str = "",
    recall_version_tag: str = "",
    recall_policy_hash: str = "default",
    recall_max_bytes: int | None = None,
    recall_max_tokens: int | None = None,
    request: dict | None = None,
):
    """Freshly resolve project preferences and scoped memory recall for a session."""
    from .provider_runtime_hooks import ProjectContextConfig, resolve_project_context

    max_bytes = LIMITS.memory_index_bytes_max if recall_max_bytes is None else recall_max_bytes
    max_tokens = max_bytes // 4 if recall_max_tokens is None else recall_max_tokens
    config = ProjectContextConfig(
        project_id=project_id,
        workspace=None if workspace is None else Path(workspace),
        preference_store_path=None if preference_store_path is None else Path(preference_store_path),
        recall_store_path=None if recall_store_path is None else Path(recall_store_path),
        recall_sources=recall_sources,
        recall_task_tags=recall_task_tags,
        recall_query=recall_query,
        recall_version_tag=recall_version_tag,
        recall_policy_hash=recall_policy_hash,
        recall_max_bytes=max_bytes,
        recall_max_tokens=max_tokens,
    )
    return resolve_project_context(config, request=request or {})


def project_step_hooks(
    *,
    workspace: Path | str | None = None,
    project_id: str | None = None,
    preference_store_path: Path | str | None = None,
    recall_store_path: Path | str | None = None,
    recall_sources: tuple[str, ...] = ("owner", "local"),
    recall_task_tags: tuple[str, ...] = (),
    recall_query: str = "",
    recall_version_tag: str = "",
    recall_policy_hash: str = "default",
    recall_max_bytes: int | None = None,
    recall_max_tokens: int | None = None,
):
    """Create fresh per-session runtime hooks bound to one project's preferences and recall."""
    from .provider_runtime_hooks import ProjectContextConfig, ProviderStepRuntimeHooks

    max_bytes = LIMITS.memory_index_bytes_max if recall_max_bytes is None else recall_max_bytes
    max_tokens = max_bytes // 4 if recall_max_tokens is None else recall_max_tokens
    config = ProjectContextConfig(
        project_id=project_id,
        workspace=None if workspace is None else Path(workspace),
        preference_store_path=None if preference_store_path is None else Path(preference_store_path),
        recall_store_path=None if recall_store_path is None else Path(recall_store_path),
        recall_sources=recall_sources,
        recall_task_tags=recall_task_tags,
        recall_query=recall_query,
        recall_version_tag=recall_version_tag,
        recall_policy_hash=recall_policy_hash,
        recall_max_bytes=max_bytes,
        recall_max_tokens=max_tokens,
    )
    return ProviderStepRuntimeHooks(project_context=config)


def revoke_project_recall(
    *,
    workspace: Path | str | None = None,
    project_id: str | None = None,
    recall_store_path: Path | str | None = None,
    entry_ids: tuple[str, ...] = (),
    forget_optional: bool = False,
) -> dict[str, object]:
    """Revoke scoped memory recall for a project and invalidate derived recall caches immediately."""
    from .budgeted_recall import BudgetedRecallStore

    pid = (
        project_id.strip()
        if isinstance(project_id, str) and project_id.strip()
        else (project_id_for(workspace) if workspace is not None else "")
    )
    if not pid or "\x00" in pid:
        raise ValueError("revoke_project_recall requires a non-empty project_id or workspace")
    if recall_store_path is None:
        explicit = os.environ.get("SYNTH_CODE_HOME")
        home = Path(explicit).expanduser() if explicit and explicit.strip() else Path.home() / ".synth-code"
        path = home / "budgeted-recall.json"
    else:
        path = Path(recall_store_path)

    store = BudgetedRecallStore(path)
    revoked_entries: list[str] = []
    for entry_id in entry_ids:
        existing = store.get_entry(entry_id)
        if existing is None or existing.workspace_id != pid:
            continue
        if forget_optional:
            store.forget_optional(entry_id)
        else:
            store.withdraw(entry_id)
        revoked_entries.append(entry_id)
    store.set_workspace_opt_in(pid, False)
    generation = store.bump_grant_generation(pid)
    return {
        "project_id": pid,
        "recall_opt_in": False,
        "grant_generation": generation,
        "revoked_entries": revoked_entries,
        "forgotten_optional": forget_optional,
        "store_path": str(path),
    }
