"""Exchange bounded source observations without passing the runtime client into a worker."""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .backend_process import BackendRefused
from .contracts import Health

_RESEARCH_OPERATION = re.compile(r"[a-f0-9]{64}")


def _is_research_glyph_output(path: Path, state: Path) -> bool:
    """True only for ``<state>/research-effects/<64-hex-op-id>/glyph`` created by ``glyph_mount``."""
    try:
        parts = path.relative_to(state).parts
    except ValueError:
        return False
    return (
        len(parts) == 3
        and parts[0] == "research-effects"
        and _RESEARCH_OPERATION.fullmatch(parts[1]) is not None
        and parts[2] == "glyph"
        and path.is_dir()
    )


class SampleReady(BaseException):
    """Unwind a continuous adapter after it publishes its first changed sample."""


class Sample:
    def __init__(self, request, spec):
        self.identity = request["source"]
        self.spec = spec
        self.snapshot = request["snapshot"]
        self.gateway = self
        self.job_key = None
        self.events = []

    def send(self, operation, *, source):
        if operation != "source.snapshot" or source != self.identity:
            raise ValueError("outside source snapshot grant")
        return self.snapshot

    def bind_job(self, job, identity):
        self.job_key = "job-" + hashlib.sha256(job.encode()).hexdigest()[:32]
        self.events.append(["bind", job, identity])

    def fact(self, identity, payload):
        self.events.append(["fact", identity, payload])

    def health(self, health):
        self.events.append(["health", health.value])

    def update(self, payload):
        self.events.append(["update", payload])
        raise SampleReady()


def source_grant(endpoint, workspace, state, journal):
    address = urlsplit(endpoint or "")
    if address.scheme in {"http", "https"}:
        if (
            address.hostname not in {"127.0.0.1", "localhost", "::1"}
            or address.username
            or address.password
        ):
            raise BackendRefused(
                "plugin_endpoint_denied", "source", "loopback_required"
            )
        return ()
    if address.scheme not in {"", "file"} or address.netloc or not address.path:
        raise BackendRefused(
            "plugin_endpoint_denied", "source", "local_dataset_required"
        )
    path = Path(unquote(address.path)).resolve(strict=True)
    if path == journal and path.is_file():
        return (path,)
    if _is_research_glyph_output(path, state):
        return (path,)
    if (
        path == workspace
        or not path.is_relative_to(workspace)
        or workspace == Path.home()
        or workspace in Path.home().parents
        or path.is_relative_to(state)
        or state.is_relative_to(path)
        or any(part.startswith(".") for part in path.relative_to(workspace).parts)
    ):
        raise BackendRefused("plugin_endpoint_denied", "source", "outside_data_scope")
    return (path,)


def follow_public(
    name, workspace, state, journal, permissions, authorize, source, endpoint
):
    from .contracts import Permission
    from .public_adapter import _invoke

    paths = source_grant(endpoint, workspace, state, journal)
    if not paths and Permission.NETWORK not in permissions:
        raise BackendRefused("plugin_permission_denied", "source", "network")
    endpoint = (
        (paths[0].as_uri() if (endpoint or "").startswith("file:") else str(paths[0]))
        if paths
        else endpoint
    )
    grants = (
        tuple(p for p in permissions if p is Permission.SUBPROCESS)
        if paths
        else (Permission.NETWORK,)
    )
    previous = None
    while True:
        authorize()
        snapshot = source.gateway.send("source.snapshot", source=source.identity)
        args = {
            "source": source.identity,
            "spec": source.spec.id,
            "endpoint": endpoint,
            "snapshot": {"facts": snapshot.get("facts", {})},
        }
        result = _invoke(name, "sample", args, permissions=grants, read_paths=paths)
        authorize()
        rows = result["events"]
        if not isinstance(rows, list) or len(rows) > 16:
            raise BackendRefused(
                "plugin_output_invalid", "source", "source_event_limit"
            )
        for row in rows:
            if not isinstance(row, list) or not row:
                raise BackendRefused("plugin_output_invalid", "source", "source_event")
            match row:
                case ["bind", str(job), dict(identity)]:
                    source.bind_job(job, identity)
                case ["fact", str(key), dict(payload)]:
                    source.fact(key, payload)
                case ["health", str(health)]:
                    source.health(Health(health))
                case ["update", dict(payload)]:
                    if payload != previous:
                        source.update(payload)
                        previous = payload
                case _:
                    raise BackendRefused(
                        "plugin_output_invalid", "source", "undeclared_source_operation"
                    )
        if result["finished"] or (previous or {}).get("status") in {
            "completed",
            "succeeded",
            "failed",
            "stopped",
        }:
            return
        time.sleep(1)
