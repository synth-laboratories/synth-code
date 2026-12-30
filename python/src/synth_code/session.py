"""Workspace-bound session bootstrap and operator message operations."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

from . import edition
from .client import Client, Rejected
from .labels import refusal_words
from .limits import LIMITS
from .runtime_refusal import RuntimeUnreachable

if TYPE_CHECKING:
    from . import runtimes
    from .advisor_sandbox import Launch


def state_key(workspace: Path) -> str:
    """The name of WORKSPACE's state folder under the state home."""
    return hashlib.sha256(os.fsencode(workspace.resolve(strict=True))).hexdigest()[:16]


def state_for(workspace):
    raw_state_home = (os.environ.get("XDG_STATE_HOME") or "").strip()
    base = Path(raw_state_home).expanduser() if raw_state_home else Path.home() / ".local/state"
    return base / "synth-code" / state_key(workspace)


def daemon_command():
    return [Path(sys.executable).parent / "synth-code-daemon"]


def expected_runtime_sha256(state: Path) -> str:
    """Identity of the runtime ``daemon_command`` launches; a launcher replaces both together."""
    from . import native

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
                "detail": "Another version still runs in this folder",
                "hint": "synth-code runtimes stop --idle",
            },
        )


def check_runtime_identity(state: Path, status: dict, expected: str) -> None:
    actual = status.get("runtimeSha256")
    if actual != expected:
        raise RuntimeIdentityMismatch(state, expected, actual)


class RuntimeHeld(Rejected):
    """The runtime of another version serves this state, and it may not be stopped now."""

    def __init__(self, held: runtimes.HeldBy, state: Path):
        super().__init__(held.value, refusal={
            "code": held.value, "stage": "attach", "retryable": True, "ids": {"state": str(state)},
            "detail": refusal_words(held.value), "hint": "synth-code runtimes",
        })


# The folder in a state directory whose runtime may only start closed off (`advisor_sandbox`).
ADVISOR_SANDBOX = "advisor-sandbox"


def _sandbox_refused(code: str, detail: str) -> Rejected:
    hint = "Stop that runtime, or choose another --state."
    return Rejected(code, refusal={"code": code, "stage": "attach", "detail": detail, "hint": hint})


def _running_outside_the_sandbox() -> Rejected:
    detail = "The runtime on this state started without the sandbox or outlived its gate."
    return _sandbox_refused("advisor_sandbox_runtime_running", detail)


def _admit_spawn(state: Path, sandbox: Launch | None) -> None:
    """A state made for the sandbox never gets an open runtime, not even when its own just exited."""
    if sandbox is None and (state / ADVISOR_SANDBOX).is_dir():
        raise _sandbox_refused("advisor_sandbox_required", "This state only runs with serve-mcp --confined.")


def connect_runtime(client, target, sandbox: Launch | None = None):
    """Reach the pinned workspace daemon without creating or configuring a run.

    With a sandbox the daemon must be one this call starts: one that already runs is not closed.
    """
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
    if sandbox is not None and _writer_held(client.state):
        raise _running_outside_the_sandbox()
    expected_runtime = expected_runtime_sha256(client.state)

    def describe():
        status = client.send("describe")
        if Path(status["target"]).resolve() != target:
            raise ValueError("State belongs to a different workspace")
        check_runtime_identity(client.state, status, expected_runtime)

    def spawn():
        import subprocess

        from .rex_protocol import scrub_osc7577_env

        _admit_spawn(client.state, sandbox)
        with (client.state / "daemon.log").open("ab") as log:
            return subprocess.Popen(
                [*(sandbox.prefix if sandbox else ()), *daemon_command(), client.state, target],
                env=sandbox.environment if sandbox else scrub_osc7577_env(),
                cwd=sandbox.directory if sandbox else None,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )

    def start():
        from . import runtimes

        _await_daemon(spawn, describe, client.state)
        runtimes.record_served_folder(client.state, target)

    try:
        describe()
        if sandbox is not None:
            raise _running_outside_the_sandbox()
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
        # A reset means the runtime exited idle (SYN-6658) as this client connected.
        start()
    except RuntimeIdentityMismatch as other:
        # The version before an update stays for a while after its last client. With nothing to hold it, it gives way.
        if sandbox is not None:
            raise
        from . import runtimes

        client.drop_connection()
        held = runtimes.stop_other_version(client.state)
        if held is runtimes.HeldBy.CLIENT:
            raise
        if held is not None:
            raise RuntimeHeld(held, client.state) from other
        start()
    except Rejected as failed:
        if (failed.fault or {}).get("code") != "command_failed":
            raise
        from . import runtimes

        if not runtimes.stop_if_folder_replaced(client.state, target):
            raise
        client.drop_connection()
        start()


def connect(client, target, profile, *, require_capability=None):
    connect_runtime(client, target)
    if require_capability and require_capability not in client.capabilities:
        raise ValueError("incompatible_runtime")
    client.send("start")
    if client.send("snapshot")["profile"] is None:
        core = None
        if require_capability is None and getattr(client, "run", "").startswith("code-"):
            core = _desktop_core_choice(client, target, profile)
        configure_new_run(client, profile, initial_core=core)


def _desktop_core_choice(client: Client, workspace: Path, profile: dict) -> dict[str, str] | None:
    """Return the same saved choice as the draft picker, scoped to the desktop's own journal."""
    from .companion.recorded_threads import CONVERSATION_RUN
    from .companion.session_save_state import desktop_chatgpt_target

    if not CONVERSATION_RUN.fullmatch(client.run) or client.state != state_for(workspace):
        return None
    provider = profile["core"]
    saved = desktop_chatgpt_target(workspace, provider)
    if saved is None:
        return None
    model, effort = saved
    return {"provider": provider, "model": model, "effort": effort}


