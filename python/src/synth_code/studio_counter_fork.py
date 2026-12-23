"""Owner-bound paired restore for a live local Containers Counter producer."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version
from os import fsencode
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from uuid import NAMESPACE_URL, uuid4, uuid5

from .client import Client, Rejected
from .limits import LIMITS
from .session_glyph import existing_studio_socket, studio_socket_for, studio_socket_lease
from .view_intent import ControlForkSpec, canonical_json_bytes
from .visuals_registry import validate_panel_id

_SCHEMA = "glyph-counter-restore-v1"
_KIND = "checkpoint.quoted"
_SEMANTICS = "true_environment_snapshot"
_ANCHOR_FIELDS = ("attempt_id", "event_id", "source_id", "state_id", "step")
_MAX_STEPS = LIMITS.studio_counter_policy_steps_max
_CONTROL = {"action": "increment", "termination": "native_done", "steps_max": _MAX_STEPS}
_VARIANT = {"action": "stop", "termination": "native_done", "steps_max": 1}
_EVALUATOR = {"runtime": "synth-containers/counter", "version": "0.5.1", "channel": "terminal_reward"}


def _digest(value):
    return sha256(canonical_json_bytes(value)).hexdigest()


def _anchor(evidence):
    return {name: evidence[name] for name in _ANCHOR_FIELDS}


def _socket_id(panel):
    return "restore-" + sha256(panel.encode()).hexdigest()[:LIMITS.studio_counter_scope_digest_chars]


def _projection(runtime):
    return {"state": runtime.read_state().values, "channels": runtime.observe().channels,
            "trace": runtime.trace(), "target": runtime.target}


def counter_state_id(runtime) -> str:
    return str(uuid5(NAMESPACE_URL, f"{_SCHEMA}:{runtime.read_state().state_id}"))


def _require_producer_state(database: Path, evidence) -> None:
    from synth_glyph.studio.store import query_readonly_sql

    database = database.resolve(strict=True)
    fields = _anchor(evidence)
    row = query_readonly_sql(
        database,
        """SELECT m.attempt_id, m.state_id, m.step_index
           FROM milestones m JOIN states s ON m.state_id = s.state_id
           WHERE m.event_id = ? AND m.is_superseded = 0 AND m.leaks_ground_truth = 0
             AND m.audience = 'optimizer' AND s.restore_semantics = 'exact_snapshot'""",
        (fields["event_id"],),
        max_rows=2,
    ).rows
    if (
        fields["source_id"] != sha256(fsencode(database)).hexdigest()
        or list(row) != [(fields["attempt_id"], fields["state_id"], fields["step"])]
    ):
        raise ValueError("counter_checkpoint_not_bound_to_producer_state")


def _native_quote(client, sequence, quote):
    event = client.event(sequence)
    envelope = event["payload"]
    return (
        event["kind"] == "source.fact" and event["run"] == client.run
        and event["actor_ref"] == {"kind": "plugin", "id": "containers"}
        and envelope["plugin"] == "containers" and envelope["dialect"] == _SCHEMA
        and envelope["kind"] == _KIND and envelope["id"] == _digest(quote)
        and envelope["payload"] == quote
    )


def _call(client, workspace, panel, method, params):
    from synth_glyph.studio.control import uds_call

    _require_owner(client)
    with Client(client.state.resolve(strict=True), client.run) as scoped:
        path = existing_studio_socket(scoped, workspace, _socket_id(panel))
    return uds_call(path, method, params, timeout=LIMITS.studio_counter_socket_timeout_seconds)


def quote(client, workspace, panel, evidence):
    from synth_glyph.studio.control import ControlError

    if evidence["state_id"] is None:
        return None
    try:
        result = _call(client, workspace, panel, "quote", _anchor(evidence))
        if result.get("ok") is not True:
            return None
        detail, sequence = result["quote"], result["seq"]
        if (
            detail["schema"] != _SCHEMA or detail["anchor"] != _anchor(evidence)
            or detail["run_id"] != client.run or detail["panel_id"] != panel
            or detail["restore_semantics"] != _SEMANTICS or detail["max_cost_usd_micros"] != 0
            or detail["estimated_cost_usd_micros"] != 0
            or detail["evaluator_sha256"] != _digest(_EVALUATOR)
            or detail["control_fork"]["control_policy_sha256"] != _digest(_CONTROL)
            or detail["control_fork"]["variant_policy_sha256"] != _digest(_VARIANT)
            or not _native_quote(client, sequence, detail)
        ):
            return None
        ControlForkSpec.from_dict(detail["control_fork"])
        return {"quote": detail, "seq": sequence}
    except (ControlError, KeyError, OSError, ValueError):
        return None


def execute(client, workspace, panel, intent, fact, approval):
    from synth_glyph.studio.control import ControlError

    try:
        result = _call(client, workspace, panel, "execute", {
            "received_seq": fact["seq"], "approval_seq": approval["approval_seq"],
        })
    except ControlError as error:
        raise OSError("restored_pair_reply_unavailable") from error
    detail = intent.payload["fork_quote"]["quote"]
    if result.get("ok") is not True:
        raise ValueError(result.get("error", "restored_pair_refused"))
    receipt = result.get("receipt")
    expected = _ids(detail, intent.idempotency_key)
    if (
        not isinstance(receipt, dict)
        or any(receipt.get(key) != value for key, value in expected.items())
        or receipt.get("quote_sha256") != _digest(detail)
        or receipt.get("observed_cost_usd_micros") != 0
        or receipt.get("restore_semantics") != _SEMANTICS
    ):
        raise OSError("restored_pair_receipt_mismatch")
    for arm in ("control", "variant"):
        result_arm = receipt.get(arm)
        if (
            not isinstance(result_arm, dict)
            or result_arm.get("initial_state") != detail["anchor"]["state_id"]
            or result_arm.get("policy_sha256") != detail["control_fork"][f"{arm}_policy_sha256"]
            or type(result_arm.get("final_count")) is not int
            or type(result_arm.get("reward")) not in (int, float)
        ):
            raise OSError("restored_pair_arm_receipt_mismatch")
    return receipt


def _require_owner(client):
    if client.viewer is not None:
        raise ValueError("counter_restore_owner_required")


def _require_admitted(client, workspace):
    from .plugin_commands import run as plugin_command

    _require_owner(client)
    if Path(client.send("describe")["target"]) != workspace.resolve(strict=True):
        raise ValueError("counter_checkpoint_workspace_mismatch")
    if not plugin_command(client, workspace, plugin_action="status", pack="containers")["enabled"]:
        raise ValueError("counter_producer_requires_approved_containers_environment")


def _ids(quote, key):
    return {f"{arm}_request_id": _digest({"quote": _digest(quote), "intent": key, "arm": arm})
            for arm in ("control", "variant")}


class _CounterProducer:
    def __init__(self, client, panel, evidence, runtime, seed):
        from synth_containers.reference_runtime import CounterRuntime

        if (
            type(runtime) is not CounterRuntime or version("synth-containers") != _EVALUATOR["version"]
            or type(seed) is not int or client.viewer is not None
            or counter_state_id(runtime) != evidence["state_id"]
            or not 0 < runtime.target - runtime.observe().channels["count"] <= _MAX_STEPS
            or runtime.observe().channels["done"]
        ):
            raise ValueError("unsupported_counter_checkpoint")
        self.client = client
        self.runtime = runtime
        self.anchor = _anchor(evidence)
        checkpoint = runtime.checkpoint(
            checkpoint_id="ckpt_" + _digest(self.anchor)[:LIMITS.studio_counter_checkpoint_digest_chars],
        )
        if not checkpoint.true_environment_snapshot or checkpoint.restore_semantics != _SEMANTICS:
            raise ValueError("unsupported_checkpoint_restore_semantics")
        self.checkpoint = checkpoint
        self.snapshot = _projection(runtime)
        policies = ControlForkSpec(_digest(_CONTROL), _digest(_CONTROL), _digest(_VARIANT), seed)
        self.quote = {
            "schema": _SCHEMA, "run_id": client.run, "panel_id": panel, "anchor": self.anchor,
            "checkpoint_id": checkpoint.checkpoint_id, "checkpoint_sha256": _digest(self.snapshot),
            "restore_semantics": _SEMANTICS, "control_fork": asdict(policies),
            "evaluator_sha256": _digest(_EVALUATOR), "max_cost_usd_micros": 0,
            "estimated_cost_usd_micros": 0,
        }
        self.source = "counter-restore-" + _digest(self.anchor)[:LIMITS.studio_counter_scope_digest_chars]
        registration = client.send(
            "source.register", source=self.source, plugin="containers", dialect=_SCHEMA,
            dialect_version=1, schema_ref=_SCHEMA, transport="push", bounds={"max_payload_bytes": 4096},
            streams={}, facts={_KIND: {"type": "object"}},
        )
        self.sequence = client.send(
            "source.fact", source=self.source, dialect=_SCHEMA, dialect_version=1, kind=_KIND,
            id=_digest(self.quote), cause=registration["seq"], payload=self.quote,
        )["seq"]
        self.approved_key = None
        self.results = {}

    def handle(self, request):
        params = request.get("params")
        try:
            if request.get("method") == "quote" and params == self.anchor:
                return {"ok": True, "quote": self.quote, "seq": self.sequence}, False
            if request.get("method") == "execute" and isinstance(params, dict):
                return {"ok": True, "receipt": self.execute(params)}, False
        except (KeyError, Rejected, ValueError):
            return {"ok": False, "error": "restored_pair_authority_refused"}, False
        return {"ok": False, "error": "restored_pair_request_refused"}, False

    def execute(self, params):
        requested = self.client.event(params["received_seq"])
        data = requested["payload"]
        approved = self.client.event(params["approval_seq"])
        approval_digest = sha256(
            f"glyph-view-intent-approval-v1:{data['payload_sha256']}:{requested['seq']}".encode(),
        ).hexdigest()
        decision = approved["payload"]
        if (
            requested["kind"] != "glyph.view_intent.received" or data["action"] != "fork_from_state"
            or data["panel_id"] != self.quote["panel_id"]
            or data["payload"]["fork_quote"] != {"quote": self.quote, "seq": self.sequence}
            or _anchor(data["payload"]) != self.anchor
            or approved["kind"] != "source.fact" or approved["cause"] != requested["seq"]
            or approved["actor_ref"] != {"kind": "owner"}
            or decision["source"] != "native-research" or decision["kind"] != "research.decision.recorded"
            or decision["payload"] != {"id": "glyph-approval-" + approval_digest, "summary": approval_digest}
        ):
            raise ValueError("restored_pair_approval_mismatch")
        key = data["idempotency_key"]
        if self.approved_key is not None and self.approved_key != key:
            raise ValueError("restored_pair_already_approved")
        self.approved_key = key
        ids = _ids(self.quote, key)
        receipt = ids | {"quote_sha256": _digest(self.quote), "restore_semantics": _SEMANTICS,
                         "observed_cost_usd_micros": 0}
        for arm, policy in (("control", _CONTROL), ("variant", _VARIANT)):
            request_id = ids[f"{arm}_request_id"]
            if request_id not in self.results:
                self.results[request_id] = self.arm(policy)
            receipt[arm] = self.results[request_id]
        return receipt

    def arm(self, policy):
        branch = self.runtime.fork(self.checkpoint)
        if _digest(_projection(branch)) != self.quote["checkpoint_sha256"]:
            raise ValueError("restored_checkpoint_digest_mismatch")
        for _ in range(policy["steps_max"]):
            result = branch.step(policy["action"]).channels
            if result["done"]:
                return {"initial_state": self.anchor["state_id"], "reward": result["reward"],
                        "final_count": result["count"], "policy_sha256": _digest(policy)}
        raise ValueError("restored_pair_policy_exhausted")


@contextmanager
def serve_counter_checkpoint(
    client: Client, workspace: Path, panel: str, database: Path, evidence, runtime, *, seed: int,
):
    """Publish a real checkpoint from an owned local producer and hold its private socket."""
    from select import select
    from synth_glyph.studio.control import ControlServer

    _require_admitted(client, workspace)
    _require_producer_state(database, evidence)
    with Client(client.state.resolve(strict=True), client.run) as scoped:
        path = studio_socket_for(scoped, workspace, _socket_id(panel))
    with studio_socket_lease(path), ControlServer(path) as server:
        producer = _CounterProducer(client, panel, evidence, runtime, seed)
        stop = Event()

        def poll():
            while not stop.is_set():
                if select([server.fileno()], [], [], 0.1)[0]:
                    server.poll(producer.handle)

        worker = Thread(target=poll, daemon=True)
        worker.start()
        try:
            yield producer.quote
        finally:
            stop.set()
            worker.join()


def run_counter_producer(client, workspace, source, panel, seed, checkpoint_count, target):
    """Run the maintained local Counter source until the owner stops it."""
    from synth_glyph.kernel import fold

    try:
        from synth_containers.reference_runtime import CounterRuntime
    except ImportError as error:
        raise ValueError("counter_producer_requires_synth_containers_0.5.1") from error
    if version("synth-containers") != _EVALUATOR["version"]:
        raise ValueError("counter_producer_requires_synth_containers_0.5.1")
    if not 0 <= checkpoint_count < target <= _MAX_STEPS:
        raise ValueError("counter_checkpoint_count_out_of_bounds")
    validate_panel_id(panel)
    _require_admitted(client, workspace)
    source = source.absolute()
    source.mkdir(mode=0o700)
    database = source / "records.sqlite"
    runtime = CounterRuntime(target=target)
    runtime.reset(seed=seed)
    for _ in range(checkpoint_count):
        runtime.step("increment")
    state = counter_state_id(runtime)
    run, producer, epoch, request, attempt = (str(uuid4()) for _ in range(5))
    milestone_event = str(uuid4())
    shared = {"schema": "synth.trace-stream-event.v2", "run_id": run, "producer_id": producer,
              "epoch": epoch, "cause": None}
    rows = [
        ("run", run, {"workload": "counter.default"}, "authoritative", str(uuid4())),
        ("request", request, {"operation": "expand"}, "authoritative", str(uuid4())),
        ("attempt", attempt, {"request": request}, "authoritative", str(uuid4())),
        ("state", state, {"restore": "exact_snapshot"}, "authoritative", str(uuid4())),
        ("glyph:milestone", attempt, {
            "attempt_id": attempt, "milestone_name": "counter_checkpoint", "state_id": state,
            "step_index": checkpoint_count, "audience": "optimizer", "leaks_ground_truth": False,
        }, "observational", milestone_event),
    ]
    fold([
        shared | {"event_id": event_id, "seq": sequence, "kind": kind, "subject": subject,
                  "body": body, "delivery": delivery}
        for sequence, (kind, subject, body, delivery, event_id) in enumerate(rows, 1)
    ], database)
    evidence = {
        "attempt_id": attempt, "event_id": milestone_event, "state_id": state,
        "source_id": sha256(fsencode(database.resolve())).hexdigest(), "step": checkpoint_count,
    }
    with serve_counter_checkpoint(client, workspace, panel, database, evidence, runtime, seed=seed) as quoted:
        parent = runtime.step("increment").channels
        print(canonical_json_bytes(
            {"source": str(database), "panel": panel, "quote": quoted, "parent": parent},
        ).decode(), flush=True)
        try:
            Event().wait()
        except KeyboardInterrupt:
            return


def launch_counter_producer(client, workspace, source, panel, seed, checkpoint_count, target):
    from importlib.util import find_spec

    _require_admitted(client, workspace)
    if find_spec("synth_containers") is not None:
        return run_counter_producer(client, workspace, source, panel, seed, checkpoint_count, target)

    from synth_code_plugins._sdk.backend_environment import (
        bundled_backend,
        plugin_envs_root,
        verified_environment,
    )

    backend = bundled_backend("containers")
    envs = plugin_envs_root()
    if not verified_environment(backend, envs):
        raise ValueError("counter_producer_requires_approved_containers_environment")
    interpreter = envs / backend.digest / "bin" / "python"
    bootstrap = (
        "import sys; sys.path.append(sys.argv.pop(1)); "
        "from synth_code.studio_counter_fork import _producer_child; _producer_child()"
    )
    outcome = subprocess.run([
        interpreter, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[1]),
        str(client.state), client.run, str(client.version), str(workspace), str(source), panel,
        str(seed), str(checkpoint_count), str(target),
    ], check=False)
    if outcome.returncode:
        raise ValueError("counter_producer_backend_exited")


def _producer_child():
    state, run, version_number, workspace, source, panel, seed, checkpoint_count, target = sys.argv[1:]
    with Client(Path(state), run, int(version_number)) as client:
        run_counter_producer(client, Path(workspace), Path(source), panel, int(seed), int(checkpoint_count), int(target))
