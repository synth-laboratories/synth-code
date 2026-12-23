"""Run a bounded local Temper DAG through the owner-custodied Jobs surface."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from ..research_jobs import Job, Runner, WorkflowNode, encode, lock
from .actions import ActionKind, ActionSpec
from .dag import DagRunner, NodeExecutionResult
from .dag_spec import (
    DagEdge,
    DagNodeSpec,
    DagResourceLimits,
    DagSpec,
    PortSpec,
    ValueType,
)
from .errors import thaw_json_value

__all__ = ["Authorization", "LocalDag", "LocalGraph", "RetryAuthorization", "parse_graph"]

_SCHEMA = "synth.temper-local-dag.v1"
_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SHA = re.compile(r"[a-f0-9]{64}")
_MAX_GRAPH_BYTES = 8192
_MAX_NODES = 8
_MAX_FILE_BYTES = 65_536
_MAX_OUTPUT_BYTES = 8192
_MAX_TIMEOUT = 60
_LAUNCH_GRACE_SECONDS = 5
_MAX_SNAPSHOT_BYTES = 128 * 1024
_PENDING_STATES = {"dispatch_pending", "running", "stop_requested"}
_CHECK_FAILED = 3


@dataclass(frozen=True, slots=True)
class Authorization:
    """Trusted runtime consent from the owner route, separate from graph provenance."""

    run: str
    workspace: Path
    graph_sha256: str
    allowed_inputs: tuple[str, ...]
    max_total_attempts: int
    max_timeout_seconds: int
    max_input_bytes: int
    max_output_bytes: int


@dataclass(frozen=True, slots=True)
class RetryAuthorization:
    """Owner consent for replacing one failed node's input with one exact revision."""

    run: str
    graph_sha256: str
    node_id: str
    failed_job: str
    failed_receipt_sha256: str
    replacement_input_sha256: str


@dataclass(frozen=True, slots=True)
class _Node:
    node_id: str
    kind: str
    depends_on: tuple[str, ...] = ()
    input: str | None = None
    sha256: str | None = None
    required_columns: tuple[str, ...] = ()
    retry_on: str | None = None


@dataclass(frozen=True, slots=True)
class LocalGraph:
    dag_id: str
    digest: str
    nodes: tuple[_Node, ...]
    content: bytes

    @property
    def inputs(self) -> tuple[str, ...]:
        return tuple(sorted({node.input for node in self.nodes if node.input is not None}))

    @property
    def max_attempts(self) -> int:
        return len(self.nodes) + sum(node.retry_on is not None for node in self.nodes)

    def spec(self) -> DagSpec:
        return DagSpec(
            dag_id=self.dag_id,
            label=self.dag_id,
            nodes=tuple(
                DagNodeSpec(
                    node.node_id,
                    node.node_id,
                    ActionSpec(ActionKind.RUN_JOB, node.kind),
                    depends_on=node.depends_on,
                    inputs=tuple(PortSpec(dep, ValueType.JSON) for dep in node.depends_on),
                    outputs=(PortSpec("result", ValueType.JSON),),
                )
                for node in self.nodes
            ),
            edges=tuple(
                DagEdge(dep, "result", node.node_id, dep)
                for node in self.nodes for dep in node.depends_on
            ),
            resources=DagResourceLimits(
                max_concurrent_nodes=1, max_total_attempts=self.max_attempts,
            ),
        )


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _matches(pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _decode(content: bytes):
    def require_unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Local DAG JSON has duplicate keys")
        return result

    return json.loads(content, object_pairs_hook=require_unique)


def _replace_json(path: Path, payload) -> None:
    """Replace PATH with canonical JSON, readable by its owner only; a reader never sees half of it."""
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    pending: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".temper-", delete=False) as handle:
            pending = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(pending, path)
        pending = None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _input_path(value) -> bool:
    if not isinstance(value, str):
        return False
    parts = PurePosixPath(value).parts
    return (
        1 <= len(parts) <= 5 and "/".join(parts) == value
        and all(_matches(_NAME, part) for part in parts)
    )


