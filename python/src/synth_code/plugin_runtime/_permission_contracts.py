"""Pure permission contracts, consent previews, narrow-only policies, and redaction (SUB-591)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Generic, TypeVar

__all__ = (
    "BudgetLimit",
    "CapabilityHandle",
    "ComputeExposure",
    "ConsentPreview",
    "ConsentReviewError",
    "DecisionCode",
    "DecisionReceipt",
    "DispatchChannel",
    "DispatchDeniedError",
    "DispatchRequest",
    "DispatchResult",
    "GrantBinding",
    "NetworkPolicy",
    "PermissionContractError",
    "PermissionScope",
    "PolicyExtension",
    "PolicyWideningRefused",
    "RuntimeGrant",
    "WideningReviewRequiredError",
    "apply_policy_extensions",
    "build_consent_preview",
    "canonical_path",
    "canonical_preview_digest",
    "find_widening_changes",
    "non_empty",
    "path_contained_in_any",
    "redact_detail",
)

T = TypeVar("T")

_SECRET_REF_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.:/-]{0,127}$")
_RAW_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"sk-[A-Za-z0-9_-]{8,}")),
    ("github_token", re.compile(r"(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{10,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)),
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("pem_block", re.compile(r"-----BEGIN [A-Z ]+-----")),
    (
        "kv_secret",
        re.compile(
            r"(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s,'\";]{4,}['\"]?",
            re.IGNORECASE,
        ),
    ),
)


class DispatchChannel(StrEnum):
    DIRECT = "direct"
    DEFERRED_TRIGGER = "deferred_trigger"
    MCP_CALL = "mcp_call"
    CLIENT_RPC = "client_rpc"
    TOOL_CALL = "tool_call"


class DecisionCode(StrEnum):
    ALLOWED = "allowed"
    DENIED_NO_GRANT = "denied_no_grant"
    DENIED_GRANT_REVOKED = "denied_grant_revoked"
    DENIED_HANDLE_REVOKED = "denied_handle_revoked"
    DENIED_REVISION_MISMATCH = "denied_revision_mismatch"
    DENIED_PROJECT_MISMATCH = "denied_project_mismatch"
    DENIED_CROSS_PROJECT_READ = "denied_cross_project_read"
    DENIED_CROSS_PROJECT_WRITE = "denied_cross_project_write"
    DENIED_ROLE_MISMATCH = "denied_role_mismatch"
    DENIED_SESSION_MISMATCH = "denied_session_mismatch"
    DENIED_ACTION_MISMATCH = "denied_action_mismatch"
    DENIED_STALE_APPROVAL = "denied_stale_approval"
    DENIED_GRANT_EXPIRED = "denied_grant_expired"
    DENIED_SESSION_CANCELLED = "denied_session_cancelled"
    DENIED_BUDGET_EXCEEDED = "denied_budget_exceeded"
    DENIED_NETWORK_FORBIDDEN = "denied_network_forbidden"
    DENIED_SECRET_REF_FORBIDDEN = "denied_secret_ref_forbidden"
    DENIED_TOOL_FORBIDDEN = "denied_tool_forbidden"
    DENIED_RECIPIENT_FORBIDDEN = "denied_recipient_forbidden"
    DENIED_COMPUTE_FORBIDDEN = "denied_compute_forbidden"
    DENIED_POLICY_WIDENING = "denied_policy_widening"
    DENIED_ISOLATION_UNAVAILABLE = "denied_isolation_unavailable"
    DENIED_ISOLATION_VIOLATION = "denied_isolation_violation"


class PermissionContractError(ValueError):
    """Invalid grant, scope, binding, or secret reference declaration."""


class PolicyWideningRefused(PermissionError):
    """Raised whenever a policy extension attempts to widen a grant."""

    def __init__(self, policy_id: str, widening_reasons: tuple[str, ...]) -> None:
        self.policy_id = policy_id
        self.widening_reasons = widening_reasons
        super().__init__(f"policy_widening_refused({policy_id}): {', '.join(widening_reasons)}")


class ConsentReviewError(PermissionError):
    """Raised when consent preview digest does not match the grant."""


class WideningReviewRequiredError(ConsentReviewError):
    """Raised when a widening change or revision update lacks explicit re-review."""

    def __init__(self, widening_reasons: tuple[str, ...]) -> None:
        self.widening_reasons = widening_reasons
        super().__init__(f"widening_review_required: {', '.join(widening_reasons)}")


class DispatchDeniedError(PermissionError):
    """Raised on denied dispatch when raise_on_deny=True."""

    def __init__(self, receipt: DecisionReceipt) -> None:
        self.receipt = receipt
        super().__init__(f"{receipt.code.value}: {receipt.detail}")


def canonical_path(raw: str | Path) -> str:
    if not isinstance(raw, (str, Path)) or not str(raw).strip():
        raise PermissionContractError(f"path must be a non-empty path string, got {raw!r}")
    return str(Path(raw).expanduser().resolve(strict=False))


def non_empty(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PermissionContractError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_secret_ref(ref: str) -> str:
    if not isinstance(ref, str) or _SECRET_REF_RE.fullmatch(ref) is None:
        raise PermissionContractError(f"invalid secret reference name: {ref!r}")
    for kind, pattern in _RAW_SECRET_PATTERNS:
        if pattern.search(ref):
            raise PermissionContractError(
                f"secret_refs must contain reference names only, never raw secret material ({kind})"
            )
    return ref


def redact_detail(
    text: str, *, extra_secrets: Collection[str] = ()
) -> tuple[str, tuple[str, ...]]:
    """Redact raw secrets and token patterns from operator/audit receipt text."""
    redacted = text
    categories: list[str] = []
    for secret in extra_secrets:
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
            if "explicit_secret" not in categories:
                categories.append("explicit_secret")
    for kind, pattern in _RAW_SECRET_PATTERNS:
        if pattern.search(redacted):
            redacted = pattern.sub("[REDACTED]", redacted)
            if kind not in categories:
                categories.append(kind)
    return redacted, tuple(categories)


def path_contained_in_any(candidate: str, roots: Collection[str]) -> bool:
    cand_path = Path(candidate).resolve(strict=False)
    for root in roots:
        root_path = Path(root).resolve(strict=False)
        if cand_path == root_path or cand_path.is_relative_to(root_path):
            return True
    return False


@dataclass(frozen=True, slots=True)
class GrantBinding:
    """Exact 6-tuple authority anchor for every runtime grant."""

    package_id: str
    package_revision: str
    project_root: str
    role: str
    session_id: str
    action: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "package_id", non_empty(self.package_id, "package_id"))
        object.__setattr__(self, "package_revision", non_empty(self.package_revision, "package_revision"))
        object.__setattr__(self, "project_root", canonical_path(self.project_root))
        object.__setattr__(self, "role", non_empty(self.role, "role"))
        object.__setattr__(self, "session_id", non_empty(self.session_id, "session_id"))
        object.__setattr__(self, "action", non_empty(self.action, "action"))

    def key_without_revision(self) -> tuple[str, str, str, str, str]:
        return (self.package_id, self.project_root, self.role, self.session_id, self.action)


@dataclass(frozen=True, slots=True)
class NetworkPolicy:
    enabled: bool = False
    allowed_hosts: frozenset[str] = frozenset()
    allow_all_hosts: bool = False

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.allow_all_hosts) is not bool:
            raise PermissionContractError("network policy flags must be bool")
        normalized = frozenset(h.strip().lower() for h in self.allowed_hosts if h and h.strip())
        object.__setattr__(self, "allowed_hosts", normalized)
        if not self.enabled and (self.allow_all_hosts or self.allowed_hosts):
            raise PermissionContractError("disabled network policy cannot allow hosts")


@dataclass(frozen=True, slots=True)
class ComputeExposure:
    enabled: bool = False
    allow_subprocess: bool = False
    allow_docker: bool = False
    allow_build_lane: bool = False
    max_concurrent_jobs: int = 0
    max_seeds: int = 0
    max_steps: int = 0

    def __post_init__(self) -> None:
        for name in ("enabled", "allow_subprocess", "allow_docker", "allow_build_lane"):
            if type(getattr(self, name)) is not bool:
                raise PermissionContractError(f"compute.{name} must be bool")
        for name in ("max_concurrent_jobs", "max_seeds", "max_steps"):
            val = getattr(self, name)
            if type(val) is not int or val < 0:
                raise PermissionContractError(f"compute.{name} must be non-negative int")


@dataclass(frozen=True, slots=True)
class BudgetLimit:
    max_spend_usd_micros: int = 0
    max_calls: int | None = None
    max_tokens: int | None = None

    def __post_init__(self) -> None:
        if type(self.max_spend_usd_micros) is not int or self.max_spend_usd_micros < 0:
            raise PermissionContractError("max_spend_usd_micros must be non-negative int")
        if self.max_calls is not None and (type(self.max_calls) is not int or self.max_calls < 0):
            raise PermissionContractError("max_calls must be non-negative int or None")
        if self.max_tokens is not None and (type(self.max_tokens) is not int or self.max_tokens < 0):
            raise PermissionContractError("max_tokens must be non-negative int or None")


@dataclass(frozen=True, slots=True)
class PermissionScope:
    read_roots: frozenset[str] = frozenset()
    write_roots: frozenset[str] = frozenset()
    network: NetworkPolicy = field(default_factory=NetworkPolicy)
    secret_refs: frozenset[str] = frozenset()
    tools: frozenset[str] = frozenset()
    message_recipients: frozenset[str] = frozenset()
    compute: ComputeExposure = field(default_factory=ComputeExposure)
    budget: BudgetLimit = field(default_factory=BudgetLimit)

    def __post_init__(self) -> None:
        object.__setattr__(self, "read_roots", frozenset(canonical_path(p) for p in self.read_roots))
        object.__setattr__(self, "write_roots", frozenset(canonical_path(p) for p in self.write_roots))
        object.__setattr__(
            self, "secret_refs", frozenset(_validate_secret_ref(ref) for ref in self.secret_refs)
        )
        object.__setattr__(self, "tools", frozenset(non_empty(t, "tool") for t in self.tools))
        object.__setattr__(
            self,
            "message_recipients",
            frozenset(non_empty(r, "message_recipient") for r in self.message_recipients),
        )


def find_widening_changes(baseline: PermissionScope, candidate: PermissionScope) -> tuple[str, ...]:
    """Return every dimension where candidate is strictly wider than baseline."""
    reasons: list[str] = []
    for root in sorted(candidate.read_roots):
        if not path_contained_in_any(root, baseline.read_roots):
            reasons.append(f"read_root_widened:{root}")
    for root in sorted(candidate.write_roots):
        if not path_contained_in_any(root, baseline.write_roots):
            reasons.append(f"write_root_widened:{root}")

    if candidate.network.enabled and not baseline.network.enabled:
        reasons.append("network_enabled")
    if candidate.network.allow_all_hosts and not baseline.network.allow_all_hosts:
        reasons.append("network_allow_all_hosts")
    if candidate.network.enabled and not baseline.network.allow_all_hosts:
        for host in sorted(candidate.network.allowed_hosts - baseline.network.allowed_hosts):
            reasons.append(f"network_host_added:{host}")

    for ref in sorted(candidate.secret_refs - baseline.secret_refs):
        reasons.append(f"secret_ref_added:{ref}")
    for tool in sorted(candidate.tools - baseline.tools):
        reasons.append(f"tool_added:{tool}")
    for recipient in sorted(candidate.message_recipients - baseline.message_recipients):
        reasons.append(f"recipient_added:{recipient}")

    for flag in ("enabled", "allow_subprocess", "allow_docker", "allow_build_lane"):
        if getattr(candidate.compute, flag) and not getattr(baseline.compute, flag):
            reasons.append(f"compute_{flag}_enabled")
    for cap in ("max_concurrent_jobs", "max_seeds", "max_steps"):
        if getattr(candidate.compute, cap) > getattr(baseline.compute, cap):
            reasons.append(f"compute_{cap}_increased")

    if candidate.budget.max_spend_usd_micros > baseline.budget.max_spend_usd_micros:
        reasons.append("budget_spend_increased")
    if baseline.budget.max_calls is not None and (
        candidate.budget.max_calls is None or candidate.budget.max_calls > baseline.budget.max_calls
    ):
        reasons.append("budget_calls_increased")
    if baseline.budget.max_tokens is not None and (
        candidate.budget.max_tokens is None or candidate.budget.max_tokens > baseline.budget.max_tokens
    ):
        reasons.append("budget_tokens_increased")

    return tuple(reasons)


@dataclass(frozen=True, slots=True)
class ConsentPreview:
    """Explicit pre-consent permission preview; never carries raw secret values."""

    binding: GrantBinding
    read_roots: tuple[str, ...]
    write_roots: tuple[str, ...]
    network: NetworkPolicy
    secret_refs: tuple[str, ...]
    tools: tuple[str, ...]
    message_recipients: tuple[str, ...]
    compute: ComputeExposure
    budget: BudgetLimit
    preview_digest: str
    widening_from_previous: tuple[str, ...] = ()
    requires_re_review: bool = False


def canonical_preview_digest(binding: GrantBinding, scope: PermissionScope) -> str:
    payload = {
        "binding": {
            "package_id": binding.package_id,
            "package_revision": binding.package_revision,
            "project_root": binding.project_root,
            "role": binding.role,
            "session_id": binding.session_id,
            "action": binding.action,
        },
        "scope": {
            "read_roots": sorted(scope.read_roots),
            "write_roots": sorted(scope.write_roots),
            "network": {
                "enabled": scope.network.enabled,
                "allowed_hosts": sorted(scope.network.allowed_hosts),
                "allow_all_hosts": scope.network.allow_all_hosts,
            },
            "secret_refs": sorted(scope.secret_refs),
            "tools": sorted(scope.tools),
            "message_recipients": sorted(scope.message_recipients),
            "compute": {
                "enabled": scope.compute.enabled,
                "allow_subprocess": scope.compute.allow_subprocess,
                "allow_docker": scope.compute.allow_docker,
                "allow_build_lane": scope.compute.allow_build_lane,
                "max_concurrent_jobs": scope.compute.max_concurrent_jobs,
                "max_seeds": scope.compute.max_seeds,
                "max_steps": scope.compute.max_steps,
            },
            "budget": {
                "max_spend_usd_micros": scope.budget.max_spend_usd_micros,
                "max_calls": scope.budget.max_calls,
                "max_tokens": scope.budget.max_tokens,
            },
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def build_consent_preview(
    binding: GrantBinding,
    scope: PermissionScope,
    *,
    previous: ConsentPreview | RuntimeGrant | None = None,
    forbidden_secret_values: Collection[str] = (),
) -> ConsentPreview:
    """Build an immutable consent preview and detect any widening diff vs a prior grant."""
    for raw_val in forbidden_secret_values:
        if raw_val and any(raw_val in ref for ref in scope.secret_refs):
            raise PermissionContractError("consent preview cannot include raw secret values")

    widening: list[str] = []
    if previous is not None:
        prev_binding = previous.binding
        prev_scope = (
            previous.scope
            if isinstance(previous, RuntimeGrant)
            else PermissionScope(
                read_roots=frozenset(previous.read_roots),
                write_roots=frozenset(previous.write_roots),
                network=previous.network,
                secret_refs=frozenset(previous.secret_refs),
                tools=frozenset(previous.tools),
                message_recipients=frozenset(previous.message_recipients),
                compute=previous.compute,
                budget=previous.budget,
            )
        )
        if binding.package_revision != prev_binding.package_revision:
            widening.append(
                f"package_revision_changed:{prev_binding.package_revision}->{binding.package_revision}"
            )
        if binding.project_root != prev_binding.project_root:
            widening.append("project_root_changed")
        if binding.role != prev_binding.role:
            widening.append("role_changed")
        if binding.action != prev_binding.action:
            widening.append("action_changed")
        widening.extend(find_widening_changes(prev_scope, scope))

    return ConsentPreview(
        binding=binding,
        read_roots=tuple(sorted(scope.read_roots)),
        write_roots=tuple(sorted(scope.write_roots)),
        network=scope.network,
        secret_refs=tuple(sorted(scope.secret_refs)),
        tools=tuple(sorted(scope.tools)),
        message_recipients=tuple(sorted(scope.message_recipients)),
        compute=scope.compute,
        budget=scope.budget,
        preview_digest=canonical_preview_digest(binding, scope),
        widening_from_previous=tuple(widening),
        requires_re_review=bool(widening),
    )


@dataclass(frozen=True, slots=True)
class RuntimeGrant:
    grant_id: str
    binding: GrantBinding
    scope: PermissionScope
    consent_digest: str
    approved_by: str
    expires_at_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "grant_id", non_empty(self.grant_id, "grant_id"))
        object.__setattr__(self, "consent_digest", non_empty(self.consent_digest, "consent_digest"))
        object.__setattr__(self, "approved_by", non_empty(self.approved_by, "approved_by"))


@dataclass(frozen=True, slots=True)
class CapabilityHandle:
    handle_id: str
    grant_id: str
    binding: GrantBinding


@dataclass(frozen=True, slots=True)
class PolicyExtension:
    """Extension hook that may narrow a grant's PermissionScope only."""

    policy_id: str
    narrow: Callable[[RuntimeGrant, DispatchRequest | None], PermissionScope]

    def __post_init__(self) -> None:
        object.__setattr__(self, "policy_id", non_empty(self.policy_id, "policy_id"))