def configure_new_run(client, profile, *, initial_core: dict[str, str] | None = None):
    """Commit the starter profile and its saved model overrides together."""
    from .side_agents_preference import saved_side_models_for

    bindings = [
        binding.to_payload()
        for binding in saved_side_models_for(client.state)
        if binding.provider == profile.get("side")
    ]
    initial = {}
    if bindings:
        initial["initial_side_models"] = bindings
    if initial_core:
        initial["initial_core_model"] = initial_core
    return client.send("configure", profile=profile, **initial)


DAEMON_STARTUP_TIMEOUT_SECONDS = LIMITS.daemon_startup_timeout_seconds
DAEMON_CONNECT_RETRY_SECONDS = LIMITS.daemon_connect_retry_seconds


def _writer_held(state):
    """Report whether a live daemon holds this state's writer lock."""
    import fcntl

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


class DaemonStartupFailed(RuntimeError):
    """The daemon exited, or stayed silent, before it accepted a connection."""

    def __init__(self, exit_status: int | None, log: Path) -> None:
        """EXIT_STATUS is None for a daemon that is still running without a socket."""
        super().__init__(f"Daemon startup failed, exit {exit_status}. See {log}")
        self.exit_status = exit_status
        self.log = log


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
                import subprocess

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
    raise DaemonStartupFailed(proc.poll(), state / "daemon.log")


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
RUNTIME_ABSENCE_SECONDS = LIMITS.runtime_absence_seconds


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
    from .side_panel import ADVISOR_AGENT, profile_side_agents

    role = {"agent": "core", "side-agent": "side"}.get(role, role)
    if role in ("side", ADVISOR_AGENT) and not edition.feature_available(edition.Feature.MULTI_AGENT):
        raise edition.EditionUnavailable(edition.Feature.MULTI_AGENT)
    identity = identity or uuid4().hex
    validate_message(text)
    from .core_accounts import require_account

    require_account()
    if role == ADVISOR_AGENT:
        # The advisor a profile configures takes input as `side`; one that is only an agent keeps its name.
        role = profile_side_agents(client.send("owner_view").get("profile") or {}).get(role, role)
    origin = {"cause_seq": cause} if cause is not None else {}
    receipt = client.send(
        "submit_input", id=identity, target=role, parts=[{"type": "text", "text": text}], **origin
    )
    return _await_input_result(client, identity, receipt["seq"])


def _runtime_gone(client: Client, identity: str, seconds: float, error: RuntimeUnreachable) -> Rejected:
    """The refusal for a request whose runtime ended before its turn did."""
    return Rejected(
        f"No runtime for input {identity}",
        refusal={
            "code": error.code.value,
            "stage": "turn",
            "retryable": False,
            "in_doubt": True,
            "ids": {"run": client.run, "input": identity},
            "detail": f"The runtime ended before the turn did, and none started again within {seconds:g} seconds. "
                      "The model may have received the request.",
            "hint": f"{error.hint}, then read how the turn ended with `synth-code trace`",
        },
    )


def _await_input_result(
    client: Client, identity: str, after: int, *, absence_seconds: float = RUNTIME_ABSENCE_SECONDS,
) -> dict:
    receipt = _input_receipt(client, identity)
    if receipt["result"] is not None:
        return receipt["result"]

    # A message that waited out a provider pause is answered by a turn with an id of its own.
    turns = {identity, receipt["input"].get("turn")}
    ready = Event()
    deadline = time.monotonic() + INPUT_COMPLETION_TIMEOUT_SECONDS
    absent_since: float | None = None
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
                if frame["type"] == "disconnected":
                    # The subscription tries again by itself, at least every client_reconnect_backoff_max_seconds.
                    if isinstance(error := frame["error"], RuntimeUnreachable):
                        absent_since = time.monotonic() if absent_since is None else absent_since
                        if time.monotonic() - absent_since >= absence_seconds:
                            raise _runtime_gone(client, identity, absence_seconds, error) from error
                    continue
                absent_since = None
                if frame["type"] != "event":
                    continue
                event = frame["event"]
                if event["kind"] == "input.admitted" and event["payload"]["id"] == identity:
                    turns.add(event["payload"]["turn"])
                completed = event["kind"] == "turn.finished" and event["turn"] in turns
                refused = (
                    event["kind"] in {"input.withdrawn", "input.not_delivered", "input.quarantined"}
                    and event["payload"]["id"] == identity
                )
                if completed or refused:
                    receipt = _input_receipt(client, identity)
                    if receipt["result"] is not None:
                        return receipt["result"]
                    if receipt["input"].get("turn", identity) == event["turn"]:
                        raise ConnectionError(f"Committed input {identity} has no terminal receipt")
            ready.wait(max(0, deadline - time.monotonic()))
    result = _input_result(client, identity)
    if result is not None:
        return result
    raise TimeoutError(
        f"Input {identity} is pending after {INPUT_COMPLETION_TIMEOUT_SECONDS} seconds"
    )


def _input_result(client: Client, identity: str) -> dict | None:
    return _input_receipt(client, identity)["result"]


def _input_receipt(client: Client, identity: str) -> dict:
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
    return receipt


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
    from .provider_runtime_hooks import ProjectContextConfig, ProviderStepRuntimeHooks, session_events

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
    return ProviderStepRuntimeHooks(project_context=config, next_turn=session_events(config))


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