def parse_graph(content: bytes) -> LocalGraph:
    if not isinstance(content, bytes) or not 1 <= len(content) <= _MAX_GRAPH_BYTES:
        raise ValueError("Local DAG specification exceeds its byte bound")
    raw = _decode(content)
    if (
        not isinstance(raw, dict) or set(raw) != {"schema", "dag_id", "nodes"}
        or raw["schema"] != _SCHEMA or not _matches(_ID, raw["dag_id"])
        or not isinstance(raw["nodes"], list) or not 1 <= len(raw["nodes"]) <= _MAX_NODES
    ):
        raise ValueError("Invalid local DAG specification")
    nodes = []
    for item in raw["nodes"]:
        if not isinstance(item, dict) or not _matches(_ID, item.get("id")):
            raise ValueError("Local DAG node requires a valid ID")
        kind = item.get("kind")
        if kind == "file_check":
            if set(item) != {"id", "kind", "input", "sha256", "required_columns", "retry_on"}:
                raise ValueError("Unexpected local DAG file check fields")
            columns = item["required_columns"]
            if (
                not _input_path(item["input"])
                or (item["sha256"] is not None and not _matches(_SHA, item["sha256"]))
                or not isinstance(columns, list) or len(columns) > 8
                or not all(_matches(_NAME, column) for column in columns)
                or len(set(columns)) != len(columns)
                or item["retry_on"] not in (None, "missing_file")
                or (item["sha256"] is None and item["retry_on"] != "missing_file")
            ):
                raise ValueError("Invalid local DAG file check")
            nodes.append(_Node(
                item["id"], kind, input=item["input"], sha256=item["sha256"],
                required_columns=tuple(columns), retry_on=item["retry_on"],
            ))
        elif kind == "dependency_summary":
            dependencies = item.get("depends_on")
            if (
                set(item) != {"id", "kind", "depends_on"}
                or not isinstance(dependencies, list) or not 2 <= len(dependencies) < _MAX_NODES
                or not all(_matches(_ID, dep) for dep in dependencies)
                or len(set(dependencies)) != len(dependencies)
            ):
                raise ValueError("Invalid local DAG summary dependencies")
            nodes.append(_Node(item["id"], kind, depends_on=tuple(dependencies)))
        else:
            raise ValueError("Unsupported local DAG node kind")
    graph = LocalGraph(raw["dag_id"], _digest(content), tuple(nodes), content)
    DagRunner(graph.spec(), run_id=graph.dag_id)
    return graph


def _read_input(root: Path, relative: str, limit: int) -> bytes:
    if not _input_path(relative):
        raise ValueError("Invalid local DAG input path")
    parts = PurePosixPath(relative).parts
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory,
        )
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("Local DAG input must be a regular workspace file")
            data = source.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Local DAG input exceeds its byte bound")
            return data
    finally:
        os.close(directory)


def _check_file(workspace, command):
    try:
        data = _read_input(workspace, command["input"], command["max_input_bytes"])
    except FileNotFoundError:
        return {"error": "missing_file"}
    except (OSError, ValueError):
        return {"error": "invalid_input"}
    digest = _digest(data)
    if digest != command["sha256"]:
        return {"error": "revision_mismatch"}
    if columns := command["required_columns"]:
        try:
            rows = csv.reader(io.StringIO(data.decode(), newline=""), strict=True)
            header = next(rows, ())
            missing = sorted(set(columns) - set(header))
            if missing:
                return {"error": "missing_columns", "columns": missing}
            if len(set(header)) != len(header) or any(
                len(row) != len(header) for row in rows
            ):
                return {"error": "invalid_csv"}
        except (UnicodeError, csv.Error):
            return {"error": "invalid_csv"}
    return {"sha256": digest, "bytes": len(data)}


def _run_worker(command):
    if command["kind"] == "file_check":
        return _check_file(Path.cwd(), command)
    if command["kind"] == "dependency_summary":
        return {"inputs": command["inputs"]}
    raise ValueError("Unsupported local DAG worker action")


