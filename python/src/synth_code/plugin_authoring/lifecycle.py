"""Phase 3: Cross-client review, edit, decline, digest-bound approval, update, revoke, and undo (SUB-601)."""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from synth_code.plugin_runtime.permissions import PermissionEnforcer, RuntimeGrant, build_consent_preview
from synth_code.plugin_sdk import (
    SdkValidationError,
    assert_no_private_sdk_imports,
    compute_plugin_tree_digest,
    load_plugin_manifest,
)

from ._lifecycle_support import (
    ManagedPlugin,
    apply_staged_edits,
    build_active_plugin_state,
    cleanup_staged_tree,
    materialize_review,
    prepare_revision_grant,
    replace_tree,
    select_undo_entry,
)
from .author import (
    generate_plugin_proposal,
    parse_conversational_brief,
    stage_revision_files,
)
from .models import (
    ActivationReceipt,
    ActivePluginState,
    ApprovalReceipt,
    AuthoringError,
    AuthoringErrorCode,
    ClientOrigin,
    ClientPluginView,
    LifecycleAuditEntry,
    ProposalRecord,
    ProposalStatus,
    RevocationReceipt,
    SandboxTestReport,
    UndoReceipt,
)
from .sandbox_test import run_isolated_sandbox_tests

if TYPE_CHECKING:
    from synth_code.plugin_runtime.confined import ConfinedPluginHost

__all__ = ("ConversationalPluginLifecycle",)


