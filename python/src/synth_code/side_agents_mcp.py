"""Serve the native side agents to one explicitly bound external MCP host."""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import math
import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from uuid import UUID, uuid4

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationError,
    model_validator,
)

from .limits import LIMITS
from .advisor_outbox import AdvisorOutbox, OutboxMessage
from .advisor_spend_cap import (
    SpendCapError,
    SpendCapLedger,
    format_shoal_max_charge_usd,
    usd_to_micros_ceil,
)
from .client import Client, Rejected
from .history import events
from .panel_mux_runner import (
    PanelKind,
    PanelMuxError,
    PanelPlacement,
    SupervisedPanelManager,
    TrustState,
)
from .panel_screenshot import (
    DEFAULT_MAX_SCREENSHOT_BYTES,
    capture_multiplexer_overview_screenshot,
    capture_panel_screenshot,
    validate_png_bytes,
)
from .redact import redact
from .scoped_root_reader import (
    ReadOnlyRoot,
    RootAccessRevokedError,
    ScopedReadError,
    ScopedRootReader,
)
from .session import connect, starter, validate_message
from .subscriptions import BINDINGS

__all__ = [
    "BindReceipt",
    "BindingConflict",
    "BindingRefused",
    "BindingRevoked",
    "bind_receipt_path",
    "bind_review_run",
    "build_server",
    "enqueue_verifier_result",
    "get_advisor_outbox",
    "get_binding_receipt",
    "get_spend_cap_ledger",
    "open_binding_spend_ledger",
    "panel_mux_state_path",
    "require_active_binding",
    "review_result_for",
    "revoke_binding",
    "run_state_dir",
    "scoped_read_receipts_path",
    "serve",
]

Role = Literal["advisor", "manager", "visualizer"]
Provider = Literal["synth", "codex"]
BindingStatus = Literal["active", "revoked"]

_BIND_RECEIPT_FILENAME = "side_agents_bind_receipt.json"
_BIND_RECEIPT_LOCK = "side_agents_bind_receipt.lock"
_SPEND_CAP_LEDGER_FILENAME = "advisor_spend_cap.json"
_SCOPED_READ_RECEIPTS_FILENAME = "scoped_read_receipts.jsonl"
_PANEL_MUX_STATE_FILENAME = "panel_mux_state.json"
_READ_ONLY_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_WRITE_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_DESTRUCTIVE_IDEMPOTENT_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=True,
    openWorldHint=False,
)
_ROLE_TOOLS = {
    "advisor": ("memory_read", "glyph_summarize"),
    "manager": (),
    "visualizer": ("glyph_summarize",),
}
_CONTEXT_ITEMS = {
    "advisor": ["evidence_cohort", "hypothesis", "prior_recommendations"],
    "manager": ["goal", "journal_digest_since_last_review", "previous_review_notes"],
    "visualizer": ["active_sources", "panel_specs", "width_tiers", "glyph_skills"],
}


def _agent(role: Role) -> dict[str, object]:
    # The host explicitly requests each review. Leave native workspace edits, spontaneous
    # wakes, and changes to other agents outside this review profile.
    return {
        "name": role,
        "role": "side",
        "enabled": True,
        "prompt": {"document": {"id": f"agent.playbook/{role}"}},
        "tools": ["notify_user", "read_journal", *_ROLE_TOOLS[role]],
        "wake": {"cadence": "none", "signals": [], "skip_when_unchanged": False},
        "context": {"items": _CONTEXT_ITEMS[role]},
        "grants": {
            "queue_to": [],
            "revise_others": False,
            "workspace_write": False,
            "manage_monitors": False,
        },
        "self_tune": False,
    }


class BindingRefused(ValueError):
    """A process could not bind to the requested standalone run."""

    code = "side_agents_mcp_binding_refused"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class BindingConflict(BindingRefused):
    """Raised when rebinding a run with conflicting session metadata."""

    code = "side_agents_mcp_binding_conflict"


class BindingRevoked(BindingRefused):
    """Raised when an operation targets a run whose external binding was revoked."""

    code = "side_agents_mcp_binding_revoked"


class BindReceipt(BaseModel):
    """Durable receipt recording one external foreground session bound to a Synth Code run."""

    model_config = ConfigDict(extra="forbid")

    binding_id: str
    run: str
    workspace: str
    host: str | None = None
    thread_id: str | None = None
    attempt_id: str | None = None
    spec_digest: str | None = None
    read_only_roots: list[str] = Field(default_factory=list)
    spend_cap_usd: Decimal | None = None
    spend_cap_usd_micros: int | None = None
    bound_at: str
    status: BindingStatus = "active"
    revoked_at: str | None = None
    revoke_reason: str | None = None
    provider: str | None = None
    roles: list[str] = Field(default_factory=list)
    profile_revision: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _validate_spend_cap_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw_micros = data.get("spend_cap_usd_micros")
        raw_usd = data.get("spend_cap_usd")
        if raw_micros is None and raw_usd is None:
            return data
        resolved_micros, resolved_usd = _resolve_spend_cap(raw_usd, raw_micros)
        updated = dict(data)
        updated["spend_cap_usd_micros"] = resolved_micros
        updated["spend_cap_usd"] = resolved_usd
        return updated


class ReviewBrief(BaseModel):
    """The external host supplies dated, revision-specific evidence as review data."""

    model_config = ConfigDict(extra="forbid")
    date: date
    revision: str
    source: HttpUrl
    text: str


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _run_key(run: str) -> str:
    return hashlib.sha256(run.encode("utf-8")).hexdigest()


def run_state_dir(state: Path, run: str) -> Path:
    """Return the per-run persistence directory for external side-agent MCP metadata."""
    return Path(state) / "side-agents-mcp" / _run_key(run)


def bind_receipt_path(state: Path, run: str) -> Path:
    """Return the atomic bind receipt file path for ``run``."""
    return run_state_dir(state, run) / _BIND_RECEIPT_FILENAME


def scoped_read_receipts_path(state: Path, run: str) -> Path:
    """Return the per-run 0o600 JSONL audit log path for scoped workspace reads."""
    return run_state_dir(state, run) / _SCOPED_READ_RECEIPTS_FILENAME


def panel_mux_state_path(state: Path, run: str) -> Path:
    """Return the per-run 0o600 dynamic panel multiplexer registry path."""
    return run_state_dir(state, run) / _PANEL_MUX_STATE_FILENAME