class LocalDag:
    """One explicit scheduler reconciliation per call in a retained product lifecycle."""

    def __init__(self, workspace, state, run, graph, authorization, *, owner_client):
        self.workspace = Path(workspace).resolve(strict=True)
        self.state = Path(state).resolve(strict=True)
        self.run = run
        if parse_graph(graph.content) != graph:
            raise ValueError("Local DAG differs from its immutable graph bytes")
        self.graph = graph
        self.authorization = authorization
        self.owner = owner_client
        self.spec = graph.spec()
        identity = _digest(encode([run, str(self.workspace), graph.digest]))
        self.scheduler_id = f"local-{identity}"
        self.directory = self.state / "temper-local-dag" / identity
        self.consent = _digest(encode({**asdict(authorization), "workspace": str(self.workspace)}))
        self.nodes = {node.node_id: node for node in graph.nodes}
        self._check_authorization()

    def _check_authorization(self):
        auth = self.authorization
        bounds = (
            (auth.max_total_attempts, self.graph.max_attempts, 2 * _MAX_NODES),
            (auth.max_timeout_seconds, 1, _MAX_TIMEOUT),
            (auth.max_input_bytes, 1, _MAX_FILE_BYTES),
            (auth.max_output_bytes, 1, _MAX_OUTPUT_BYTES),
        )
        if (
            self.owner.viewer is not None or self.owner.run != self.run
            or self.owner.state.resolve() != self.state
            or "job_launch_custody" not in self.owner.capabilities
            or self.state.is_relative_to(self.workspace)
            or auth.run != self.run or auth.workspace.resolve() != self.workspace
            or auth.graph_sha256 != self.graph.digest or auth.allowed_inputs != self.graph.inputs
            or any(type(value) is not int or not low <= value <= high for value, low, high in bounds)
        ):
            raise ValueError("Local DAG execution requires bound owner authorization")

    def snapshot(self):
        path = self.directory / "scheduler.json"
        try:
            with path.open("rb") as stream:
                content = stream.read(_MAX_SNAPSHOT_BYTES + 1)
        except FileNotFoundError:
            runner = DagRunner(self.spec, run_id=self.scheduler_id)
            return {
                "consent": self.consent, "scheduler": runner.snapshot(),
                "active": None, "jobs": [], "retried": {},
            }
        if len(content) > _MAX_SNAPSHOT_BYTES:
            raise ValueError("Local DAG scheduler snapshot exceeds its byte bound")
        durable = _decode(content)
        if (
            durable["consent"] != self.consent
            or durable["scheduler"]["run_id"] != self.scheduler_id
        ):
            raise ValueError("Local DAG snapshot belongs to different runtime consent")
        return durable

    def _persist(self, durable, runner):
        durable["scheduler"] = runner.snapshot()
        _replace_json(self.directory / "scheduler.json", durable)
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _authorize_retry(self, durable, runner, retry):
        node = self.nodes.get(retry.node_id)
        if (
            node is None or node.retry_on is None or retry.run != self.run
            or retry.graph_sha256 != self.graph.digest
            or not _matches(_SHA, retry.replacement_input_sha256)
            or node.sha256 == retry.replacement_input_sha256
        ):
            raise ValueError("Invalid local DAG retry authorization")
        previous = durable["retried"].get(retry.node_id)
        approved = {
            "job": retry.failed_job, "receipt_sha256": retry.failed_receipt_sha256,
            "replacement_sha256": retry.replacement_input_sha256,
        }
        if previous is not None:
            if previous != approved:
                raise ValueError("Local DAG replacement input already authorized")
            return
        if durable["active"] is not None:
            raise ValueError("Local DAG retry must wait for the active attempt to settle")
        receipts = [row for row in durable["jobs"] if row["node_id"] == retry.node_id]
        if len(receipts) != 1:
            raise ValueError("Local DAG retry requires one original failed attempt")
        first = receipts[0]
        if (
            first["attempt"] != 1 or first["job"] != retry.failed_job
            or first["receipt_sha256"] != retry.failed_receipt_sha256
            or first["error"] != node.retry_on
        ):
            raise ValueError("Local DAG retry does not match the original failure")
        current = _read_input(self.workspace, node.input, self.authorization.max_input_bytes)
        if _digest(current) != retry.replacement_input_sha256:
            raise ValueError("Local DAG replacement revision differs from owner authorization")
        runner.retry_node(retry.node_id, timestamp_ms=first["finished_at_ns"] // 1_000_000)
        durable["retried"][retry.node_id] = approved
        self._persist(durable, runner)

    def _command(self, node, durable, runner):
        if node.kind == "file_check":
            retry = durable["retried"].get(node.node_id)
            return {
                "kind": node.kind, "input": node.input, "required_columns": node.required_columns,
                "sha256": retry["replacement_sha256"] if retry else node.sha256,
                "max_input_bytes": self.authorization.max_input_bytes,
            }
        return {
            "kind": node.kind,
            "inputs": {
                dep: thaw_json_value(runner.receipt_for(dep).outputs["result"])
                for dep in node.depends_on
            },
        }

    def _launch(self, durable, runner, node_id):
        attempt = durable["scheduler"]["attempts"][node_id] + 1
        operation = "temper-dag-" + _digest(encode([self.graph.digest, node_id, attempt]))[:48]
        job = Job(self.state, self.run, self.workspace, operation)
        worker = self._command(self.nodes[node_id], durable, runner)
        worker["max_output_bytes"] = self.authorization.max_output_bytes
        argv = (
            sys.executable, "-I", "-m", "synth_code.temper.local_dag", encode(worker).decode(),
        )
        if job.read_request(required=False) is not None or job.read("dispatch") is not None:
            raise ValueError("Local DAG encountered an unowned job operation")
        durable["active"] = {
            "node_id": node_id, "attempt": attempt, "operation": operation,
            "argv_sha256": _digest(encode(argv)), "intent_at_ns": time.time_ns(),
        }
        self._persist(durable, runner)
        job.launch(
            Runner.LOCAL, argv, timeout_seconds=self.authorization.max_timeout_seconds,
            owner_client=self.owner, node=WorkflowNode(node_id, attempt),
        )

    def _existing_job(self, active):
        job = Job(self.state, self.run, self.workspace, active["operation"])
        request = job.read_request(required=False)
        dispatch = job.read("dispatch")
        if (
            request is None or dispatch is None or dispatch.get("launch_custody") is not True
            or request.runner != Runner.LOCAL
            or _digest(encode(request.arguments)) != active["argv_sha256"]
            or dispatch.get("request_sha256") != _digest(encode(asdict(request)))
            or tuple(dispatch.get("argv", ())) != request.arguments
            or request.timeout_seconds != self.authorization.max_timeout_seconds
        ):
            raise ValueError("Local DAG launch custody is in doubt")
        return job

    def _settle(self, durable, runner):
        active = durable["active"]
        job = self._existing_job(active)
        status = job.status()
        if status["state"] in _PENDING_STATES:
            intent_age_ns = time.time_ns() - active["intent_at_ns"]
            deadline_ns = (self.authorization.max_timeout_seconds + _LAUNCH_GRACE_SECONDS) * 10**9
            if status["state"] == "dispatch_pending" and intent_age_ns > deadline_ns:
                raise ValueError("Local DAG launch custody is in doubt")
            return
        result = status["result"]
        started = status["started"]
        if (
            result is None or result.get("job") != job.identity or started is None
            or result["settled_at_ns"] < started["started_at_ns"]
        ):
            raise ValueError("Local DAG job settlement is in doubt")
        output = result.get("output")
        error = "job_failed"
        body = {}
        terminal = (result["state"], result["exit_code"])
        if terminal in (("succeeded", 0), ("failed", _CHECK_FAILED)):
            content = _read_input(job.directory, "output", self.authorization.max_output_bytes)
            if (
                output is None or output["truncated"] or output["bytes"] != len(content)
                or output["sha256"] != _digest(content)
            ):
                raise ValueError("Local DAG job output differs from its terminal receipt")
            body = _decode(content)
            error = body.get("error")
            if (error is not None) != (terminal == ("failed", _CHECK_FAILED)):
                raise ValueError("Local DAG worker output differs from its terminal state")
        node_id = active["node_id"]

        def result_for(node, inputs, attempt):
            if node.node_id != node_id or attempt != active["attempt"]:
                raise ValueError("Local DAG job does not match the ready node")
            if error is not None:
                return NodeExecutionResult(False, error_code=error, retryable=False)
            if node.action.target == "dependency_summary" and body != {"inputs": inputs}:
                raise ValueError("Local DAG summary differs from committed prerequisite receipts")
            return NodeExecutionResult(True, {"result": body})

        emitted = runner.step(
            result_for, timestamp_ms=result["settled_at_ns"] // 1_000_000, max_dispatch=1,
        )
        if len(emitted) != 1:
            raise ValueError("Local DAG job receipt has no ready node")
        durable["jobs"].append({
            **{key: active[key] for key in ("node_id", "attempt", "operation")},
            "job": job.identity, "request_sha256": status["request_sha256"],
            "receipt_sha256": _digest(encode(result)),
            "started_at_ns": started["started_at_ns"], "finished_at_ns": result["settled_at_ns"],
            "output_sha256": output["sha256"] if output is not None else None,
            "job_state": result["state"], "exit_code": result["exit_code"],
            "error": error, "missing_columns": body.get("columns", []),
            "prerequisite_jobs": {
                prior["node_id"]: prior["job"] for prior in durable["jobs"]
                if prior["node_id"] in self.nodes[node_id].depends_on and prior["error"] is None
            },
            "provider_charge_cents": 0,
        })
        durable["active"] = None
        self._persist(durable, runner)

    def retry_candidate(self, node_id: str) -> RetryAuthorization:
        """Read the proposed replacement without recording consent or starting any job."""
        self._check_authorization()
        node = self.nodes.get(node_id)
        durable = self.snapshot()
        if (
            node is None or node.retry_on is None or node_id in durable["retried"]
            or durable["active"] is not None
            or durable["scheduler"]["node_status"][node_id] != "failed"
        ):
            raise ValueError("Local DAG has no candidate replacement for that node")
        first = [row for row in durable["jobs"] if row["node_id"] == node_id]
        if len(first) != 1 or first[0]["attempt"] != 1 or first[0]["error"] != node.retry_on:
            raise ValueError("Local DAG original failure does not authorize replacement")
        revision = _digest(_read_input(self.workspace, node.input, self.authorization.max_input_bytes))
        if revision == node.sha256:
            raise ValueError("Local DAG replacement has the original input revision")
        return RetryAuthorization(
            self.run, self.graph.digest, node_id,
            first[0]["job"], first[0]["receipt_sha256"], revision,
        )

    def cancel_existing(self):
        """Cancel the DAG and request stop only for its exact retained local operation."""
        self._check_authorization()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock(self.directory / "scheduler.lock"):
            durable = self.snapshot()
            runner, _ = DagRunner.recover_from_snapshot(self.spec, durable["scheduler"])
            if runner.status.value not in ("cancelled", "succeeded"):
                runner.cancel(timestamp_ms=time.time_ns() // 1_000_000)
                self._persist(durable, runner)
            if active := durable["active"]:
                job = self._existing_job(active)
                status = job.stop()
                if terminal := status["result"]:
                    durable["cancelled_job"] = {
                        "job": job.identity, "state": terminal["state"],
                        "receipt_sha256": _digest(encode(terminal)),
                    }
                    durable["active"] = None
                    self._persist(durable, runner)
            return durable

    def advance(self, retry: RetryAuthorization | None = None):
        self._check_authorization()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock(self.directory / "scheduler.lock"):
            durable = self.snapshot()
            runner, _ = DagRunner.recover_from_snapshot(self.spec, durable["scheduler"])
            if runner.status.value == "cancelled":
                return durable
            if retry is not None:
                self._authorize_retry(durable, runner, retry)
            if durable["active"] is not None:
                self._settle(durable, runner)
            elif ready := runner.ready_nodes():
                self._launch(durable, runner, ready[0])
            return durable


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Expected one local DAG worker request")
    request = _decode(sys.argv[1].encode())
    result = _run_worker(request)
    output = encode(result) + b"\n"
    if not len(output) <= request["max_output_bytes"] <= _MAX_OUTPUT_BYTES:
        raise SystemExit("Local DAG output exceeds its byte bound")
    sys.stdout.buffer.write(output)
    if "error" in result:
        raise SystemExit(_CHECK_FAILED)