def apply_policy_extensions(
    grant: RuntimeGrant,
    policies: Sequence[PolicyExtension],
    *,
    request: DispatchRequest | None = None,
) -> PermissionScope:
    """Apply policy extensions in order; raise PolicyWideningRefused on any widening attempt."""
    effective = grant.scope
    for policy in policies:
        proposed = policy.narrow(grant, request)
        if not isinstance(proposed, PermissionScope):
            raise PermissionContractError(
                f"policy {policy.policy_id!r} must return PermissionScope, got {type(proposed).__name__}"
            )
        widened = find_widening_changes(effective, proposed)
        if widened:
            raise PolicyWideningRefused(policy.policy_id, widened)
        effective = proposed
    return effective


@dataclass(frozen=True, slots=True)
class DispatchRequest:
    dispatch_id: str
    channel: DispatchChannel
    package_id: str
    package_revision: str
    project_root: str
    role: str
    session_id: str
    action: str
    grant_id: str | None = None
    handle_id: str | None = None
    approval_digest: str | None = None
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    network_hosts: tuple[str, ...] = ()
    secret_refs: tuple[str, ...] = ()
    tool_name: str | None = None
    message_recipient: str | None = None
    requested_compute: ComputeExposure | None = None
    estimated_spend_usd_micros: int = 0
    estimated_tokens: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "dispatch_id", non_empty(self.dispatch_id, "dispatch_id"))
        if not isinstance(self.channel, DispatchChannel):
            raise PermissionContractError("channel must be DispatchChannel")
        object.__setattr__(self, "package_id", non_empty(self.package_id, "package_id"))
        object.__setattr__(self, "package_revision", non_empty(self.package_revision, "package_revision"))
        object.__setattr__(self, "project_root", canonical_path(self.project_root))
        object.__setattr__(self, "role", non_empty(self.role, "role"))
        object.__setattr__(self, "session_id", non_empty(self.session_id, "session_id"))
        object.__setattr__(self, "action", non_empty(self.action, "action"))
        if type(self.estimated_spend_usd_micros) is not int or self.estimated_spend_usd_micros < 0:
            raise PermissionContractError("estimated_spend_usd_micros must be non-negative int")
        if type(self.estimated_tokens) is not int or self.estimated_tokens < 0:
            raise PermissionContractError("estimated_tokens must be non-negative int")


@dataclass(frozen=True, slots=True)
class DecisionReceipt:
    receipt_id: str
    dispatch_id: str
    channel: DispatchChannel
    allowed: bool
    code: DecisionCode
    package_id: str
    package_revision: str
    project_root: str
    role: str
    session_id: str
    action: str
    detail: str
    redacted_fields: tuple[str, ...]
    external_effect_executed: bool
    charged_usd_micros: int
    timestamp_s: float

    def __post_init__(self) -> None:
        if not self.allowed and (self.external_effect_executed or self.charged_usd_micros != 0):
            raise PermissionContractError(
                "denied decision receipts must never record an external effect or charge"
            )


@dataclass(frozen=True, slots=True)
class DispatchResult(Generic[T]):
    receipt: DecisionReceipt
    value: T | None = None