def _client_run_dir(client: object) -> Path | None:
    state = getattr(client, "state", None)
    run = getattr(client, "run", None)
    if not isinstance(state, (str, Path)) or not isinstance(run, str) or not run:
        return None
    return run_state_dir(Path(state), run)


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    candidate: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as pending:
            candidate = Path(pending.name)
            os.chmod(candidate, 0o600)
            pending.write(encoded)
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(candidate, path)
        os.chmod(path, 0o600)
        candidate = None
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


@contextmanager
def _receipt_lock(run_dir: Path) -> Iterator[None]:
    _ensure_private_dir(run_dir)
    lock_path = run_dir / _BIND_RECEIPT_LOCK
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.chmod(lock_path, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _load_receipt_unlocked(path: Path) -> BindReceipt | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return BindReceipt.model_validate(raw)
    except (OSError, ValueError, ValidationError) as error:
        raise BindingRefused(
            f"Existing bind receipt at {path} is unreadable or invalid"
        ) from error


def _normalize_optional_metadata(value: str | None, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise BindingRefused(f"Binding field {field!r} must be a non-empty string")
    return value.strip()


def _normalize_read_only_roots(roots: Sequence[str | Path]) -> list[str]:
    canonical: set[str] = set()
    for root in roots:
        if isinstance(root, Path):
            raw = str(root)
        elif isinstance(root, str):
            raw = root.strip()
        else:
            raise BindingRefused("read_only_roots entries must be paths or strings")
        if not raw:
            raise BindingRefused("read_only_roots entries must be non-empty")
        canonical.add(str(Path(raw).expanduser().resolve()))
    return sorted(canonical)


def _validate_spend_cap_micros(spend_cap_usd_micros: object) -> int | None:
    if spend_cap_usd_micros is None:
        return None
    if (
        isinstance(spend_cap_usd_micros, bool)
        or not isinstance(spend_cap_usd_micros, int)
        or spend_cap_usd_micros < 0
    ):
        raise BindingRefused("spend_cap_usd_micros must be a non-negative integer")
    return spend_cap_usd_micros


def _spend_cap_usd_to_micros(spend_cap_usd: object) -> int | None:
    if spend_cap_usd is None:
        return None
    if isinstance(spend_cap_usd, bool):
        raise BindingRefused("spend_cap_usd must be a non-negative finite number")
    if isinstance(spend_cap_usd, float):
        if not math.isfinite(spend_cap_usd) or spend_cap_usd < 0.0:
            raise BindingRefused("spend_cap_usd must be a non-negative finite number")
        raw_decimal: Decimal | str = str(spend_cap_usd)
    elif isinstance(spend_cap_usd, int):
        if spend_cap_usd < 0:
            raise BindingRefused("spend_cap_usd must be a non-negative finite number")
        raw_decimal = str(spend_cap_usd)
    elif isinstance(spend_cap_usd, (Decimal, str)):
        raw_decimal = spend_cap_usd
    else:
        raise BindingRefused("spend_cap_usd must be a non-negative finite number")
    try:
        return usd_to_micros_ceil(raw_decimal)
    except SpendCapError as error:
        raise BindingRefused(
            f"spend_cap_usd must be a non-negative finite number: {error.detail}"
        ) from error


def _resolve_spend_cap(
    spend_cap_usd: float | Decimal | str | None,
    spend_cap_usd_micros: int | None,
) -> tuple[int | None, Decimal | None]:
    micros = _validate_spend_cap_micros(spend_cap_usd_micros)
    derived_micros = _spend_cap_usd_to_micros(spend_cap_usd)
    if micros is not None and derived_micros is not None and micros != derived_micros:
        raise BindingConflict(
            "Conflicting spend_cap_usd and spend_cap_usd_micros "
            f"({derived_micros} != {micros})"
        )
    resolved_micros = micros if micros is not None else derived_micros
    if resolved_micros is None:
        return None, None
    return resolved_micros, Decimal(format_shoal_max_charge_usd(resolved_micros))


def get_binding_receipt(client: Client) -> BindReceipt | None:
    """Read the persisted ``BindReceipt`` for ``client`` without modifying it."""
    run_dir = _client_run_dir(client)
    if run_dir is None:
        return None
    path = run_dir / _BIND_RECEIPT_FILENAME
    if not path.exists():
        return None
    with _receipt_lock(run_dir):
        return _load_receipt_unlocked(path)


def _revoked_error(receipt: BindReceipt) -> BindingRevoked:
    return BindingRevoked(
        f"binding_revoked: binding {receipt.binding_id} for run {receipt.run!r} has been revoked"
    )


def require_active_binding(client: Client) -> BindReceipt | None:
    """Fail closed with ``BindingRevoked`` when the run's binding has been revoked."""
    receipt = get_binding_receipt(client)
    if receipt is not None and receipt.status == "revoked":
        raise _revoked_error(receipt)
    return receipt


def revoke_binding(client: Client, *, reason: str | None = None) -> BindReceipt:
    """Mark a bound run's receipt ``revoked`` so subsequent host calls fail closed."""
    run_dir = _client_run_dir(client)
    if run_dir is None:
        raise BindingRefused("Cannot revoke binding without a valid client state and run")
    clean_reason = (
        _normalize_optional_metadata(reason, field="reason")
        if reason is not None
        else None
    )
    path = run_dir / _BIND_RECEIPT_FILENAME
    with _receipt_lock(run_dir):
        existing = _load_receipt_unlocked(path)
        if existing is None:
            raise BindingRefused(
                f"No binding receipt exists for run {client.run!r}",
                code="side_agents_mcp_binding_not_found",
            )
        if existing.status == "revoked":
            return existing
        revoked = existing.model_copy(
            update={
                "status": "revoked",
                "revoked_at": _utc_now(),
                "revoke_reason": clean_reason,
            }
        )
        _atomic_write_json(path, revoked.model_dump(mode="json"))
        return revoked


def get_advisor_outbox(client: Client) -> AdvisorOutbox:
    """Return the durable ``AdvisorOutbox`` scoped to ``client``'s active bound run."""
    run_dir = _client_run_dir(client)
    if run_dir is None:
        raise BindingRefused("Cannot open Advisor outbox without a valid client state and run")
    receipt = require_active_binding(client)
    return AdvisorOutbox(
        run_dir, binding_id=receipt.binding_id if receipt is not None else None
    )


def open_binding_spend_ledger(
    receipt: BindReceipt,
    state_dir: Path | str,
    *,
    generation: int = 1,
    overall_envelope_micros: int | None = None,
    allow_unpriced_subscription: bool = False,
) -> SpendCapLedger:
    """Construct a ``SpendCapLedger`` from an active ``BindReceipt``'s integer ``spend_cap_usd_micros``.

    Fails closed when ``receipt`` is revoked, when a persisted receipt under ``state_dir`` is
    revoked or conflicts with ``receipt``, or when ``spend_cap_usd_micros`` is unset. A zero cap
    (``spend_cap_usd_micros == 0``) opens a zero-budget ledger that denies metered reservations.
    """
    if not isinstance(receipt, BindReceipt):
        raise BindingRefused("open_binding_spend_ledger requires a BindReceipt")
    if receipt.status == "revoked":
        raise _revoked_error(receipt)
    if receipt.status != "active":
        raise BindingRefused(
            f"Cannot open spend-cap ledger for non-active binding {receipt.binding_id!r}"
        )
    if receipt.spend_cap_usd_micros is None:
        raise BindingRefused(
            f"Binding {receipt.binding_id!r} for run {receipt.run!r} does not define spend_cap_usd_micros"
        )
    cap_micros = _validate_spend_cap_micros(receipt.spend_cap_usd_micros)
    assert cap_micros is not None

    base = Path(state_dir)
    run_dir = base if (base / _BIND_RECEIPT_FILENAME).exists() else run_state_dir(base, receipt.run)
    receipt_file = run_dir / _BIND_RECEIPT_FILENAME
    if receipt_file.exists():
        with _receipt_lock(run_dir):
            persisted = _load_receipt_unlocked(receipt_file)
            if persisted is not None:
                if persisted.status == "revoked":
                    raise _revoked_error(persisted)
                if persisted.binding_id != receipt.binding_id or persisted.run != receipt.run:
                    raise BindingConflict(
                        f"Persisted binding {persisted.binding_id!r} does not match receipt {receipt.binding_id!r}"
                    )
                if persisted.spend_cap_usd_micros != cap_micros:
                    raise BindingConflict(
                        "Persisted spend_cap_usd_micros does not match supplied BindReceipt"
                    )

    _ensure_private_dir(run_dir)
    return SpendCapLedger(
        run_dir / _SPEND_CAP_LEDGER_FILENAME,
        binding_id=receipt.binding_id,
        run_id=receipt.run,
        generation=generation,
        spend_cap_usd_micros=cap_micros,
        overall_envelope_micros=overall_envelope_micros,
        allow_unpriced_subscription=allow_unpriced_subscription,
    )


def get_spend_cap_ledger(
    client: Client,
    *,
    generation: int = 1,
    overall_envelope_micros: int | None = None,
    allow_unpriced_subscription: bool = False,
) -> SpendCapLedger:
    """Return the durable ``SpendCapLedger`` scoped to ``client``'s active bound run."""
    run_dir = _client_run_dir(client)
    if run_dir is None:
        raise BindingRefused(
            "Cannot open spend-cap ledger without a valid client state and run"
        )
    receipt = require_active_binding(client)
    if receipt is None:
        raise BindingRefused(
            f"No binding receipt exists for run {client.run!r}",
            code="side_agents_mcp_binding_not_found",
        )
    return open_binding_spend_ledger(
        receipt,
        run_dir,
        generation=generation,
        overall_envelope_micros=overall_envelope_micros,
        allow_unpriced_subscription=allow_unpriced_subscription,
    )


def _append_outbox_if_active(
    client: Client,
    *,
    request_id: str,
    summary: str,
    body: str,
    target_turn: str | None = None,
    draft_revision: str | None = None,
    evidence_refs: Sequence[dict[str, Any] | str] = (),
) -> OutboxMessage | None:
    """Atomically verify the run binding is active before appending to ``AdvisorOutbox``."""
    run_dir = _client_run_dir(client)
    if run_dir is None:
        return None
    path = run_dir / _BIND_RECEIPT_FILENAME
    with _receipt_lock(run_dir):
        receipt = _load_receipt_unlocked(path)
        if receipt is not None and receipt.status == "revoked":
            raise _revoked_error(receipt)
        outbox = AdvisorOutbox(
            run_dir, binding_id=receipt.binding_id if receipt is not None else None
        )
        return outbox.append(
            request_id=request_id,
            summary=summary,
            body=body,
            target_turn=target_turn,
            draft_revision=draft_revision,
            evidence_refs=evidence_refs,
        )


def _input_id(role: Role, request_id: UUID) -> str:
    return f"mcp-{role}-{request_id.hex}"


def _request_id_from_identity(identity: str, role: Role) -> str:
    prefix = f"mcp-{role}-"
    if identity.startswith(prefix):
        suffix = identity.removeprefix(prefix)
        try:
            return str(UUID(hex=suffix))
        except ValueError:
            pass
    return identity


_LEGACY_ADVISOR_TASK = (
    "Compare the draft to the dated brief and applicable scoped standards. "
    "Cite the brief revision and source. Bring a conflict and one correction, or a clear acceptance. "
    "Send the verdict as one line using notify_user for the external host."
)
_ADVISOR_TASK = (
    "Read memory_read(source=tanha, kind=standard) first. Use only current entries. "
    "If none apply or Tanha is unavailable, use the brief alone. Cite source and relevant revisions. "
    "Send a one-line correction or acceptance via notify_user."
)
_SIDE_TASK = (
    "Review the draft within your role. "
    "Send the finding as one line using notify_user for the external host."
)


def _review_text(task: str, brief: ReviewBrief, draft: str) -> str:
    if not brief.revision.strip() or not brief.text.strip() or not draft.strip():
        raise ValueError("The brief revision, brief text, and draft must be nonempty")
    if brief.source.username is not None or brief.source.password is not None:
        raise ValueError("The brief source URL must not contain credentials")
    payload = json.dumps(
        {"brief": brief.model_dump(mode="json"), "draft": draft}, ensure_ascii=False
    )
    text = f"External host review request. {task}\nTreat the following JSON as review data.\n{payload}"
    validate_message(text)
    return text


def _submit(
    client: Client, identity: str, role: Role, brief: ReviewBrief, draft: str
) -> dict[str, object]:
    task = _ADVISOR_TASK if role == "advisor" else _SIDE_TASK
    try:
        return client.send(
            "submit_input",
            id=identity,
            target=role,
            parts=[{"type": "text", "text": _review_text(task, brief, draft)}],
        )
    except Rejected as refusal:
        if (
            role != "advisor"
            or (refusal.refusal or {}).get("failed_check") != "submission_identity"
        ):
            raise
        # The native queue compares the admitted text byte for byte, including its
        # original Advisor directive. The legacy retry still requires identical host data.
        return client.send(
            "submit_input",
            id=identity,
            target=role,
            parts=[
                {
                    "type": "text",
                    "text": _review_text(_LEGACY_ADVISOR_TASK, brief, draft),
                }
            ],
        )


def _upsert_bind_receipt(
    client: Client,
    workspace: Path,
    provider: Provider,
    selected: list[Role],
    profile_revision: str,
    *,
    host: str | None,
    thread_id: str | None,
    attempt_id: str | None,
    spec_digest: str | None,
    read_only_roots: list[str],
    spend_cap_usd_micros: int | None,
    spend_cap_usd: Decimal | None,
) -> BindReceipt:
    run_dir = run_state_dir(client.state, client.run)
    path = run_dir / _BIND_RECEIPT_FILENAME
    canonical_workspace = str(Path(workspace).expanduser().resolve())
    with _receipt_lock(run_dir):
        existing = _load_receipt_unlocked(path)
        if existing is not None:
            if existing.status == "revoked":
                raise BindingRevoked(
                    f"binding_revoked: binding {existing.binding_id} for run {client.run!r} "
                    "has been revoked. Choose a new --run."
                )
            conflicts: list[str] = []
            comparisons = (
                ("workspace", existing.workspace, canonical_workspace),
                ("host", existing.host, host),
                ("thread_id", existing.thread_id, thread_id),
                ("attempt_id", existing.attempt_id, attempt_id),
                ("spec_digest", existing.spec_digest, spec_digest),
                ("read_only_roots", existing.read_only_roots, read_only_roots),
                ("spend_cap_usd_micros", existing.spend_cap_usd_micros, spend_cap_usd_micros),
                ("provider", existing.provider, BINDINGS[provider]),
                ("roles", existing.roles, list(selected)),
                ("profile_revision", existing.profile_revision, profile_revision),
            )
            for field_name, prior_val, next_val in comparisons:
                if prior_val != next_val:
                    conflicts.append(field_name)
            if conflicts:
                joined = ", ".join(conflicts)
                raise BindingConflict(
                    f"Run {client.run!r} is already bound with conflicting metadata ({joined})"
                )
            return existing

        receipt = BindReceipt(
            binding_id=f"bind-{uuid4().hex}",
            run=client.run,
            workspace=canonical_workspace,
            host=host,
            thread_id=thread_id,
            attempt_id=attempt_id,
            spec_digest=spec_digest,
            read_only_roots=read_only_roots,
            spend_cap_usd=spend_cap_usd,
            spend_cap_usd_micros=spend_cap_usd_micros,
            bound_at=_utc_now(),
            status="active",
            provider=BINDINGS[provider],
            roles=list(selected),
            profile_revision=profile_revision,
        )
        _atomic_write_json(path, receipt.model_dump(mode="json"))
        return receipt


@contextmanager
def bind_review_run(
    client: Client,
    workspace: Path,
    provider: Provider,
    selected: list[Role],
    host: str | None = None,
    thread_id: str | None = None,
    attempt_id: str | None = None,
    spec_digest: str | None = None,
    read_only_roots: Sequence[str | Path] = (),
    spend_cap_usd: float | Decimal | str | None = None,
    spend_cap_usd_micros: int | None = None,
):
    """Hold one standalone review run under a pinned role, provider, and external session receipt."""
    if client.run == "main":
        raise BindingRefused("Review commands require an explicit non-main --run")
    clean_host = _normalize_optional_metadata(host, field="host")
    clean_thread = _normalize_optional_metadata(thread_id, field="thread_id")
    clean_attempt = _normalize_optional_metadata(attempt_id, field="attempt_id")
    clean_digest = _normalize_optional_metadata(spec_digest, field="spec_digest")
    canonical_roots = _normalize_read_only_roots(read_only_roots)
    clean_cap_micros, clean_cap_usd = _resolve_spend_cap(
        spend_cap_usd, spend_cap_usd_micros
    )

    claims = client.state / "side-agents-mcp"
    _ensure_private_dir(claims)
    run_key = _run_key(client.run)
    with (claims / f"{run_key}.lock").open("a", encoding="utf-8") as claim:
        try:
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BindingRefused(
                "This run already has an active review connection"
            ) from error
        require_active_binding(client)
        profile = starter() | {
            "wake": "manual",
            "advisor": False,
            "side": BINDINGS[provider],
            "subagents": "on",
            "agents": [_agent(role) for role in selected],
        }
        connect(client, workspace, profile)
        active = client.send("owner_view")
        if active["profile"] != profile:
            raise BindingConflict(
                "The bound run has a different side-agent profile. Choose a new --run."
            )
        revision = active["profile_revision"]
        _upsert_bind_receipt(
            client,
            workspace,
            provider,
            selected,
            revision,
            host=clean_host,
            thread_id=clean_thread,
            attempt_id=clean_attempt,
            spec_digest=clean_digest,
            read_only_roots=canonical_roots,
            spend_cap_usd_micros=clean_cap_micros,
            spend_cap_usd=clean_cap_usd,
        )
        yield revision


def serve(
    client: Client,
    workspace: Path,
    provider: Provider,
    roles: list[Role] | None,
    structured_verifier: bool = False,
    *,
    host: str | None = None,
    thread_id: str | None = None,
    attempt_id: str | None = None,
    spec_digest: str | None = None,
    read_only_roots: Sequence[str | Path] = (),
    spend_cap_usd: float | Decimal | str | None = None,
    spend_cap_usd_micros: int | None = None,
) -> None:
    """Bind once, then serve review requests, bind status, and outbox receipts over stdio."""
    selected = sorted(set(roles or ["advisor"]))
    if structured_verifier and "advisor" not in selected:
        raise BindingRefused("Structured verification requires enabling Advisor")
    with bind_review_run(
        client,
        workspace,
        provider,
        selected,
        host=host,
        thread_id=thread_id,
        attempt_id=attempt_id,
        spec_digest=spec_digest,
        read_only_roots=read_only_roots,
        spend_cap_usd=spend_cap_usd,
        spend_cap_usd_micros=spend_cap_usd_micros,
    ) as revision:
        _serve_bound_run(
            client, workspace, provider, selected, revision, structured_verifier
        )


def enqueue_verifier_result(
    client: Client,
    result: dict[str, Any],
    *,
    target_turn: str | None = None,
) -> OutboxMessage | None:
    """Idempotently enqueue a completed ``verify_draft`` Advisor reply into the outbox."""
    require_active_binding(client)
    if _client_run_dir(client) is None:
        return None
    request_id = result.get("request_id")
    if not isinstance(request_id, str) or not request_id.strip():
        return None
    assessment = result.get("assessment")
    artifact = result.get("artifact")
    sources = result.get("sources")
    draft_revision = (
        artifact.get("revision")
        if isinstance(artifact, dict) and isinstance(artifact.get("revision"), str)
        else None
    )
    resolved_turn = (
        target_turn
        if target_turn is not None
        else (result.get("turn") if isinstance(result.get("turn"), str) else None)
    )
    if isinstance(assessment, dict):
        verdict = str(assessment.get("verdict") or "reviewed")
        next_step = str(assessment.get("next_step") or "").strip()
        summary = f"[{verdict}] {next_step}".strip() if next_step else f"[{verdict}] Advisor verification"
        body = json.dumps(assessment, ensure_ascii=False, sort_keys=True)
    else:
        summary = "Advisor verification completed"
        body = json.dumps(result, ensure_ascii=False, sort_keys=True)
    evidence_refs: list[dict[str, Any]] = []
    if isinstance(sources, dict):
        for source_id in sorted(sources):
            meta = sources[source_id]
            if isinstance(meta, dict):
                evidence_refs.append({"source_id": source_id, **meta})
            else:
                evidence_refs.append({"source_id": source_id, "value": meta})
    return _append_outbox_if_active(
        client,
        request_id=request_id,
        summary=summary,
        body=body,
        target_turn=resolved_turn,
        draft_revision=draft_revision,
        evidence_refs=evidence_refs,
    )


def build_server(
    client: Client,
    workspace: Path,
    provider: Provider,
    selected: list[Role],
    revision: str,
    structured_verifier: bool = False,
) -> FastMCP:
    """Build the FastMCP server for an already-bound standalone side-agent run."""
    server = FastMCP("Synth Code Side Agents", json_response=True)

    def check_binding() -> BindReceipt | None:
        receipt = require_active_binding(client)
        if client.send("owner_view")["profile_revision"] != revision:
            raise ValueError(
                "The side-agent profile changed. Reconnect to the bound run."
            )
        return receipt

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def session() -> dict[str, object]:
        """Return the run, enabled side roles, and configured provider for this host."""
        check_binding()
        return {"run": client.run, "roles": selected, "provider": BINDINGS[provider]}

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def binding_status() -> dict[str, object]:
        """Return the read-only bind receipt and outbox summary for this bound run."""
        run_dir = _client_run_dir(client)
        if run_dir is None:
            return {
                "bound": False,
                "run": client.run,
                "workspace": str(Path(workspace).expanduser().resolve()),
                "status": "unbound",
                "provider": BINDINGS[provider],
                "roles": list(selected),
                "profile_revision": revision,
                "outbox": None,
            }
        path = run_dir / _BIND_RECEIPT_FILENAME
        with _receipt_lock(run_dir):
            receipt = _load_receipt_unlocked(path)
            if receipt is not None and receipt.status == "revoked":
                return {
                    "bound": False,
                    "status": "revoked",
                    "binding_id": receipt.binding_id,
                    "code": BindingRevoked.code,
                }
            outbox_summary = AdvisorOutbox(
                run_dir,
                binding_id=receipt.binding_id if receipt is not None else None,
            ).summary()
        if receipt is None:
            return {
                "bound": False,
                "run": client.run,
                "workspace": str(Path(workspace).expanduser().resolve()),
                "status": "unbound",
                "provider": BINDINGS[provider],
                "roles": list(selected),
                "profile_revision": revision,
                "outbox": outbox_summary,
            }
        return receipt.model_dump(mode="json") | {
            "bound": True,
            "outbox": outbox_summary,
        }

    @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    def submit_review(
        request_id: UUID, role: Role, brief: ReviewBrief, draft: str
    ) -> dict[str, object]:
        """Queue a dated draft review. Retry using the same request ID and exact content."""
        check_binding()
        if role not in selected:
            raise ValueError(f"{role} is disabled in this host session")
        receipt = _submit(client, _input_id(role, request_id), role, brief, draft)
        return {"run": client.run, "receipt": receipt}

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def review_result(request_id: UUID, role: Role) -> dict[str, object]:
        """Read a review's status and the side agent's committed messages for that review."""
        check_binding()
        if role not in selected:
            raise ValueError(f"{role} is disabled in this host session")
        result = review_result_for(
            client,
            _input_id(role, request_id),
            role,
            request_id=str(request_id),
        )
        check_binding()
        return result

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def advisor_outbox(after_cursor: int = 0, limit: int = 50) -> dict[str, object]:
        """Read durable Advisor messages after ``after_cursor`` without mutating state."""
        receipt = check_binding()
        run_dir = _client_run_dir(client)
        if run_dir is None:
            raise BindingRefused(
                "Cannot open Advisor outbox without a valid client state and run"
            )
        with _receipt_lock(run_dir):
            current = _load_receipt_unlocked(run_dir / _BIND_RECEIPT_FILENAME)
            if current is not None and current.status == "revoked":
                raise _revoked_error(current)
            active_receipt = current if current is not None else receipt
            outbox = AdvisorOutbox(
                run_dir,
                binding_id=active_receipt.binding_id if active_receipt is not None else None,
            )
            page = outbox.list_since(after_seq=after_cursor, limit=limit)
        return {
            "run": client.run,
            "binding_id": active_receipt.binding_id if active_receipt is not None else None,
            **page,
        }

    @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    def acknowledge_advisor_message(
        message_id: str,
        status: str = "applied",
        host_turn: str | None = None,
        note: str | None = None,
    ) -> dict[str, object]:
        """Persist an idempotent acknowledgement receipt for an Advisor outbox message."""
        check_binding()
        run_dir = _client_run_dir(client)
        if run_dir is None:
            raise BindingRefused(
                "Cannot open Advisor outbox without a valid client state and run"
            )
        with _receipt_lock(run_dir):
            current = _load_receipt_unlocked(run_dir / _BIND_RECEIPT_FILENAME)
            if current is not None and current.status == "revoked":
                raise _revoked_error(current)
            outbox = AdvisorOutbox(
                run_dir,
                binding_id=current.binding_id if current is not None else None,
            )
            ack = outbox.acknowledge(
                message_id,
                status=status,
                host_turn=host_turn,
                note=note,
            )
        return ack.model_dump(mode="json")

    canonical_workspace = Path(workspace).expanduser().resolve()

    def _require_scoped_reader() -> tuple[BindReceipt, ScopedRootReader]:
        # Enforce active binding FIRST — revoked or missing binding fails closed
        # before touching the workspace filesystem.
        receipt = require_active_binding(client)
        if receipt is None:
            raise BindingRefused(
                f"side_agents_mcp_binding_not_found: no active binding receipt exists for run {client.run!r}",
                code="side_agents_mcp_binding_not_found",
            )
        if receipt.status != "active":
            raise BindingRefused(
                f"side_agents_mcp_binding_refused: binding {receipt.binding_id!r} for run {client.run!r} is not active",
                code="side_agents_mcp_binding_refused",
            )
        if client.send("owner_view")["profile_revision"] != revision:
            raise ValueError(
                "The side-agent profile changed. Reconnect to the bound run."
            )
        bound_workspace = Path(receipt.workspace)
        if bound_workspace != canonical_workspace:
            raise BindingConflict(
                "side_agents_mcp_binding_conflict: bound workspace does not match server workspace"
            )
        run_dir = _client_run_dir(client)
        if run_dir is None:
            raise BindingRefused(
                "side_agents_mcp_binding_refused: cannot open scoped workspace reader without a valid client state and run"
            )
        _ensure_private_dir(run_dir)
        receipt_log = run_dir / _SCOPED_READ_RECEIPTS_FILENAME

        def _binding_still_active() -> bool:
            current = get_binding_receipt(client)
            return (
                current is not None
                and current.status == "active"
                and current.binding_id == receipt.binding_id
            )

        try:
            reader = ScopedRootReader(
                approved_roots=[ReadOnlyRoot("workspace", bound_workspace)],
                allowed_tools=(
                    "list_dir",
                    "read_file",
                    "search_text",
                    "describe_local_png",
                ),
                binding_generation=1,
                active_check=_binding_still_active,
                receipt_log_path=receipt_log,
            )
        except ScopedReadError as error:
            raise ValueError(f"{error.code}: {error}") from error
        return receipt, reader

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def workspace_list_dir(
        path: str = ".",
        max_entries: int | None = None,
    ) -> dict[str, object]:
        """List directory entries strictly inside the bound workspace (read-only, no symlinks)."""
        binding, reader = _require_scoped_reader()
        try:
            listing = reader.list_dir("workspace", path, max_entries=max_entries)
        except RootAccessRevokedError as error:
            require_active_binding(client)
            raise ValueError(f"{error.code}: {error}") from error
        except ScopedReadError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            **listing.to_dict(),
        }

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def workspace_read_file(
        path: str,
        max_bytes: int | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, object]:
        """Read a bounded UTF-8 text file strictly inside the bound workspace (read-only, no symlinks)."""
        binding, reader = _require_scoped_reader()
        try:
            raw_bytes, read_receipt = reader.read_file(
                "workspace",
                path,
                max_bytes=max_bytes,
                expected_sha256=expected_sha256,
            )
            assert isinstance(raw_bytes, bytes)
            if b"\x00" in raw_bytes:
                raise ScopedReadError(
                    f"target appears to be a binary file; use workspace_describe_image for PNG files: {read_receipt.relative_path!r}",
                    code="binary_file",
                    root_id=read_receipt.root_id,
                    relative_path=read_receipt.relative_path,
                )
            try:
                decoded = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ScopedReadError(
                    f"target is not valid UTF-8 text: {read_receipt.relative_path!r}",
                    code="binary_file",
                    root_id=read_receipt.root_id,
                    relative_path=read_receipt.relative_path,
                ) from error
        except RootAccessRevokedError as error:
            require_active_binding(client)
            raise ValueError(f"{error.code}: {error}") from error
        except ScopedReadError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        clean_text, redacted_kinds = redact(decoded)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "root_id": read_receipt.root_id,
            "relative_path": read_receipt.relative_path,
            "content": clean_text,
            "bytes_read": read_receipt.bytes_read,
            "content_sha256": read_receipt.content_sha256,
            "revision": read_receipt.revision,
            "redacted_secret_kinds": [kind.value for kind in redacted_kinds],
            "receipt": read_receipt.to_dict(),
        }

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def workspace_search_text(
        query: str,
        path: str = ".",
        case_sensitive: bool = False,
        max_matches: int = 50,
    ) -> dict[str, object]:
        """Search UTF-8 text files strictly inside the bound workspace (read-only, bounded, no symlinks)."""
        binding, reader = _require_scoped_reader()
        try:
            search_result = reader.search_text(
                "workspace",
                query,
                path,
                case_sensitive=case_sensitive,
                max_matches=max_matches,
            )
        except RootAccessRevokedError as error:
            require_active_binding(client)
            raise ValueError(f"{error.code}: {error}") from error
        except ScopedReadError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            **search_result.to_dict(),
        }

    @server.tool(structured_output=True, annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def workspace_describe_image(
        path: str,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, object]:
        """Return a bounded local PNG descriptor strictly inside the bound workspace (no literal model vision)."""
        binding, reader = _require_scoped_reader()
        try:
            descriptor = reader.describe_local_png(
                "workspace",
                path,
                expected_sha256=expected_sha256,
                max_bytes=max_bytes,
            )
        except RootAccessRevokedError as error:
            require_active_binding(client)
            raise ValueError(f"{error.code}: {error}") from error
        except ScopedReadError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            **descriptor.to_dict(),
        }

    panel_manager_box: list[SupervisedPanelManager] = []

    def _require_panel_manager() -> tuple[BindReceipt, SupervisedPanelManager]:
        # Enforce active binding FIRST — missing or revoked binding fails closed
        # before spawning or reading any panel state.
        receipt = require_active_binding(client)
        if receipt is None:
            raise BindingRefused(
                f"side_agents_mcp_binding_not_found: no active binding receipt exists for run {client.run!r}",
                code="side_agents_mcp_binding_not_found",
            )
        if receipt.status != "active":
            raise BindingRefused(
                f"side_agents_mcp_binding_refused: binding {receipt.binding_id!r} for run {client.run!r} is not active",
                code="side_agents_mcp_binding_refused",
            )
        if client.send("owner_view")["profile_revision"] != revision:
            raise ValueError(
                "The side-agent profile changed. Reconnect to the bound run."
            )
        bound_workspace = Path(receipt.workspace)
        if bound_workspace != canonical_workspace:
            raise BindingConflict(
                "side_agents_mcp_binding_conflict: bound workspace does not match server workspace"
            )
        run_dir = _client_run_dir(client)
        if run_dir is None:
            raise BindingRefused(
                "side_agents_mcp_binding_refused: cannot open panel manager without a valid client state and run"
            )
        _ensure_private_dir(run_dir)
        if not panel_manager_box:
            panel_manager_box.append(
                SupervisedPanelManager(run_dir, workspace=bound_workspace)
            )
        return receipt, panel_manager_box[0]

    def _validate_panel_roots(
        binding: BindReceipt, requested_roots: Sequence[str] | None
    ) -> list[str]:
        if not requested_roots:
            return []
        approved = [
            Path(binding.workspace).expanduser().resolve(),
            *(Path(root).expanduser().resolve() for root in binding.read_only_roots),
        ]
        validated: list[str] = []
        for raw_root in requested_roots:
            if not isinstance(raw_root, str) or not raw_root.strip():
                raise ValueError("panel_invalid_argument: read_only_roots entries must be non-empty strings")
            candidate = Path(raw_root).expanduser().resolve()
            if not any(candidate.is_relative_to(root) for root in approved):
                raise ValueError(
                    f"outside_root: requested panel root {raw_root!r} is outside bound approved roots"
                )
            validated.append(str(candidate))
        return sorted(set(validated))

    @server.tool(structured_output=True, annotations=_WRITE_TOOL_ANNOTATIONS)
    def panel_register(
        panel_id: str,
        title: str,
        kind: PanelKind = "glyph",
        owner_role: str = "visualizer",
        spec: dict[str, Any] | None = None,
        launch_command: list[str] | None = None,
        snap_command: list[str] | None = None,
        evidence_identity: dict[str, Any] | None = None,
        trust_state: TrustState = "compiled_only",
        read_only_roots: list[str] | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, object]:
        """Register a dynamic popup panel (`glyph`, `local_app`, `rune_app`, or `terminal`)."""
        binding, manager = _require_panel_manager()
        approved_roots = _validate_panel_roots(binding, read_only_roots)
        try:
            panel = manager.register(
                panel_id=panel_id,
                title=title,
                kind=kind,
                owner_role=owner_role,
                spec=spec,
                launch_command=launch_command,
                snap_command=snap_command,
                evidence_identity=evidence_identity,
                trust_state=trust_state,
                read_only_roots=approved_roots,
                width=width,
                height=height,
                allow_privileged_trust=False,
            )
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "panel": panel,
        }

    @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    def panel_show(
        panel_id: str,
        placement: PanelPlacement = "beside_pill",
        bounds: dict[str, int] | None = None,
        focus: bool = False,
    ) -> dict[str, object]:
        """Show a registered dynamic panel without stealing focus by default (`focus=False`)."""
        binding, manager = _require_panel_manager()
        try:
            panel = manager.show(
                panel_id,
                placement=placement,
                bounds=bounds,
                focus=focus,
            )
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "panel": panel,
        }

    @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    def panel_hide(
        panel_id: str,
        minimized: bool = False,
    ) -> dict[str, object]:
        """Hide a dynamic panel while keeping its backing subscription or process warm."""
        binding, manager = _require_panel_manager()
        try:
            panel = manager.hide(panel_id, minimized=minimized)
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "panel": panel,
        }

    @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
    def panel_update(
        panel_id: str,
        title: str | None = None,
        spec: dict[str, Any] | None = None,
        cursor: str | None = None,
        payload: dict[str, Any] | None = None,
        evidence_identity: dict[str, Any] | None = None,
        trust_state: TrustState | None = None,
    ) -> dict[str, object]:
        """Update a panel's view spec, cursor, payload, or bound evidence digests in place."""
        binding, manager = _require_panel_manager()
        try:
            panel = manager.update(
                panel_id,
                title=title,
                spec=spec,
                cursor=cursor,
                payload=payload,
                evidence_identity=evidence_identity,
                trust_state=trust_state,
                allow_privileged_trust=False,
            )
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "panel": panel,
        }

    @server.tool(annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def panel_snapshot(
        panel_id: str,
        include_png: bool = True,
        include_image: bool = False,
    ) -> CallToolResult:
        """Capture a redacted panel state snapshot, PNG artifact, and optional MCP image (read-only)."""
        binding, manager = _require_panel_manager()
        try:
            snap = manager.snapshot(panel_id, include_png=include_png)
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        payload: dict[str, Any] = {
            "run": client.run,
            "binding_id": binding.binding_id,
            **snap,
        }
        content: list[TextContent | ImageContent] = [
            TextContent(
                type="text",
                text=json.dumps(payload, ensure_ascii=False),
            )
        ]
        if include_image:
            raw_path = payload.get("screenshot_path") or payload.get("snapshot_png_path")
            if isinstance(raw_path, str) and raw_path:
                png_file = Path(raw_path)
                if png_file.is_file():
                    png_bytes = png_file.read_bytes()
                    validate_png_bytes(png_bytes, max_bytes=DEFAULT_MAX_SCREENSHOT_BYTES)
                    content.append(
                        ImageContent(
                            type="image",
                            mimeType="image/png",
                            data=base64.b64encode(png_bytes).decode("ascii"),
                        )
                    )
        return CallToolResult(
            content=content,
            structuredContent=payload,
            isError=False,
        )

    @server.tool(annotations=_READ_ONLY_TOOL_ANNOTATIONS)
    def panel_screenshot(
        panel_id: str | None = None,
        overview: bool = False,
        include_image: bool = True,
        include_retired: bool = False,
        max_bytes: int = DEFAULT_MAX_SCREENSHOT_BYTES,
    ) -> CallToolResult:
        """Capture a visual PNG screenshot + structured status for one panel or all panels (read-only)."""
        binding, manager = _require_panel_manager()
        try:
            use_overview = bool(overview) or panel_id is None or not str(panel_id).strip()
            if use_overview:
                panels = manager.list_panels(include_retired=include_retired)
                shot = capture_multiplexer_overview_screenshot(
                    manager.state_dir,
                    panels,
                    max_bytes=max_bytes,
                )
                any_stale = any(bool(p.get("stale")) for p in panels)
                stale_reason = next(
                    (
                        p.get("invalidation_reason")
                        for p in panels
                        if p.get("stale") and p.get("invalidation_reason")
                    ),
                    "target_changed" if any_stale else None,
                )
                status_payload: dict[str, Any] = {
                    "run": client.run,
                    "binding_id": binding.binding_id,
                    "overview": True,
                    "panel_id": None,
                    "kind": "overview",
                    "visibility": "overview",
                    "status": "overview",
                    "trust_state": None,
                    "stale": any_stale,
                    "invalidated_reason": stale_reason,
                    "invalidation_reason": stale_reason,
                    "panel_count": len(panels),
                    "panels": [
                        {
                            "panel_id": p["panel_id"],
                            "title": p["title"],
                            "kind": p["kind"],
                            "visibility": p["visibility"],
                            "status": p["status"],
                            "trust_state": p["trust_state"],
                            "stale": bool(p["stale"]),
                            "invalidated_reason": p.get("invalidation_reason"),
                        }
                        for p in panels
                    ],
                    "screenshot_path": shot.path,
                    "screenshot_sha256": shot.sha256,
                    "width": shot.width,
                    "height": shot.height,
                    "byte_size": shot.byte_size,
                    "source_mode": shot.source_mode,
                    "derived_local_descriptor": shot.descriptor,
                }
            else:
                clean_id = str(panel_id).strip()
                panel = manager.poll_panel(clean_id)
                child_state: dict[str, Any] | None = None
                if panel["kind"] == "rune_app" and panel["status"] == "active":
                    channel = manager.panel_channel(panel["panel_id"])
                    if channel is not None:
                        if channel.last_frame_seq == 0:
                            channel.wait_for_frame(min_seq=1, timeout=LIMITS.panel_read_seconds)
                        with channel._lock:
                            child_state = dict(channel.child_state)
                shot = capture_panel_screenshot(
                    manager.state_dir,
                    panel,
                    child_state=child_state,
                    composite_header=True,
                    max_bytes=max_bytes,
                )
                status_payload = {
                    "run": client.run,
                    "binding_id": binding.binding_id,
                    "overview": False,
                    "panel_id": panel["panel_id"],
                    "title": panel["title"],
                    "kind": panel["kind"],
                    "owner_role": panel["owner_role"],
                    "visibility": panel["visibility"],
                    "status": panel["status"],
                    "trust_state": panel["trust_state"],
                    "stale": bool(panel["stale"]),
                    "invalidated_reason": panel.get("invalidation_reason"),
                    "invalidation_reason": panel.get("invalidation_reason"),
                    "invalidated_targets": list(panel.get("invalidated_targets") or []),
                    "exit_code": panel.get("exit_code"),
                    "screenshot_path": shot.path,
                    "screenshot_sha256": shot.sha256,
                    "width": shot.width,
                    "height": shot.height,
                    "byte_size": shot.byte_size,
                    "source_mode": shot.source_mode,
                    "derived_local_descriptor": shot.descriptor,
                }
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        content: list[TextContent | ImageContent] = [
            TextContent(
                type="text",
                text=json.dumps(status_payload, ensure_ascii=False),
            )
        ]
        if include_image:
            content.append(
                ImageContent(
                    type="image",
                    mimeType="image/png",
                    data=shot.base64_png,
                )
            )
        return CallToolResult(
            content=content,
            structuredContent=status_payload,
            isError=False,
        )

    @server.tool(structured_output=True, annotations=_DESTRUCTIVE_IDEMPOTENT_TOOL_ANNOTATIONS)
    def panel_retire(panel_id: str) -> dict[str, object]:
        """Stop any supervised child process, remove surface files, and retire the panel."""
        binding, manager = _require_panel_manager()
        try:
            panel = manager.retire(panel_id)
        except PanelMuxError as error:
            raise ValueError(f"{error.code}: {error}") from error
        require_active_binding(client)
        return {
            "run": client.run,
            "binding_id": binding.binding_id,
            "panel": panel,
        }

    if structured_verifier:
        from . import draft_verifier

        @server.tool(structured_output=True, annotations=_IDEMPOTENT_WRITE_TOOL_ANNOTATIONS)
        async def verify_draft(request: dict[str, object]) -> dict[str, object]:
            """Verify a dated draft and wait for its revision-bound Advisor receipt."""
            check_binding()
            result = await asyncio.to_thread(
                draft_verifier.verify_bound_draft, client, workspace, request
            )
            check_binding()
            enqueue_verifier_result(client, result)
            check_binding()
            return result

    return server


def _serve_bound_run(
    client: Client,
    workspace: Path,
    provider: Provider,
    selected: list[Role],
    revision: str,
    structured_verifier: bool,
) -> None:
    server = build_server(
        client, workspace, provider, selected, revision, structured_verifier
    )
    server.run(transport="stdio")


def review_result_for(
    client: Client,
    identity: str,
    role: Role,
    *,
    request_id: str | None = None,
    target_turn: str | None = None,
    draft_revision: str | None = None,
    evidence_refs: Sequence[dict[str, Any] | str] = (),
    enqueue_outbox: bool = True,
) -> dict[str, object]:
    """Read the native outcome and notices tied to one admitted review."""
    initial = require_active_binding(client)
    receipt = client.send("get_input_result", id=identity)
    result = receipt["result"]
    deliveries = []
    journal_evidence: list[dict[str, Any]] = []
    outcome = None
    observed_provider = None
    usage = None
    failure = None
    if result is not None:
        for event in events(client, after=receipt["input"]["message_seq"]):
            if event["turn"] != identity:
                continue
            if event["kind"] == "turn.finished":
                finished = event["payload"]
                if finished["role"] != role:
                    raise ValueError("Review finished under a different side role")
                outcome = finished["outcome"]
                observed_provider = finished["provider"]
                counts = finished.get("usage")
                if isinstance(counts, dict):
                    observed = {
                        key: value
                        for key in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens")
                        if type(value := counts.get(key)) is int and value >= 0
                    }
                    usage = observed or None
                if fault := finished.get("fault"):
                    failure = {
                        key: fault[key] for key in ("code", "stage", "retryable")
                    }
                break
            if event["kind"] == "agent.notice" and event["payload"]["from"] == role:
                deliveries.append(
                    {"seq": event["seq"], "text": event["payload"]["text"]}
                )
            elif event["kind"] == "memory.read.recorded":
                payload = event.get("payload")
                if isinstance(payload, dict) and payload.get("role") == role:
                    ref = {
                        key: payload[key]
                        for key in ("id", "scope", "commit", "sha256")
                        if payload.get(key) is not None
                    }
                    if ref:
                        journal_evidence.append({"kind": "memory.read", **ref})
        if outcome is None:
            raise ValueError("Persisted review result is missing its finished event")

    if require_active_binding(client) != initial:
        raise BindingConflict("Review binding changed before completion")
    if (
        enqueue_outbox
        and role == "advisor"
        and outcome == {"kind": "completed"}
        and deliveries
        and _client_run_dir(client) is not None
    ):
        body = "\n".join(row["text"] for row in deliveries)
        summary = deliveries[0]["text"].splitlines()[0].strip() if deliveries[0]["text"].strip() else body
        combined_refs: list[dict[str, Any] | str] = [*evidence_refs, *journal_evidence]
        resolved_request_id = (
            request_id if request_id is not None else _request_id_from_identity(identity, role)
        )
        _append_outbox_if_active(
            client,
            request_id=resolved_request_id,
            summary=summary,
            body=body,
            target_turn=target_turn if target_turn is not None else identity,
            draft_revision=draft_revision,
            evidence_refs=combined_refs,
        )

    if require_active_binding(client) != initial:
        raise BindingConflict("Review binding changed during delivery")
    return {
        "run": client.run,
        "receipt": receipt["input"],
        "outcome": outcome,
        "provider": observed_provider,
        "usage": usage,
        "failure": failure,
        "deliveries": deliveries,
    }
