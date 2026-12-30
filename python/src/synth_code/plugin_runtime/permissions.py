"""Runtime-enforced plugin and role permission enforcer (SUB-591)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Collection
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TypeVar

from ._permission_contracts import (
    BudgetLimit,
    CapabilityHandle,
    ComputeExposure,
    ConsentPreview,
    ConsentReviewError,
    DecisionCode,
    DecisionReceipt,
    DispatchChannel,
    DispatchDeniedError,
    DispatchRequest,
    DispatchResult,
    GrantBinding,
    NetworkPolicy,
    PermissionContractError,
    PermissionScope,
    PolicyExtension,
    PolicyWideningRefused,
    RuntimeGrant,
    WideningReviewRequiredError,
    apply_policy_extensions,
    build_consent_preview,
    canonical_path,
    canonical_preview_digest,
    find_widening_changes,
    non_empty,
    path_contained_in_any,
    redact_detail,
)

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
    "PermissionEnforcer",
    "PermissionScope",
    "PolicyExtension",
    "PolicyWideningRefused",
    "RuntimeGrant",
    "WideningReviewRequiredError",
    "apply_policy_extensions",
    "build_consent_preview",
    "find_widening_changes",
    "redact_detail",
)

T = TypeVar("T")


@dataclass(slots=True)
class _BudgetLedger:
    spent_usd_micros: int = 0
    calls: int = 0
    tokens: int = 0


class PermissionEnforcer:
    """Trusted runtime authority for grants, policy narrowing, redaction, and dispatch re-checks."""

    def __init__(self) -> None:
        self._grants: dict[str, RuntimeGrant] = {}
        self._revoked_grants: dict[str, str] = {}
        self._handles: dict[str, CapabilityHandle] = {}
        self._issued_against: dict[str, RuntimeGrant] = {}
        self._revoked_handles: dict[str, str] = {}
        self._policies: list[PolicyExtension] = []
        self._active_revisions: dict[str, str] = {}
        self._cancelled_sessions: dict[str, str] = {}
        self._cancelled_dispatches: dict[str, str] = {}
        self._ledgers: dict[str, _BudgetLedger] = {}
        self._receipts: list[DecisionReceipt] = []

    @property
    def receipts(self) -> tuple[DecisionReceipt, ...]:
        return tuple(self._receipts)

    def spent_usd_micros(self, grant_id: str) -> int:
        ledger = self._ledgers.get(grant_id)
        return 0 if ledger is None else ledger.spent_usd_micros

    def call_count(self, grant_id: str) -> int:
        ledger = self._ledgers.get(grant_id)
        return 0 if ledger is None else ledger.calls

    def register_policy_extension(self, policy: PolicyExtension) -> None:
        self._policies.append(policy)

    def set_active_package_revision(self, package_id: str, revision: str) -> None:
        self._active_revisions[non_empty(package_id, "package_id")] = non_empty(revision, "revision")

    def register_grant(
        self,
        grant: RuntimeGrant,
        *,
        preview: ConsentPreview,
        re_reviewed: bool = False,
    ) -> RuntimeGrant:
        expected_digest = canonical_preview_digest(grant.binding, grant.scope)
        if preview.preview_digest != expected_digest or grant.consent_digest != preview.preview_digest:
            raise ConsentReviewError(
                f"consent digest mismatch for grant {grant.grant_id!r}; fresh preview required"
            )

        if grant.grant_id in self._revoked_grants:
            raise PermissionContractError("revoked grant identifiers cannot be reused")
        existing = self._grants.get(grant.grant_id)
        if existing is not None and existing.binding.key_without_revision() != grant.binding.key_without_revision():
            raise PermissionContractError("grant identifier belongs to a different binding")
        prior = self._find_prior_grant(grant.binding)
        if prior is not None:
            widening: list[str] = []
            if grant.binding.package_revision != prior.binding.package_revision:
                widening.append(
                    f"package_revision_changed:{prior.binding.package_revision}->{grant.binding.package_revision}"
                )
            widening.extend(find_widening_changes(prior.scope, grant.scope))
            if widening and not (re_reviewed and preview.requires_re_review):
                raise WideningReviewRequiredError(tuple(widening))

        if prior is not None and prior is not grant:
            if prior.grant_id != grant.grant_id:
                self.revoke_grant(prior.grant_id, reason="superseded")
            else:
                for handle in self._handles.values():
                    if handle.grant_id == prior.grant_id:
                        self.revoke_handle(handle.handle_id, reason="superseded")
        self._grants[grant.grant_id] = grant
        self._ledgers.setdefault(grant.grant_id, _BudgetLedger())
        if prior is not None and prior.binding.package_revision != grant.binding.package_revision:
            self.set_active_package_revision(grant.binding.package_id, grant.binding.package_revision)
        else:
            self._active_revisions.setdefault(grant.binding.package_id, grant.binding.package_revision)
        return grant

    def issue_handle(self, grant_id: str, *, handle_id: str | None = None) -> CapabilityHandle:
        grant = self._grants.get(grant_id)
        if grant is None or grant_id in self._revoked_grants:
            raise PermissionContractError(f"cannot issue handle for unavailable grant {grant_id!r}")
        resolved_id = handle_id or f"hdl-{uuid.uuid4().hex[:12]}"
        handle = CapabilityHandle(handle_id=resolved_id, grant_id=grant_id, binding=grant.binding)
        self._handles[resolved_id] = handle
        self._issued_against[resolved_id] = grant
        return handle

    def is_current_handle(self, handle: CapabilityHandle) -> bool:
        """Check identity only. Every operation must still pass dispatch authorization."""
        return (
            self._handles.get(handle.handle_id) is handle
            and self._issued_against.get(handle.handle_id) is self._grants.get(handle.grant_id)
            and handle.handle_id not in self._revoked_handles
            and handle.grant_id not in self._revoked_grants
        )

    def revoke_grant(self, grant_id: str, *, reason: str = "owner_revoked") -> None:
        self._revoked_grants[grant_id] = reason
        for handle_id, handle in self._handles.items():
            if handle.grant_id == grant_id:
                self._revoked_handles[handle_id] = f"grant_revoked:{reason}"

    def revoke_handle(self, handle_id: str, *, reason: str = "handle_revoked") -> None:
        self._revoked_handles[handle_id] = reason

    def cancel_session(self, session_id: str, *, reason: str = "session_cancelled") -> None:
        self._cancelled_sessions[session_id] = reason

    def cancel_dispatch(self, dispatch_id: str, *, reason: str = "dispatch_cancelled") -> None:
        self._cancelled_dispatches[dispatch_id] = reason

    def effective_scope(
        self, grant_id: str, *, request: DispatchRequest | None = None
    ) -> PermissionScope:
        grant = self._grants.get(grant_id)
        if grant is None:
            raise PermissionContractError(f"unknown grant {grant_id!r}")
        return apply_policy_extensions(grant, self._policies, request=request)

    def evaluate(
        self,
        request: DispatchRequest,
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
    ) -> tuple[DecisionReceipt, RuntimeGrant | None, PermissionScope | None]:
        """Re-check every runtime permission constraint for one dispatch."""
        return self._evaluate(request, now_s, secret_values_to_redact, delivery=False)

    def dispatch_read(
        self, request: DispatchRequest, read: Callable[[], T], *, handle: CapabilityHandle,
        clock: Callable[[], float] | None = None,
    ) -> Callable[[], T | None]:
        """Deliver this read only while the same approved handle remains valid (SUB-1647)."""
        if not request.handle_id or not request.approval_digest or request.grant_id is not None:
            raise PermissionContractError("A retained read requires a handle and reviewed scope")
        if (
            request.write_paths
            or request.network_hosts
            or request.secret_refs
            or request.message_recipient
            or request.requested_compute
            or request.estimated_spend_usd_micros
            or request.estimated_tokens
        ):
            raise PermissionContractError("Only local, read-only projections can be retained")
        now = clock or time.time
        captured_at = now()

        def denied(receipt: DecisionReceipt) -> None:
            if receipt.allowed:
                receipt = replace(
                    receipt, allowed=False, code=DecisionCode.DENIED_HANDLE_REVOKED,
                    detail="retained read handle changed", external_effect_executed=False, charged_usd_micros=0,
                )
            self.record_receipt(receipt)

        if handle.handle_id != request.handle_id or not self.is_current_handle(handle):
            denied(self._evaluate(request, captured_at, (), delivery=True)[0])
            return lambda: None
        result = self.dispatch(request, read, now_s=captured_at)
        if not result.receipt.allowed:
            return lambda: None
        snapshot = deepcopy(result.value)
        latest = captured_at

        def deliver() -> T | None:
            nonlocal latest
            # An expired grant cannot become current after a clock adjustment.
            latest = max(latest, now())
            decision, _, _ = self._evaluate(request, latest, (), delivery=True)
            if not decision.allowed or not self.is_current_handle(handle):
                denied(decision)
                return None
            return deepcopy(snapshot)

        return deliver

    def _evaluate(
        self,
        request: DispatchRequest,
        now_s: float | None,
        secret_values_to_redact: Collection[str],
        *,
        delivery: bool,
    ) -> tuple[DecisionReceipt, RuntimeGrant | None, PermissionScope | None]:
        ts = time.time() if now_s is None else now_s

        def deny(code: DecisionCode, detail: str) -> tuple[DecisionReceipt, None, None]:
            clean, redacted = redact_detail(detail, extra_secrets=secret_values_to_redact)
            receipt = DecisionReceipt(
                receipt_id=f"dec-{uuid.uuid4().hex[:12]}",
                dispatch_id=request.dispatch_id,
                channel=request.channel,
                allowed=False,
                code=code,
                package_id=request.package_id,
                package_revision=request.package_revision,
                project_root=request.project_root,
                role=request.role,
                session_id=request.session_id,
                action=request.action,
                detail=clean,
                redacted_fields=redacted,
                external_effect_executed=False,
                charged_usd_micros=0,
                timestamp_s=ts,
            )
            return receipt, None, None

        if request.session_id in self._cancelled_sessions:
            return deny(
                DecisionCode.DENIED_SESSION_CANCELLED,
                f"session {request.session_id} cancelled ({self._cancelled_sessions[request.session_id]})",
            )
        if request.dispatch_id in self._cancelled_dispatches:
            return deny(
                DecisionCode.DENIED_SESSION_CANCELLED,
                f"dispatch {request.dispatch_id} cancelled ({self._cancelled_dispatches[request.dispatch_id]})",
            )

        grant, lookup_denial = self._resolve_grant_for_request(request, deny)
        if lookup_denial is not None or grant is None:
            return lookup_denial if lookup_denial is not None else deny(
                DecisionCode.DENIED_NO_GRANT, f"no active grant for {request.package_id}"
            )
        if grant.expires_at_s is not None and ts >= grant.expires_at_s:
            return deny(DecisionCode.DENIED_GRANT_EXPIRED, f"grant {grant.grant_id} expired")

        binding_denial = self._check_binding(grant, request, deny)
        if binding_denial is not None:
            return binding_denial

        try:
            effective = apply_policy_extensions(grant, self._policies, request=request)
        except PolicyWideningRefused as exc:
            return deny(DecisionCode.DENIED_POLICY_WIDENING, str(exc))

        resource_denial = self._check_resources(grant, effective, request, deny, delivery=delivery)
        if resource_denial is not None:
            return resource_denial

        receipt = DecisionReceipt(
            receipt_id=f"dec-{uuid.uuid4().hex[:12]}",
            dispatch_id=request.dispatch_id,
            channel=request.channel,
            allowed=True,
            code=DecisionCode.ALLOWED,
            package_id=request.package_id,
            package_revision=request.package_revision,
            project_root=request.project_root,
            role=request.role,
            session_id=request.session_id,
            action=request.action,
            detail=f"allowed by grant {grant.grant_id}",
            redacted_fields=(),
            external_effect_executed=False,
            charged_usd_micros=0,
            timestamp_s=ts,
        )
        return receipt, grant, effective

    def record_receipt(self, receipt: DecisionReceipt) -> DecisionReceipt:
        self._receipts.append(receipt)
        return receipt

    def dispatch(
        self,
        request: DispatchRequest,
        effect: Callable[[], T],
        *,
        now_s: float | None = None,
        secret_values_to_redact: Collection[str] = (),
        raise_on_deny: bool = False,
    ) -> DispatchResult[T]:
        """Re-check grant at dispatch; denied calls never run effect or incur charges."""
        receipt, grant, _effective = self.evaluate(
            request, now_s=now_s, secret_values_to_redact=secret_values_to_redact
        )
        if not receipt.allowed or grant is None:
            self._receipts.append(receipt)
            if raise_on_deny:
                raise DispatchDeniedError(receipt)
            return DispatchResult(receipt=receipt, value=None)

        ledger = self._ledgers.setdefault(grant.grant_id, _BudgetLedger())
        ledger.spent_usd_micros += request.estimated_spend_usd_micros
        ledger.calls += 1
        ledger.tokens += request.estimated_tokens
        value = effect()
        executed_receipt = replace(
            receipt,
            external_effect_executed=True,
            charged_usd_micros=request.estimated_spend_usd_micros,
        )
        self._receipts.append(executed_receipt)
        return DispatchResult(receipt=executed_receipt, value=value)

    def _resolve_grant_for_request(
        self,
        request: DispatchRequest,
        deny: Callable[[DecisionCode, str], tuple[DecisionReceipt, None, None]],
    ) -> tuple[RuntimeGrant | None, tuple[DecisionReceipt, None, None] | None]:
        if request.handle_id is not None:
            if request.handle_id in self._revoked_handles:
                return None, deny(
                    DecisionCode.DENIED_HANDLE_REVOKED,
                    f"handle {request.handle_id} revoked ({self._revoked_handles[request.handle_id]})",
                )
            handle = self._handles.get(request.handle_id)
            if handle is None:
                return None, deny(DecisionCode.DENIED_HANDLE_REVOKED, f"unknown handle {request.handle_id}")
            if handle.grant_id in self._revoked_grants:
                return None, deny(
                    DecisionCode.DENIED_GRANT_REVOKED,
                    f"grant {handle.grant_id} revoked ({self._revoked_grants[handle.grant_id]})",
                )
            grant = self._grants.get(handle.grant_id)
        elif request.grant_id is not None:
            if request.grant_id in self._revoked_grants:
                return None, deny(
                    DecisionCode.DENIED_GRANT_REVOKED,
                    f"grant {request.grant_id} revoked ({self._revoked_grants[request.grant_id]})",
                )
            grant = self._grants.get(request.grant_id)
        else:
            grant = self._match_grant(request)

        if grant is None:
            return None, deny(
                DecisionCode.DENIED_NO_GRANT,
                f"no active grant for {request.package_id} action={request.action} role={request.role}",
            )
        if grant.grant_id in self._revoked_grants:
            return None, deny(
                DecisionCode.DENIED_GRANT_REVOKED,
                f"grant {grant.grant_id} revoked ({self._revoked_grants[grant.grant_id]})",
            )
        return grant, None

    def _check_binding(
        self,
        grant: RuntimeGrant,
        request: DispatchRequest,
        deny: Callable[[DecisionCode, str], tuple[DecisionReceipt, None, None]],
    ) -> tuple[DecisionReceipt, None, None] | None:
        b = grant.binding
        if b.package_id != request.package_id:
            return deny(
                DecisionCode.DENIED_NO_GRANT,
                f"grant bound to package {b.package_id}, not {request.package_id}",
            )
        active_rev = self._active_revisions.get(request.package_id)
        if b.package_revision != request.package_revision or (
            active_rev is not None and active_rev != b.package_revision
        ):
            return deny(
                DecisionCode.DENIED_REVISION_MISMATCH,
                f"grant revision {b.package_revision} does not match request/active revision "
                f"{request.package_revision}/{active_rev}",
            )
        if b.project_root != request.project_root:
            return deny(
                DecisionCode.DENIED_PROJECT_MISMATCH,
                f"grant project_root {b.project_root} does not match {request.project_root}",
            )
        if b.role != request.role:
            return deny(DecisionCode.DENIED_ROLE_MISMATCH, f"grant role {b.role} != {request.role}")
        if b.session_id != request.session_id:
            return deny(
                DecisionCode.DENIED_SESSION_MISMATCH, f"grant session {b.session_id} != {request.session_id}"
            )
        if b.action != request.action:
            return deny(
                DecisionCode.DENIED_ACTION_MISMATCH, f"grant action {b.action} != {request.action}"
            )
        if request.approval_digest is not None and request.approval_digest != grant.consent_digest:
            return deny(
                DecisionCode.DENIED_STALE_APPROVAL,
                f"stale approval digest {request.approval_digest} != {grant.consent_digest}",
            )
        return None

    def _check_resources(
        self,
        grant: RuntimeGrant,
        effective: PermissionScope,
        request: DispatchRequest,
        deny: Callable[[DecisionCode, str], tuple[DecisionReceipt, None, None]],
        *,
        delivery: bool,
    ) -> tuple[DecisionReceipt, None, None] | None:
        b = grant.binding
        for path_str in request.read_paths:
            resolved = canonical_path(path_str)
            if not path_contained_in_any(resolved, (b.project_root,)) or not path_contained_in_any(
                resolved, effective.read_roots
            ):
                return deny(
                    DecisionCode.DENIED_CROSS_PROJECT_READ,
                    f"read path {resolved} escapes granted roots for project {b.project_root}",
                )
        for path_str in request.write_paths:
            resolved = canonical_path(path_str)
            if not path_contained_in_any(resolved, (b.project_root,)) or not path_contained_in_any(
                resolved, effective.write_roots
            ):
                return deny(
                    DecisionCode.DENIED_CROSS_PROJECT_WRITE,
                    f"write path {resolved} escapes granted roots for project {b.project_root}",
                )
        if request.network_hosts:
            if not effective.network.enabled:
                return deny(
                    DecisionCode.DENIED_NETWORK_FORBIDDEN,
                    f"network disabled; cannot reach {sorted(request.network_hosts)}",
                )
            if not effective.network.allow_all_hosts:
                for host in request.network_hosts:
                    if host.strip().lower() not in effective.network.allowed_hosts:
                        return deny(
                            DecisionCode.DENIED_NETWORK_FORBIDDEN,
                            f"host {host!r} not in allowed_hosts",
                        )
        for ref in request.secret_refs:
            if ref not in effective.secret_refs:
                return deny(
                    DecisionCode.DENIED_SECRET_REF_FORBIDDEN,
                    f"secret reference {ref!r} not granted",
                )
        if request.tool_name is not None and request.tool_name not in effective.tools:
            return deny(
                DecisionCode.DENIED_TOOL_FORBIDDEN,
                f"tool {request.tool_name!r} not permitted for role {request.role}",
            )
        if (
            request.message_recipient is not None
            and request.message_recipient not in effective.message_recipients
        ):
            return deny(
                DecisionCode.DENIED_RECIPIENT_FORBIDDEN,
                f"recipient {request.message_recipient!r} not permitted for role {request.role}",
            )
        if request.requested_compute is not None:
            comp_widening = find_widening_changes(
                PermissionScope(compute=effective.compute),
                PermissionScope(compute=request.requested_compute),
            )
            if comp_widening:
                return deny(
                    DecisionCode.DENIED_COMPUTE_FORBIDDEN,
                    f"requested compute exceeds grant: {', '.join(comp_widening)}",
                )
        # Dispatch already reserved this call. Releasing its response incurs no new spend.
        if delivery:
            return None
        ledger = self._ledgers.setdefault(grant.grant_id, _BudgetLedger())
        if ledger.spent_usd_micros + request.estimated_spend_usd_micros > effective.budget.max_spend_usd_micros:
            return deny(
                DecisionCode.DENIED_BUDGET_EXCEEDED,
                f"spend ${(ledger.spent_usd_micros + request.estimated_spend_usd_micros) / 1_000_000:.6f} "
                f"exceeds limit ${effective.budget.max_spend_usd_micros / 1_000_000:.6f}",
            )
        if effective.budget.max_calls is not None and ledger.calls + 1 > effective.budget.max_calls:
            return deny(
                DecisionCode.DENIED_BUDGET_EXCEEDED,
                f"call count {ledger.calls + 1} exceeds max_calls {effective.budget.max_calls}",
            )
        if (
            effective.budget.max_tokens is not None
            and ledger.tokens + request.estimated_tokens > effective.budget.max_tokens
        ):
            return deny(
                DecisionCode.DENIED_BUDGET_EXCEEDED,
                f"tokens {ledger.tokens + request.estimated_tokens} exceeds max_tokens {effective.budget.max_tokens}",
            )
        return None

    def _find_prior_grant(self, binding: GrantBinding) -> RuntimeGrant | None:
        target_key = binding.key_without_revision()
        found: RuntimeGrant | None = None
        for grant_id, grant in self._grants.items():
            if grant_id not in self._revoked_grants and grant.binding.key_without_revision() == target_key:
                found = grant
        return found

    def _match_grant(self, request: DispatchRequest) -> RuntimeGrant | None:
        fallback_mismatch: RuntimeGrant | None = None
        for grant_id, grant in self._grants.items():
            if grant_id in self._revoked_grants:
                continue
            b = grant.binding
            if (
                b.package_id == request.package_id
                and b.project_root == request.project_root
                and b.role == request.role
                and b.session_id == request.session_id
                and b.action == request.action
            ):
                if b.package_revision == request.package_revision:
                    return grant
                fallback_mismatch = grant
        return fallback_mismatch
