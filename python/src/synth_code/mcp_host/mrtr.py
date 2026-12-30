"""Stateless MCP Multi-Round-Trip Requests (MRTR) host handler (`2026-07-28`, ADR-001 §4.1, MCP03).

Parses `resultType: "input_required"` responses carrying `requestState`, `operationDigestSha256`,
`revision` (top-level or `inputRequests[0].binding.revision`), optional `spendCapUsdMicros`, and
`inputRequests` (`approval|decision|parameter|confirmation`), interoperates with both list-shaped
and dict-shaped `inputResponses`, and persists durable pending MRTR clarifications in a `0600`
JSON store so reconnecting shows the exact pending decision once and invalidates on plan change.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from . import policy as admin_policy
from .refusal import Code, McpRefusal, Stage, redact
from .registry import Home, ServerDef, ToolClass, Workspace, classify, policy_for

__all__ = (
    "DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS",
    "PENDING_MRTR_FILENAME",
    "MrtrContinuation",
    "MrtrDecision",
    "MrtrHandler",
    "MrtrInputRequest",
    "MrtrPrompt",
    "PendingMrtrRecord",
    "PendingMrtrStore",
    "format_mrtr_text_fallback",
    "normalize_sha256_digest",
)

DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS: Final = 50_000_000  # $50.00 tranche ceiling
PENDING_MRTR_FILENAME: Final = "mrtr_pending.json"
_PENDING_FILE_MODE: Final = 0o600
_MRTR_STORE_LOCK: Final = threading.Lock()
_MAX_REQUEST_STATE_BYTES: Final = 16_384
_MAX_INPUT_REQUESTS: Final = 16
_SHA256_RE: Final = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_ALLOWED_INPUT_KINDS: Final = frozenset({"approval", "decision", "parameter", "confirmation"})
_HUMAN_GATED_KINDS: Final = frozenset({"approval", "decision", "confirmation"})


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _require_non_empty_str(mapping: Mapping[str, Any], key: str, *, stage: Stage) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise McpRefusal(Code.TRANSPORT_FAILED, stage, f"missing or invalid string field {key!r}")
    return val.strip()


def normalize_sha256_digest(raw: str, *, stage: Stage = Stage.RESULT) -> str:
    """Normalize a 64-hex SHA-256 digest (with or without `sha256:` prefix) to `sha256:<hex>`."""
    if not isinstance(raw, str) or not _SHA256_RE.fullmatch(raw.strip()):
        raise McpRefusal(Code.TRANSPORT_FAILED, stage, "MRTR operationDigestSha256 must be a sha256 digest")
    clean = raw.strip()
    return clean if clean.startswith("sha256:") else f"sha256:{clean}"


def _parse_revision_value(raw: object, *, stage: Stage) -> str | None:
    if raw is None:
        return None
    if type(raw) is int:
        if raw < 0:
            raise McpRefusal(Code.TRANSPORT_FAILED, stage, "MRTR revision integer must be non-negative")
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    raise McpRefusal(Code.TRANSPORT_FAILED, stage, "missing or invalid revision field")


@dataclass(frozen=True, slots=True)
class MrtrInputRequest:
    request_id: str
    kind: str  # approval | decision | parameter | confirmation
    prompt: str
    required: bool = True
    schema: dict[str, Any] | None = None
    binding: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class MrtrPrompt:
    server_id: str
    server_identity: str
    tool_name: str
    tool_class: ToolClass
    request_state: str
    operation_digest_sha256: str
    revision: str
    spend_cap_usd_micros: int | None
    input_requests: tuple[MrtrInputRequest, ...]
    response_format: str = "list"  # "list" | "dict"


@dataclass(frozen=True, slots=True)
class MrtrDecision:
    approved: bool
    decided_by_kind: str  # must be "human" for writes/spend/promotion
    responses: Mapping[str, Any] | Sequence[Mapping[str, Any]]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class MrtrContinuation:
    tool_name: str
    request_state: str
    operation_digest_sha256: str
    revision: str
    input_responses: tuple[dict[str, Any], ...]
    response_format: str = "list"  # "list" | "dict"

    def input_responses_as_list(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.input_responses]

    def input_responses_as_dict(self) -> dict[str, Any]:
        return {str(item["id"]): item["value"] for item in self.input_responses}

    def to_wire(self, *, response_format: str | None = None) -> dict[str, Any]:
        fmt = response_format or self.response_format
        if fmt not in ("list", "dict"):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, f"invalid MRTR response_format {fmt!r}")
        wire_responses: Any = self.input_responses_as_dict() if fmt == "dict" else self.input_responses_as_list()
        return {
            "tool": self.tool_name,
            "requestState": self.request_state,
            "operationDigestSha256": self.operation_digest_sha256,
            "revision": self.revision,
            "inputResponses": wire_responses,
        }


@dataclass(frozen=True, slots=True)
class PendingMrtrRecord:
    """Durable pending MRTR clarification keyed by `(operationDigestSha256, revision)`."""

    clarification_id: str
    server_id: str
    server_identity: str
    tool_name: str
    operation_digest_sha256: str
    revision: str
    request_state: str
    spend_cap_usd_micros: int | None
    response_format: str
    input_requests: tuple[dict[str, Any], ...]
    status: str  # pending | applied | denied | invalidated
    created_at_utc: str
    updated_at_utc: str
    invalidation_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "clarification_id": self.clarification_id,
            "server_id": self.server_id,
            "server_identity": self.server_identity,
            "tool_name": self.tool_name,
            "operation_digest_sha256": self.operation_digest_sha256,
            "revision": self.revision,
            "request_state": self.request_state,
            "spend_cap_usd_micros": self.spend_cap_usd_micros,
            "response_format": self.response_format,
            "input_requests": [dict(item) for item in self.input_requests],
            "status": self.status,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "invalidation_reason": self.invalidation_reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PendingMrtrRecord:
        return cls(
            clarification_id=str(raw["clarification_id"]),
            server_id=str(raw["server_id"]),
            server_identity=str(raw["server_identity"]),
            tool_name=str(raw["tool_name"]),
            operation_digest_sha256=str(raw["operation_digest_sha256"]),
            revision=str(raw["revision"]),
            request_state=str(raw["request_state"]),
            spend_cap_usd_micros=raw.get("spend_cap_usd_micros"),
            response_format=str(raw.get("response_format") or "list"),
            input_requests=tuple(dict(item) for item in raw.get("input_requests", []) if isinstance(item, Mapping)),
            status=str(raw["status"]),
            created_at_utc=str(raw["created_at_utc"]),
            updated_at_utc=str(raw["updated_at_utc"]),
            invalidation_reason=raw.get("invalidation_reason"),
        )


class PendingMrtrStore:
    """Durable `0600` JSON store for pending MRTR clarifications keyed by `(operationDigestSha256, revision)`."""

    def __init__(self, home: Home) -> None:
        self.home = home
        self.path: Path = home.state / PENDING_MRTR_FILENAME

    @staticmethod
    def _record_key(server_identity: str, tool_name: str, operation_digest_sha256: str, revision: str) -> str:
        norm = normalize_sha256_digest(operation_digest_sha256, stage=Stage.VALIDATE)
        return f"{server_identity}\n{tool_name}\n{norm}\n{revision}"

    @contextmanager
    def _locked(self) -> Iterator[Path]:
        directory = self.home.private_dir(self.home.state)
        lock_path = directory / f".{PENDING_MRTR_FILENAME}.lock"
        if lock_path.is_symlink():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "refusing symlink pending MRTR lock")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with _MRTR_STORE_LOCK:
            fd = os.open(lock_path, flags, _PENDING_FILE_MODE)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield directory
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    @staticmethod
    def _fsync_dir(directory: Path) -> None:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _read_all(self) -> dict[str, dict[str, Any]]:
        if self.path.is_symlink():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "refusing symlink pending MRTR store")
        if not self.path.exists():
            return {}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, f"pending MRTR store unreadable: {exc}") from None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077) != 0 or info.st_uid != os.getuid():
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "pending MRTR store has unsafe file mode or owner")
            try:
                loaded = json.load(handle)
            except ValueError as exc:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, f"corrupt pending MRTR store: {exc}") from None
        if not isinstance(loaded, dict) or not isinstance(loaded.get("records"), dict):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "corrupt pending MRTR store: malformed root structure")
        records = loaded["records"]
        if loaded.get("schema_version") != "synth.mrtr.pending.v1" or any(
            not isinstance(record, dict)
            or record.get("status") not in ("pending", "denied", "invalidated", "applied")
            or not isinstance(record.get("updated_at_utc"), str)
            for record in records.values()
        ):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "invalid pending MRTR record")
        return records

    def _write_all(self, records: Mapping[str, Mapping[str, Any]], *, directory: Path | None = None) -> None:
        target_dir = directory if directory is not None else self.home.private_dir(self.home.state)
        if self.path.is_symlink():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.GRANT, "refusing to overwrite symlink pending MRTR store")
        # Retain terminal keys across restarts, without keeping prompt contents.
        compact = {
            key: record if record["status"] == "pending" else {
                "status": record["status"], "updated_at_utc": record["updated_at_utc"]
            }
            for key, record in records.items()
        }
        tmp = target_dir / f".{PENDING_MRTR_FILENAME}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, _PENDING_FILE_MODE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"schema_version": "synth.mrtr.pending.v1", "records": compact},
                    handle,
                    ensure_ascii=True,
                    sort_keys=True,
                    indent=2,
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            self._fsync_dir(target_dir)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def record_pending(self, prompt: MrtrPrompt) -> PendingMrtrRecord:
        """Persist a pending clarification idempotently; invalidate prior pending plans for the same tool."""
        with self._locked() as directory:
            records = self._read_all()
            norm_digest = normalize_sha256_digest(prompt.operation_digest_sha256, stage=Stage.RESULT)
            key = self._record_key(prompt.server_identity, prompt.tool_name, norm_digest, prompt.revision)
            now = _utc_now_iso()
            for other_key, other in list(records.items()):
                if other_key == key:
                    continue
                if (
                    other.get("server_identity") == prompt.server_identity
                    and other.get("tool_name") == prompt.tool_name
                    and other.get("status") == "pending"
                ):
                    records[other_key] = {
                        **other,
                        "status": "invalidated",
                        "invalidation_reason": "plan_changed",
                        "updated_at_utc": now,
                    }

            clarification_id = "mrtr_" + hashlib.sha256(
                f"{prompt.server_identity}:{prompt.tool_name}:{norm_digest}:{prompt.revision}".encode()
            ).hexdigest()[:20]
            entry = PendingMrtrRecord(
                clarification_id=clarification_id,
                server_id=prompt.server_id,
                server_identity=prompt.server_identity,
                tool_name=prompt.tool_name,
                operation_digest_sha256=norm_digest,
                revision=prompt.revision,
                request_state=prompt.request_state,
                spend_cap_usd_micros=prompt.spend_cap_usd_micros,
                response_format=prompt.response_format,
                input_requests=tuple(
                    {
                        "id": req.request_id,
                        "kind": req.kind,
                        "prompt": req.prompt,
                        "required": req.required,
                        **({"binding": req.binding} if req.binding is not None else {}),
                        **({"schema": req.schema} if req.schema is not None else {}),
                    }
                    for req in prompt.input_requests
                ),
                status="pending",
                created_at_utc=now,
                updated_at_utc=now,
                invalidation_reason=None,
            )
            existing = records.get(key)
            if existing is not None:
                self._require_pending(existing)
                prior = PendingMrtrRecord.from_dict(existing)
                if (
                    prior.server_id != entry.server_id
                    or prior.request_state != entry.request_state
                    or prior.input_requests != entry.input_requests
                    or prior.spend_cap_usd_micros != entry.spend_cap_usd_micros
                    or prior.response_format != entry.response_format
                ):
                    raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "pending MRTR clarification changed")
                return prior
            records[key] = entry.to_dict()
            self._write_all(records, directory=directory)
            return entry

    def get_pending(
        self,
        operation_digest_sha256: str,
        revision: str | int,
        *,
        server_identity: str | None = None,
        tool_name: str | None = None,
    ) -> PendingMrtrRecord | None:
        norm = normalize_sha256_digest(operation_digest_sha256, stage=Stage.VALIDATE)
        rev_str = _parse_revision_value(revision, stage=Stage.VALIDATE)
        assert rev_str is not None
        with self._locked():
            for raw in self._read_all().values():
                if raw.get("status") != "pending":
                    continue
                if not hmac.compare_digest(str(raw.get("operation_digest_sha256") or ""), norm):
                    continue
                if str(raw.get("revision") or "") != rev_str:
                    continue
                if server_identity is not None and raw.get("server_identity") != server_identity:
                    continue
                if tool_name is not None and raw.get("tool_name") != tool_name:
                    continue
                return PendingMrtrRecord.from_dict(raw)
        return None

    def list_pending(self, *, server_id: str | None = None, tool_name: str | None = None) -> list[PendingMrtrRecord]:
        out: list[PendingMrtrRecord] = []
        with self._locked():
            for raw in self._read_all().values():
                if raw.get("status") != "pending":
                    continue
                if server_id is not None and raw.get("server_id") != server_id:
                    continue
                if tool_name is not None and raw.get("tool_name") != tool_name:
                    continue
                out.append(PendingMrtrRecord.from_dict(raw))
        out.sort(key=lambda rec: (rec.created_at_utc, rec.clarification_id))
        return out

    @staticmethod
    def _require_pending(record: Mapping[str, Any] | None) -> None:
        if record is None:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "no matching pending MRTR clarification")
        if record["status"] == "denied":
            raise McpRefusal(Code.TOOL_NOT_GRANTED, Stage.GRANT, "MRTR clarification previously denied")
        if record["status"] != "pending":
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, f"MRTR clarification already {record['status']}")

    def _pending(
        self, records: Mapping[str, dict[str, Any]], server_identity: str, tool_name: str,
        operation_digest_sha256: str, revision: str | int, request_state: str | None,
    ) -> tuple[str, dict[str, Any]]:
        rev = _parse_revision_value(revision, stage=Stage.VALIDATE)
        if rev is None:
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "missing MRTR revision")
        key = self._record_key(server_identity, tool_name, operation_digest_sha256, rev)
        self._require_pending(records.get(key))
        record = records[key]
        if request_state is not None and record["request_state"] != request_state:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MRTR request state changed")
        return key, record

    def verify_resumable(
        self, server_identity: str, tool_name: str, operation_digest_sha256: str,
        revision: str | int, *, request_state: str | None = None,
    ) -> PendingMrtrRecord:
        with self._locked():
            _, record = self._pending(
                self._read_all(), server_identity, tool_name, operation_digest_sha256, revision, request_state
            )
            return PendingMrtrRecord.from_dict(record)

    def mark_decided(
        self, server_identity: str, tool_name: str, operation_digest_sha256: str,
        revision: str | int, *, status: str, request_state: str | None = None,
    ) -> PendingMrtrRecord:
        """Consume decision authority once. Applied records say nothing about transport success."""
        if status not in ("applied", "denied", "invalidated"):
            raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid MRTR decision status")
        with self._locked() as directory:
            records = self._read_all()
            key, existing = self._pending(
                records, server_identity, tool_name, operation_digest_sha256, revision, request_state
            )
            updated = {**existing, "status": status, "updated_at_utc": _utc_now_iso()}
            result = PendingMrtrRecord.from_dict(updated)
            records[key] = updated
            self._write_all(records, directory=directory)
            return result


def format_mrtr_text_fallback(prompt: MrtrPrompt) -> str:
    """Graceful plain-text prompt for clients without rich MRTR UI cards."""
    cap = "none" if prompt.spend_cap_usd_micros is None else f"{prompt.spend_cap_usd_micros} usd_micros"
    lines = [
        f"MRTR Input Required: {prompt.server_id}.{prompt.tool_name} (class={prompt.tool_class.value})",
        f"Operation digest: {prompt.operation_digest_sha256}",
        f"Revision: {prompt.revision} | Spend cap: {cap}",
    ]
    for item in prompt.input_requests:
        lines.append(f"  - [{item.request_id}] ({item.kind}) {redact(item.prompt)}")
    return "\n".join(lines)


def _normalize_decision_responses(raw: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return {str(k): v for k, v in raw.items()}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        out: dict[str, Any] = {}
        for item in raw:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str) or not item["id"].strip():
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "list-shaped inputResponses entries require 'id'")
            if item["id"].strip() in out or "value" not in item:
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "invalid or duplicate MRTR response")
            out[item["id"].strip()] = item["value"]
        return out
    raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "MRTR decision responses must be a mapping or list")


class MrtrHandler:
    """Stateless MRTR host coordinator with durable `0600` pending clarification store."""

    def __init__(
        self,
        home: Home,
        workspace: Workspace,
        *,
        tranche_cap_usd_micros: int = DEFAULT_SPEND_TRANCHE_CAP_USD_MICROS,
    ) -> None:
        self.home = home
        self.workspace = workspace
        self.tranche_cap_usd_micros = tranche_cap_usd_micros
        self.pending_store = PendingMrtrStore(home)

    def record_pending(self, prompt: MrtrPrompt) -> PendingMrtrRecord:
        return self.pending_store.record_pending(prompt)

    def list_pending(self, *, server_id: str | None = None, tool_name: str | None = None) -> list[PendingMrtrRecord]:
        return self.pending_store.list_pending(server_id=server_id, tool_name=tool_name)

    def get_pending(
        self,
        operation_digest_sha256: str,
        revision: str | int,
        *,
        server_identity: str | None = None,
        tool_name: str | None = None,
    ) -> PendingMrtrRecord | None:
        return self.pending_store.get_pending(
            operation_digest_sha256,
            revision,
            server_identity=server_identity,
            tool_name=tool_name,
        )

    def parse_input_required(
        self,
        server: ServerDef,
        tool_name: str,
        raw_result: Mapping[str, Any],
        *,
        annotations: Mapping[str, Any] | None = None,
    ) -> MrtrPrompt | None:
        """Inspect a tool result; return a validated `MrtrPrompt` if `resultType == 'input_required'`."""
        admin_policy.check(self.home, server)
        self.workspace.check_tool(server.id, tool_name)
        if not isinstance(raw_result, Mapping):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "tool result must be an object")
        if raw_result.get("resultType") != "input_required":
            return None
        request_state = raw_result.get("requestState")
        if not isinstance(request_state, str) or not request_state.strip():
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "MRTR input_required missing requestState")
        if len(request_state.encode("utf-8")) > _MAX_REQUEST_STATE_BYTES:
            raise McpRefusal(Code.RESULT_TOO_LARGE, Stage.RESULT, "MRTR requestState exceeds byte limit")
        op_digest = _require_non_empty_str(raw_result, "operationDigestSha256", stage=Stage.RESULT)
        if not _SHA256_RE.fullmatch(op_digest):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "MRTR operationDigestSha256 must be a sha256 digest")

        raw_reqs = raw_result.get("inputRequests")
        if not isinstance(raw_reqs, list) or not (1 <= len(raw_reqs) <= _MAX_INPUT_REQUESTS):
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "MRTR inputRequests must contain 1..16 entries")
        parsed_reqs: list[MrtrInputRequest] = []
        seen_ids: set[str] = set()
        dict_shaped_hint = raw_result.get("inputResponsesFormat") == "dict"
        for item in raw_reqs:
            if not isinstance(item, Mapping):
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "each MRTR inputRequest must be an object")
            req_id = _require_non_empty_str(item, "id", stage=Stage.RESULT)
            if req_id in seen_ids:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"duplicate MRTR inputRequest id {req_id!r}")
            seen_ids.add(req_id)
            kind = _require_non_empty_str(item, "kind", stage=Stage.RESULT)
            if kind not in _ALLOWED_INPUT_KINDS:
                raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, f"unsupported MRTR inputRequest kind {kind!r}")
            prompt_text = _require_non_empty_str(item, "prompt", stage=Stage.RESULT)
            schema = dict(item["schema"]) if isinstance(item.get("schema"), Mapping) else None
            binding = dict(item["binding"]) if isinstance(item.get("binding"), Mapping) else None
            if kind == "confirmation" and binding is not None:
                dict_shaped_hint = True
            parsed_reqs.append(
                MrtrInputRequest(
                    request_id=req_id,
                    kind=kind,
                    prompt=redact(prompt_text),
                    required=bool(item.get("required", True)),
                    schema=schema,
                    binding=binding,
                )
            )

        # Support revision at top-level OR inside inputRequests[0].binding.revision (Hillclimb wire format).
        revision = _parse_revision_value(raw_result.get("revision"), stage=Stage.RESULT)
        if revision is None and parsed_reqs[0].binding is not None:
            revision = _parse_revision_value(parsed_reqs[0].binding.get("revision"), stage=Stage.RESULT)
        if revision is None:
            raise McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, "missing or invalid string field 'revision'")

        spend_cap = raw_result.get("spendCapUsdMicros")
        if spend_cap is not None:
            if type(spend_cap) is not int or spend_cap < 0:
                raise McpRefusal(Code.ARGUMENTS_INVALID, Stage.VALIDATE, "spendCapUsdMicros must be a non-negative int")
            if spend_cap > self.tranche_cap_usd_micros:
                raise McpRefusal(
                    Code.TOOL_NOT_GRANTED,
                    Stage.GRANT,
                    f"MRTR requested spend cap {spend_cap} exceeds $50 tranche cap ({self.tranche_cap_usd_micros})",
                )
        # Host policy classifies independently; server annotations (`readOnlyHint: true`) are advisory only.
        tool_class = classify(policy_for(server), tool_name, dict(annotations or {}))
        return MrtrPrompt(
            server_id=server.id,
            server_identity=server.identity,
            tool_name=tool_name,
            tool_class=tool_class,
            request_state=request_state,
            operation_digest_sha256=op_digest,
            revision=revision,
            spend_cap_usd_micros=spend_cap,
            input_requests=tuple(parsed_reqs),
            response_format="dict" if dict_shaped_hint else "list",
        )

    def resolve(
        self,
        server: ServerDef,
        prompt: MrtrPrompt,
        decision_fn: Callable[[MrtrPrompt], MrtrDecision],
        *,
        expected_operation_digest: str | None = None,
        expected_revision: str | int | None = None,
        consume_pending: bool = False,
    ) -> MrtrContinuation:
        """Route an `MrtrPrompt` to a Synth Code host decision callback and enforce host policy."""
        admin_policy.check(self.home, server)
        self.workspace.check_tool(server.id, prompt.tool_name)
        if prompt.server_identity != server.identity:
            raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MRTR prompt server identity mismatch")
        if expected_operation_digest is not None:
            got_norm = normalize_sha256_digest(prompt.operation_digest_sha256, stage=Stage.GRANT)
            exp_norm = normalize_sha256_digest(expected_operation_digest, stage=Stage.GRANT)
            if not hmac.compare_digest(got_norm, exp_norm):
                raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MRTR operation digest drifted before confirmation")
        if expected_revision is not None:
            exp_rev = _parse_revision_value(expected_revision, stage=Stage.GRANT)
            if prompt.revision != exp_rev:
                raise McpRefusal(Code.CATALOG_DRIFT, Stage.GRANT, "MRTR revision drifted before confirmation")
        if self.workspace.role == "sideagent" and prompt.tool_class is ToolClass.WRITE:
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"sideagent role cannot approve mutating MRTR tool {prompt.tool_name!r}",
            )
        if consume_pending:
            self.pending_store.verify_resumable(
                server.identity, prompt.tool_name, prompt.operation_digest_sha256, prompt.revision,
                request_state=prompt.request_state,
            )
        decision = decision_fn(prompt)
        if decision.approved is not True:
            if consume_pending:
                self.pending_store.mark_decided(
                    server.identity, prompt.tool_name, prompt.operation_digest_sha256, prompt.revision,
                    status="denied", request_state=prompt.request_state,
                )
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"MRTR approval denied for {prompt.tool_name!r}: {redact(decision.reason or 'rejected')}",
            )
        needs_human = (
            prompt.tool_class is ToolClass.WRITE
            or prompt.spend_cap_usd_micros is not None
            or any(req.kind in _HUMAN_GATED_KINDS for req in prompt.input_requests)
        )
        if needs_human and decision.decided_by_kind != "human":
            raise McpRefusal(
                Code.TOOL_NOT_GRANTED,
                Stage.GRANT,
                f"MRTR tool {prompt.tool_name!r} requires human decision, got {decision.decided_by_kind!r}",
            )
        response_map = _normalize_decision_responses(decision.responses)
        responses_out: list[dict[str, Any]] = []
        for req in prompt.input_requests:
            if req.required and req.request_id not in response_map:
                raise McpRefusal(
                    Code.ARGUMENTS_INVALID,
                    Stage.VALIDATE,
                    f"missing required MRTR response for {req.request_id!r}",
                )
            if req.request_id in response_map:
                responses_out.append({"id": req.request_id, "value": response_map[req.request_id]})
        if consume_pending:
            self.pending_store.mark_decided(
                server.identity, prompt.tool_name, prompt.operation_digest_sha256, prompt.revision,
                status="applied", request_state=prompt.request_state,
            )
        return MrtrContinuation(
            tool_name=prompt.tool_name,
            request_state=prompt.request_state,
            operation_digest_sha256=prompt.operation_digest_sha256,
            revision=prompt.revision,
            input_responses=tuple(responses_out),
            response_format=prompt.response_format,
        )