class ConversationalPluginLifecycle:
    """Authoritative cross-client lifecycle manager shared by Desktop, TUI, and CLI."""

    def __init__(
        self,
        project_root: Path,
        *,
        session_id: str = "conversational-authoring",
        role: str = "owner",
        host: ConfinedPluginHost | None = None,
        enforcer: PermissionEnforcer | None = None,
        staging_root: Path | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.project_root.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id
        self.role = role
        from synth_code.plugin_runtime.confined import ConfinedPluginHost

        self._host = host if host is not None else ConfinedPluginHost()
        self._enforcer = enforcer if enforcer is not None else PermissionEnforcer()
        default = self.project_root / ".synth" / ".staging" / "plugins"
        self._staging_root = staging_root.resolve() if staging_root is not None else default
        self._proposals: dict[str, ProposalRecord] = {}
        self._staged_grants: dict[str, RuntimeGrant] = {}
        self._managed: dict[str, ManagedPlugin] = {}
        self._revoked_digests: set[str] = set()
        self._audit: list[LifecycleAuditEntry] = []

    @property
    def host(self) -> ConfinedPluginHost:
        return self._host

    @property
    def enforcer(self) -> PermissionEnforcer:
        return self._enforcer

    @property
    def audit_log(self) -> tuple[LifecycleAuditEntry, ...]:
        return tuple(self._audit)

    def _record_audit(
        self,
        action: str,
        plugin_id: str,
        client: ClientOrigin,
        detail: str,
        *,
        proposal_id: str | None = None,
        revision_digest: str | None = None,
    ) -> None:
        self._audit.append(
            LifecycleAuditEntry(
                seq=len(self._audit) + 1,
                action=action,
                plugin_id=plugin_id,
                proposal_id=proposal_id,
                revision_digest=revision_digest,
                client=client,
                detail=detail,
            )
        )

    def _require_proposal(self, proposal_id: str) -> ProposalRecord:
        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise AuthoringError(
                AuthoringErrorCode.PROPOSAL_NOT_FOUND, "<unknown>", f"unknown proposal {proposal_id!r}"
            )
        return proposal

    def _require_managed(self, plugin_id: str) -> ManagedPlugin:
        managed = self._managed.get(plugin_id)
        if managed is None:
            raise AuthoringError(
                AuthoringErrorCode.NOT_ACTIVE, plugin_id, f"plugin {plugin_id!r} has not been activated"
            )
        return managed

    def get_proposal(self, proposal_id: str) -> ProposalRecord:
        return self._require_proposal(proposal_id)

    def list_proposals(self, *, plugin_id: str | None = None) -> tuple[ProposalRecord, ...]:
        return tuple(
            p for p in self._proposals.values() if plugin_id is None or p.plugin_id == plugin_id
        )

    def get_active_plugin(self, plugin_id: str) -> ActivePluginState | None:
        managed = self._managed.get(plugin_id)
        return build_active_plugin_state(managed, self._host) if managed is not None else None

    def client_view(self, client: ClientOrigin) -> ClientPluginView:
        """Return the exact shared state projection for Desktop, TUI, or CLI."""
        return ClientPluginView(
            client=client,
            proposals=tuple(self._proposals.values()),
            active_plugins=tuple(
                build_active_plugin_state(self._managed[pid], self._host)
                for pid in sorted(self._managed)
            ),
            audit_count=len(self._audit),
        )

    def propose(
        self,
        prompt: str,
        *,
        client: ClientOrigin = ClientOrigin.DESKTOP,
        plugin_id: str | None = None,
        max_seeds: int | None = None,
        max_steps: int | None = None,
        confidence_level: float | None = None,
        min_survival_gain: float | None = None,
    ) -> ProposalRecord:
        """Phase 1: Create a staged proposal from a natural-language brief (zero execution)."""
        packet = generate_plugin_proposal(
            self.project_root,
            prompt,
            staging_root=self._staging_root,
            plugin_id=plugin_id,
            max_seeds=max_seeds,
            max_steps=max_steps,
            confidence_level=confidence_level,
            min_survival_gain=min_survival_gain,
        )
        record = ProposalRecord(
            proposal_id=packet.proposal_id,
            plugin_id=packet.plugin_id,
            status=ProposalStatus.STAGED,
            review_packet=packet,
            created_by_client=client,
            edit_count=0,
        )
        self._proposals[packet.proposal_id] = record
        self._record_audit(
            "propose",
            packet.plugin_id,
            client,
            f"staged proposal from conversational brief ({len(packet.staged_files)} files)",
            proposal_id=packet.proposal_id,
            revision_digest=packet.revision_digest,
        )
        return record

    def propose_revision(
        self,
        plugin_id: str,
        *,
        client: ClientOrigin,
        updated_files: Mapping[str, str],
        prompt: str | None = None,
    ) -> ProposalRecord:
        """Stage a revision against an existing plugin without affecting active execution."""
        managed = self._require_managed(plugin_id)
        authored = self.list_proposals(plugin_id=plugin_id)[-1].review_packet.brief
        brief = parse_conversational_brief(
            prompt or f"Revise plugin {plugin_id}",
            plugin_id=plugin_id,
            revises=authored.template,
            max_seeds=managed.manifest.grants.max_seeds or 12,
            max_steps=managed.manifest.grants.max_steps or 1200,
        )
        packet = stage_revision_files(
            self.project_root,
            managed.target_dir,
            brief=brief,
            updated_files=updated_files,
            staging_root=self._staging_root,
            active_manifest=managed.manifest,
            active_approved_capabilities=managed.approved_grants,
        )
        record = ProposalRecord(
            proposal_id=packet.proposal_id,
            plugin_id=packet.plugin_id,
            status=ProposalStatus.STAGED,
            review_packet=packet,
            created_by_client=client,
            edit_count=0,
        )
        self._proposals[packet.proposal_id] = record
        self._record_audit(
            "propose_revision",
            plugin_id,
            client,
            f"staged revision ({len(packet.unified_diffs)} changed files, widens={packet.requested_permissions.widens_grants})",
            proposal_id=packet.proposal_id,
            revision_digest=packet.revision_digest,
        )
        return record

    def edit_staged(
        self,
        proposal_id: str,
        updated_files: Mapping[str, str],
        *,
        client: ClientOrigin,
    ) -> ProposalRecord:
        """Edit staged files, recompute unified diff & SHA-256 digest, and invalidate prior approvals/tests."""
        proposal = self._require_proposal(proposal_id)
        if proposal.status not in {ProposalStatus.STAGED, ProposalStatus.TESTED, ProposalStatus.APPROVED}:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"cannot edit proposal in status {proposal.status.value!r}",
            )
        new_packet = apply_staged_edits(
            project_root=self.project_root,
            staged_dir=proposal.review_packet.staged_dir,
            proposal_id=proposal.proposal_id,
            plugin_id=proposal.plugin_id,
            brief=proposal.review_packet.brief,
            updated_files=updated_files,
            managed=self._managed.get(proposal.plugin_id),
        )

        old_staged_grant = self._staged_grants.pop(proposal_id, None)
        if old_staged_grant is not None:
            self._enforcer.revoke_grant(old_staged_grant.grant_id, reason="staged_edit_invalidated_approval")

        updated = replace(
            proposal,
            status=ProposalStatus.STAGED,
            review_packet=new_packet,
            edit_count=proposal.edit_count + 1,
            test_report=None,
            approval_receipt=None,
        )
        self._proposals[proposal_id] = updated
        self._record_audit(
            "edit_staged",
            proposal.plugin_id,
            client,
            f"edited {sorted(updated_files)}; recomputed digest",
            proposal_id=proposal_id,
            revision_digest=new_packet.revision_digest,
        )
        return updated

    def run_isolated_test(
        self,
        proposal_id: str,
        *,
        client: ClientOrigin,
        authorized: bool = True,
        public_pair_path: Path | None = None,
        mismatch_runs_path: Path | None = None,
        public_pair_data: Mapping[str, Any] | None = None,
        mismatch_runs_data: Mapping[str, Any] | None = None,
    ) -> SandboxTestReport:
        """Phase 2: Execute authorized offline sandbox harness against the exact staged revision."""
        proposal = self._require_proposal(proposal_id)
        if proposal.status not in {ProposalStatus.STAGED, ProposalStatus.TESTED}:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"cannot run isolated test in status {proposal.status.value!r}",
            )
        report = run_isolated_sandbox_tests(
            proposal.review_packet,
            authorized=authorized,
            public_pair_path=public_pair_path,
            mismatch_runs_path=mismatch_runs_path,
            public_pair_data=public_pair_data,
            mismatch_runs_data=mismatch_runs_data,
        )
        next_status = ProposalStatus.TESTED if report.passed else ProposalStatus.STAGED
        self._proposals[proposal_id] = replace(proposal, status=next_status, test_report=report)
        self._record_audit(
            "isolated_test",
            proposal.plugin_id,
            client,
            f"sandbox test passed={report.passed} advisor_wakes={report.advisor_wake_count}",
            proposal_id=proposal_id,
            revision_digest=report.revision_digest,
        )
        return report

    def decline(
        self,
        proposal_id: str,
        *,
        client: ClientOrigin,
        reason: str = "owner_declined",
    ) -> ProposalRecord:
        """Decline a staged proposal, leaving active workspace, hooks, and grants untouched."""
        proposal = self._require_proposal(proposal_id)
        if proposal.status not in {ProposalStatus.STAGED, ProposalStatus.TESTED, ProposalStatus.APPROVED}:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"cannot decline proposal in status {proposal.status.value!r}",
            )
        old_staged_grant = self._staged_grants.pop(proposal_id, None)
        if old_staged_grant is not None:
            self._enforcer.revoke_grant(old_staged_grant.grant_id, reason=f"declined:{reason}")
        cleanup_staged_tree(proposal.review_packet.staged_dir, self._staging_root)
        declined = replace(
            proposal,
            status=ProposalStatus.DECLINED,
            declined_by_client=client,
            decline_reason=reason,
        )
        self._proposals[proposal_id] = declined
        self._record_audit(
            "decline",
            proposal.plugin_id,
            client,
            f"declined proposal ({reason}); active configuration unchanged",
            proposal_id=proposal_id,
            revision_digest=proposal.review_packet.revision_digest,
        )
        return declined

    def approve(
        self,
        proposal_id: str,
        *,
        expected_digest: str,
        client: ClientOrigin,
        approved_by: str = "owner",
        acknowledge_widening: bool = False,
        require_passing_test: bool = False,
    ) -> ApprovalReceipt:
        """Approve the exact SHA-256 revision digest from Desktop, TUI, or CLI."""
        proposal = self._require_proposal(proposal_id)
        if proposal.status in {ProposalStatus.APPROVED, ProposalStatus.ACTIVE}:
            raise AuthoringError(
                AuthoringErrorCode.CLIENT_CONFLICT,
                proposal.plugin_id,
                f"proposal {proposal_id!r} was already approved/activated",
            )
        if proposal.status not in {ProposalStatus.STAGED, ProposalStatus.TESTED}:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"cannot approve proposal in status {proposal.status.value!r}",
            )

        packet = proposal.review_packet
        if not hmac.compare_digest(expected_digest, packet.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                proposal.plugin_id,
                "approval digest does not match current staged revision digest",
                expected=packet.revision_digest,
                actual=expected_digest,
            )
        live_digest = compute_plugin_tree_digest(packet.staged_dir)
        if not hmac.compare_digest(live_digest, packet.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                proposal.plugin_id,
                "staged files changed on disk since review packet was generated",
                expected=packet.revision_digest,
                actual=live_digest,
            )
        if packet.requested_permissions.widens_grants and not acknowledge_widening:
            raise AuthoringError(
                AuthoringErrorCode.WIDENING_REVIEW_REQUIRED,
                proposal.plugin_id,
                "fresh review acknowledging widened permissions is required: "
                + ", ".join(packet.requested_permissions.widening_reasons),
            )
        if require_passing_test and (
            proposal.test_report is None
            or not proposal.test_report.passed
            or not hmac.compare_digest(proposal.test_report.revision_digest, packet.revision_digest)
        ):
            raise AuthoringError(
                AuthoringErrorCode.TEST_HARNESS_FAILED,
                proposal.plugin_id,
                "a passing isolated test report bound to the exact revision digest is required",
            )

        managed = self._managed.get(proposal.plugin_id)
        prior_grant = managed.grant if (managed is not None and not managed.revoked) else None
        grant, preview = prepare_revision_grant(
            project_root=self.project_root,
            role=self.role,
            session_id=self.session_id,
            manifest=packet.manifest,
            revision_digest=packet.revision_digest,
            approved_by=approved_by,
            client=client,
            prior_grant=prior_grant,
        )
        self._staged_grants[proposal_id] = grant
        receipt = ApprovalReceipt(
            proposal_id=proposal_id,
            plugin_id=packet.plugin_id,
            revision_digest=packet.revision_digest,
            consent_digest=preview.preview_digest,
            grant_id=grant.grant_id,
            approved_by_client=client,
            approved_by=approved_by,
            widening_acknowledged=acknowledge_widening,
            approved_capabilities=packet.manifest.grants.capabilities,
        )
        self._proposals[proposal_id] = replace(
            proposal, status=ProposalStatus.APPROVED, approval_receipt=receipt
        )
        self._record_audit(
            "approve",
            packet.plugin_id,
            client,
            f"approved revision digest (widening_ack={acknowledge_widening})",
            proposal_id=proposal_id,
            revision_digest=packet.revision_digest,
        )
        return receipt

    def activate(
        self,
        proposal_id: str,
        *,
        expected_digest: str,
        client: ClientOrigin,
    ) -> ActivationReceipt:
        """Phase 3: Materialize and activate an approved proposal bound to its exact SHA-256 digest."""
        proposal = self._require_proposal(proposal_id)
        if proposal.status is not ProposalStatus.APPROVED or proposal.approval_receipt is None:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"proposal {proposal_id!r} must be approved before activation (status={proposal.status.value!r})",
            )
        approval = proposal.approval_receipt
        if not hmac.compare_digest(expected_digest, approval.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                proposal.plugin_id,
                "activation digest does not match approved revision digest",
                expected=approval.revision_digest,
                actual=expected_digest,
            )

        packet = proposal.review_packet
        live_digest = compute_plugin_tree_digest(packet.staged_dir)
        if not hmac.compare_digest(live_digest, approval.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                proposal.plugin_id,
                "staged directory was modified after approval; activation refused",
                expected=approval.revision_digest,
                actual=live_digest,
            )
        assert_no_private_sdk_imports(packet.staged_dir, plugin_id=packet.plugin_id)

        grant = self._staged_grants.get(proposal_id)
        if grant is None:
            raise AuthoringError(
                AuthoringErrorCode.INVALID_STATE_TRANSITION,
                proposal.plugin_id,
                f"staged grant missing for proposal {proposal_id!r}",
            )
        target_dir = packet.target_dir
        existing = self._managed.get(packet.plugin_id)
        was_loaded = existing is not None and existing.enabled and not existing.revoked
        prior_grant = existing.grant if existing is not None and not existing.revoked else None
        try:
            with materialize_review(packet, existing) as undo_stack:
                preview = build_consent_preview(grant.binding, grant.scope, previous=prior_grant)
                activated_manifest = load_plugin_manifest(target_dir)
                mount = self._host.reload if was_loaded else self._host.load
                load_receipt = mount(
                    packet.plugin_id if was_loaded else target_dir,
                    approved_grants=approval.approved_capabilities, expected_digest=approval.revision_digest,
                    before_publish=lambda: self._enforcer.register_grant(
                        grant, preview=preview, re_reviewed=prior_grant is not None,
                    ),
                )
        except SdkValidationError as exc:
            raise AuthoringError(
                AuthoringErrorCode.VALIDATION_FAILED, packet.plugin_id, f"host activation failed: {exc}"
            ) from exc

        self._staged_grants.pop(proposal_id, None)
        self._enforcer.set_active_package_revision(packet.plugin_id, approval.revision_digest)
        self._revoked_digests.discard(approval.revision_digest)

        self._managed[packet.plugin_id] = ManagedPlugin(
            plugin_id=packet.plugin_id,
            version=load_receipt.version,
            revision_digest=load_receipt.revision_digest,
            enabled=True,
            revoked=False,
            target_dir=target_dir,
            manifest=activated_manifest,
            approved_grants=approval.approved_capabilities,
            grant=grant,
            generation=load_receipt.generation,
            undo_stack=undo_stack,
        )
        cleanup_staged_tree(packet.staged_dir, self._staging_root)

        act_receipt = ActivationReceipt(
            proposal_id=proposal_id,
            plugin_id=packet.plugin_id,
            version=load_receipt.version,
            revision_digest=load_receipt.revision_digest,
            generation=load_receipt.generation,
            hook_counts=dict(load_receipt.hook_counts),
            approved_grants=load_receipt.approved_grants,
            grant_id=grant.grant_id,
            activated_by_client=client,
        )
        self._proposals[proposal_id] = replace(
            proposal, status=ProposalStatus.ACTIVE, activation_receipt=act_receipt
        )
        self._record_audit(
            "activate",
            packet.plugin_id,
            client,
            f"activated v{load_receipt.version} gen={load_receipt.generation}",
            proposal_id=proposal_id,
            revision_digest=load_receipt.revision_digest,
        )
        return act_receipt

    def approve_and_activate(
        self,
        proposal_id: str,
        *,
        expected_digest: str,
        client: ClientOrigin,
        approved_by: str = "owner",
        acknowledge_widening: bool = False,
        require_passing_test: bool = False,
    ) -> tuple[ApprovalReceipt, ActivationReceipt]:
        """Approve the exact revision digest and activate it atomically."""
        approval = self.approve(
            proposal_id,
            expected_digest=expected_digest,
            client=client,
            approved_by=approved_by,
            acknowledge_widening=acknowledge_widening,
            require_passing_test=require_passing_test,
        )
        activation = self.activate(proposal_id, expected_digest=approval.revision_digest, client=client)
        return approval, activation

    def disable(
        self, plugin_id: str, *, client: ClientOrigin, reason: str = "owner_disabled"
    ) -> ActivePluginState:
        """Disable an active plugin cleanly by unloading hooks without revoking approval."""
        managed = self._require_managed(plugin_id)
        if managed.revoked:
            raise AuthoringError(AuthoringErrorCode.REVOKED, plugin_id, "plugin is revoked; cannot disable")
        self._host.unload(plugin_id)
        managed.enabled = False
        self._record_audit(
            "disable", plugin_id, client, f"disabled plugin ({reason})", revision_digest=managed.revision_digest
        )
        return build_active_plugin_state(managed, self._host)

    def enable(self, plugin_id: str, *, client: ClientOrigin) -> ActivePluginState:
        """Re-enable a previously approved non-revoked plugin after verifying its on-disk digest."""
        managed = self._require_managed(plugin_id)
        if managed.revoked or managed.revision_digest in self._revoked_digests:
            raise AuthoringError(
                AuthoringErrorCode.REVOKED,
                plugin_id,
                "revoked plugin cannot be re-enabled without fresh review and approval",
            )
        if managed.enabled:
            return build_active_plugin_state(managed, self._host)
        disk_digest = compute_plugin_tree_digest(managed.target_dir)
        if not hmac.compare_digest(disk_digest, managed.revision_digest):
            raise AuthoringError(
                AuthoringErrorCode.DIGEST_MISMATCH,
                plugin_id,
                "plugin files changed on disk while disabled; fresh review required",
                expected=managed.revision_digest,
                actual=disk_digest,
            )
        load_receipt = self._host.load(
            managed.target_dir, approved_grants=managed.approved_grants, expected_digest=managed.revision_digest
        )
        managed.enabled = True
        managed.generation = load_receipt.generation
        self._record_audit(
            "enable",
            plugin_id,
            client,
            f"enabled verified revision v{managed.version}",
            revision_digest=managed.revision_digest,
        )
        return build_active_plugin_state(managed, self._host)

    def revoke(
        self,
        plugin_id: str,
        *,
        client: ClientOrigin,
        reason: str = "owner_revoked",
        remove_files: bool = False,
    ) -> RevocationReceipt:
        """Unload hooks, revoke runtime grants/handles, and block re-enable without fresh review."""
        managed = self._require_managed(plugin_id)
        disposed = self._host.unload(plugin_id)
        self._enforcer.revoke_grant(managed.grant.grant_id, reason=reason)
        # An approval issued before withdrawal must not reactivate the package.
        for proposal_id, grant in tuple(self._staged_grants.items()):
            if grant.binding.package_id == plugin_id:
                self._enforcer.revoke_grant(grant.grant_id, reason=reason)
                del self._staged_grants[proposal_id]
                self._proposals[proposal_id] = replace(
                    self._proposals[proposal_id], status=ProposalStatus.STAGED, approval_receipt=None,
                )
        self._revoked_digests.add(managed.revision_digest)
        managed.enabled = False
        managed.revoked = True
        removed = False
        if remove_files and managed.target_dir.exists():
            try:
                with replace_tree(managed.target_dir, None, managed.revision_digest):
                    removed = True
            except AuthoringError as exc:
                if exc.code not in (AuthoringErrorCode.DIGEST_MISMATCH, AuthoringErrorCode.VALIDATION_FAILED):
                    raise
                reason = f"{reason} (files retained after local changes)"
        receipt = RevocationReceipt(
            plugin_id=plugin_id,
            revoked_digest=managed.revision_digest,
            grant_id=managed.grant.grant_id,
            disposed_hooks=disposed,
            revoked_by_client=client,
            reason=reason,
            files_removed=removed,
        )
        self._record_audit(
            "revoke",
            plugin_id,
            client,
            f"revoked grant {managed.grant.grant_id} and disposed {disposed} hooks ({reason})",
            revision_digest=managed.revision_digest,
        )
        return receipt

    def undo(self, plugin_id: str, *, client: ClientOrigin) -> UndoReceipt:
        """Restore the prior non-revoked revision & hooks, or cleanly remove an initial install."""
        managed = self._require_managed(plugin_id)
        if managed.revoked or managed.revision_digest in self._revoked_digests:
            raise AuthoringError(
                AuthoringErrorCode.REVOKED,
                plugin_id,
                "revoked plugin cannot be undone or resurrected without fresh review and approval",
            )
        from_digest = managed.revision_digest
        index, target_entry = select_undo_entry(managed, self._revoked_digests)

        if not target_entry.existed:
            with replace_tree(managed.target_dir, None, from_digest):
                self._host.unload(plugin_id)
                self._enforcer.revoke_grant(managed.grant.grant_id, reason="undone_to_prior_revision")
            del self._managed[plugin_id]
            self._record_audit(
                "undo",
                plugin_id,
                client,
                "undid initial activation and removed local plugin cleanly",
                revision_digest=from_digest,
            )
            return UndoReceipt(
                plugin_id=plugin_id,
                from_digest=from_digest,
                restored_digest=None,
                restored_version=None,
                restored_active=False,
                hook_counts=self._host.hook_counts(plugin_id),
                undone_by_client=client,
            )

        assert target_entry.revision_digest is not None and target_entry.manifest is not None
        restored_digest = target_entry.revision_digest
        with replace_tree(managed.target_dir, target_entry.file_backup, from_digest):
            if compute_plugin_tree_digest(managed.target_dir) != restored_digest:
                raise AuthoringError(AuthoringErrorCode.DIGEST_MISMATCH, plugin_id, "restored undo snapshot changed")
            restored_grant, preview = prepare_revision_grant(
                project_root=self.project_root, role=self.role, session_id=self.session_id,
                manifest=target_entry.manifest, revision_digest=restored_digest, approved_by="undo",
                client=client, prior_grant=managed.grant,
            )
            mount = self._host.reload if managed.enabled else self._host.load
            load_receipt = mount(
                plugin_id if managed.enabled else managed.target_dir,
                approved_grants=target_entry.approved_grants, expected_digest=restored_digest,
                before_publish=lambda: self._enforcer.register_grant(
                    restored_grant, preview=preview, re_reviewed=True,
                ),
            )
        del managed.undo_stack[index:]
        self._enforcer.set_active_package_revision(plugin_id, restored_digest)

        managed.version = load_receipt.version
        managed.revision_digest = restored_digest
        managed.enabled = True
        managed.revoked = False
        managed.manifest = target_entry.manifest
        managed.approved_grants = target_entry.approved_grants
        managed.grant = restored_grant
        managed.generation = load_receipt.generation

        self._record_audit(
            "undo",
            plugin_id,
            client,
            f"restored prior revision v{managed.version} with clean hooks",
            revision_digest=restored_digest,
        )
        return UndoReceipt(
            plugin_id=plugin_id,
            from_digest=from_digest,
            restored_digest=restored_digest,
            restored_version=managed.version,
            restored_active=True,
            hook_counts=dict(load_receipt.hook_counts),
            undone_by_client=client,
        )
