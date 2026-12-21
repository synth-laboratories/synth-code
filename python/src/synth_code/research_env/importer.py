"""Clean second-project importer, diff/grant previewer, replay runner, update & rollback (SUB-602)."""

from __future__ import annotations

import hashlib
import hmac
import json
import shutil
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from synth_code.plugin_sdk.bundle import DEFAULT_HOST_DEPS
from synth_code.plugin_sdk.bundle_models import ResolvedDependency
from synth_code.plugin_sdk.contracts import (
    PUBLIC_SDK_API_VERSION,
    ComputeMode,
    WorkspaceAccess,
)
from synth_code.research_platform.evaluators import (
    PairedConfidenceEvaluator,
    load_craftax_public_pair,
)
from synth_code.research_platform.workflows import (
    WorkflowRunner,
    make_evaluator_executor,
)

from .bundle import (
    ENV_LOCK_FILENAME,
    ENV_MANIFEST_FILENAME,
    EnvErrorCode,
    EnvLockfile,
    EnvManifest,
    ExecutionMode,
    ResearchEnvError,
    VerifiedEnvBundle,
    canonical_json_bytes,
    compute_env_digests,
    verify_environment_bundle,
)
from .craftax_example import (
    CRAFTAX_PUBLIC_DATASET_ID,
    CRAFTAX_PUBLIC_DATASET_RELPATH,
    CraftaxReplayResult,
    build_craftax_evidence_views,
)
from .importer_models import (
    EnvFileDiff,
    EnvGrantApproval,
    EnvGrantRequest,
    EnvImportPreview,
    FreshScorer,
    InstalledEnvRecord,
    SavedRunRecord,
    atomic_write_json,
    build_file_diffs,
    compute_grant_diff,
    read_dir_files,
)
from .scrub import ScrubError, ScrubPolicy, verify_export_clean

__all__ = (
    "EnvFileDiff",
    "EnvGrantApproval",
    "EnvGrantRequest",
    "EnvImportPreview",
    "FreshScorer",
    "InstalledEnvRecord",
    "ResearchEnvManager",
    "SavedRunRecord",
)


class ResearchEnvManager:
    """Project-scoped manager for importing, activating, replaying, updating, and rolling back environments."""

    def __init__(
        self,
        project_root: Path,
        *,
        project_id: str | None = None,
        host_version: str = "0.0.6",
        host_api_version: int = PUBLIC_SDK_API_VERSION,
        available_dependencies: Mapping[str, str] | None = None,
        scrub_policy: ScrubPolicy | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.project_id = project_id or f"project:{self.project_root.name}"
        self.host_version = host_version
        self.host_api_version = host_api_version
        self.available_dependencies = (
            dict(available_dependencies)
            if available_dependencies is not None
            else dict(DEFAULT_HOST_DEPS)
        )
        self.scrub_policy = scrub_policy

        self._store_root = self.project_root / ".synth" / "environments"
        self._state_path = self._store_root / "state.json"
        self._versions_dir = self._store_root / "versions"
        self._runs_dir = self._store_root / "runs"
        self._staging_dir = self._store_root / "staging"
        for directory in (self._versions_dir, self._runs_dir, self._staging_dir):
            directory.mkdir(parents=True, exist_ok=True)
        if not self._state_path.exists():
            atomic_write_json(
                self._state_path,
                {
                    "schema": "synth.research-env-store.v1",
                    "project_id": self.project_id,
                    "active": {},
                    "history": {},
                },
            )

    def _read_state(self) -> dict[str, Any]:
        return json.loads(self._state_path.read_text(encoding="utf-8"))

    def _write_state(self, state: Mapping[str, Any]) -> None:
        atomic_write_json(self._state_path, state)

    def get_installed(self, env_id: str) -> InstalledEnvRecord | None:
        raw = self._read_state()["active"].get(env_id)
        return InstalledEnvRecord.from_dict(raw) if raw is not None else None

    def list_installed(self) -> tuple[InstalledEnvRecord, ...]:
        active = self._read_state()["active"]
        return tuple(InstalledEnvRecord.from_dict(active[k]) for k in sorted(active))

    def _verify_bundle(
        self, bundle_path: Path, *, expected_bundle_digest: str | None = None
    ) -> VerifiedEnvBundle:
        return verify_environment_bundle(
            bundle_path,
            expected_bundle_digest=expected_bundle_digest,
            host_api_version=self.host_api_version,
            host_version=self.host_version,
            available_dependencies=self.available_dependencies,
            scrub_policy=self.scrub_policy,
        )

    def _verify_materialized_dir(
        self, install_dir: Path, *, expected_bundle_digest: str
    ) -> VerifiedEnvBundle:
        files = read_dir_files(install_dir)
        if ENV_MANIFEST_FILENAME not in files or ENV_LOCK_FILENAME not in files:
            raise ResearchEnvError(
                EnvErrorCode.TAMPERED_INPUT,
                str(install_dir),
                "installed environment directory is missing manifest or lockfile",
            )
        manifest_bytes = files[ENV_MANIFEST_FILENAME]
        lock_bytes = files[ENV_LOCK_FILENAME]
        manifest_doc = json.loads(manifest_bytes.decode("utf-8"))
        lock_doc = json.loads(lock_bytes.decode("utf-8"))
        manifest = EnvManifest.from_dict(manifest_doc)
        lockfile = EnvLockfile.from_dict(lock_doc)
        payload = {
            k: v for k, v in files.items() if k not in (ENV_MANIFEST_FILENAME, ENV_LOCK_FILENAME)
        }
        actual_manifest_digest, actual_file_digests, actual_bundle_digest = compute_env_digests(
            manifest_bytes, payload
        )
        if not hmac.compare_digest(actual_manifest_digest, lockfile.manifest_digest):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                manifest.env_id,
                "installed manifest digest mismatch",
                expected=lockfile.manifest_digest,
                actual=actual_manifest_digest,
            )
        if set(actual_file_digests) != set(lockfile.file_digests):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                manifest.env_id,
                "installed file inventory differs from env.lock.json",
                expected=lockfile.bundle_digest,
                actual=actual_bundle_digest,
            )
        for rel, expected_file_digest in lockfile.file_digests.items():
            if not hmac.compare_digest(actual_file_digests[rel], expected_file_digest):
                raise ResearchEnvError(
                    EnvErrorCode.DIGEST_MISMATCH,
                    manifest.env_id,
                    f"installed file {rel!r} fails SHA-256 verification",
                    expected=expected_file_digest,
                    actual=actual_file_digests[rel],
                )
        if not hmac.compare_digest(actual_bundle_digest, expected_bundle_digest):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                manifest.env_id,
                "installed environment digest differs from recorded pin",
                expected=expected_bundle_digest,
                actual=actual_bundle_digest,
            )
        allowed_evidence = frozenset(d.relpath for d in manifest.datasets)
        try:
            scrub_report = verify_export_clean(
                files,
                manifest_doc=manifest_doc,
                allowed_evidence_paths=allowed_evidence,
                policy=self.scrub_policy,
            )
        except ScrubError as exc:
            raise ResearchEnvError(EnvErrorCode.SCRUB_FAILED, manifest.env_id, str(exc)) from exc
        return VerifiedEnvBundle(
            manifest=manifest,
            lockfile=lockfile,
            archive_path=install_dir,
            payload_files=MappingProxyType(payload),
            scrub_report=scrub_report,
        )

    def verify_installed(self, env_id: str) -> VerifiedEnvBundle:
        rec = self.get_installed(env_id)
        if rec is None:
            raise ResearchEnvError(EnvErrorCode.NOT_INSTALLED, env_id, "environment is not installed")
        return self._verify_materialized_dir(
            Path(rec.install_dir), expected_bundle_digest=rec.bundle_digest
        )

    def preview_import(
        self, bundle_path: Path, *, expected_bundle_digest: str | None = None
    ) -> EnvImportPreview:
        """Verify bundle and preview exact diffs, requested grants, and deps WITHOUT activating."""
        verified = self._verify_bundle(bundle_path, expected_bundle_digest=expected_bundle_digest)
        manifest = verified.manifest
        prior = self.get_installed(manifest.env_id)

        before_files: dict[str, bytes] = {}
        prior_manifest: EnvManifest | None = None
        if prior is not None:
            prior_dir = Path(prior.install_dir)
            before_files = {
                k: v for k, v in read_dir_files(prior_dir).items() if k != ENV_LOCK_FILENAME
            }
            prior_manifest_path = prior_dir / ENV_MANIFEST_FILENAME
            if prior_manifest_path.is_file():
                prior_manifest = EnvManifest.from_dict(
                    json.loads(prior_manifest_path.read_text(encoding="utf-8"))
                )

        after_files = {
            **dict(verified.payload_files),
            ENV_MANIFEST_FILENAME: canonical_json_bytes(manifest.to_dict()),
        }
        file_diffs = build_file_diffs(before_files, after_files)
        grant_diff = compute_grant_diff(
            prior_manifest.requested_grants if prior_manifest else None,
            prior.grant_approval.approved_capabilities if prior else frozenset(),
            manifest.requested_grants,
        )

        defaults_after = manifest.defaults.to_dict()
        defaults_before = prior_manifest.defaults.to_dict() if prior_manifest else {}
        defaults_diff = {
            k: (defaults_before.get(k), defaults_after.get(k))
            for k in sorted(set(defaults_before) | set(defaults_after))
            if defaults_before.get(k) != defaults_after.get(k)
        }

        resolved_deps = tuple(
            ResolvedDependency(
                package_id=d.package_id,
                version_range=d.version_range,
                resolved_version=self.available_dependencies.get(d.package_id),
                optional=d.optional,
                satisfied=(
                    self.available_dependencies.get(d.package_id) is not None or d.optional
                ),
            )
            for d in manifest.dependencies
        )

        grant_request = EnvGrantRequest(
            env_id=manifest.env_id,
            version=manifest.version,
            bundle_digest=verified.lockfile.bundle_digest,
            requested_capabilities=manifest.requested_grants.capabilities,
            workspace_access=manifest.requested_grants.workspace_access,
            network=manifest.requested_grants.network,
            compute_mode=manifest.requested_grants.compute_mode,
            max_seeds=manifest.defaults.seeds,
            max_steps=manifest.defaults.max_steps,
            max_compute_usd=manifest.defaults.max_compute_usd,
            requires_fresh_consent=True,
            inherited_grants_allowed=False,
        )

        return EnvImportPreview(
            env_id=manifest.env_id,
            version=manifest.version,
            previous_version=prior.version if prior else None,
            bundle_digest=verified.lockfile.bundle_digest,
            previous_bundle_digest=prior.bundle_digest if prior else None,
            file_diffs=file_diffs,
            grant_diff=grant_diff,
            grant_request=grant_request,
            resolved_dependencies=resolved_deps,
            roles=tuple(r.id for r in manifest.roles),
            views=tuple(v.view_id for v in manifest.views),
            datasets=manifest.datasets,
            execution_mode=manifest.defaults.execution_mode,
            defaults_diff=MappingProxyType(defaults_diff),
            requires_fresh_grants=True,
        )

    def _enforce_fresh_grant(
        self, verified: VerifiedEnvBundle, grant: EnvGrantApproval | None
    ) -> EnvGrantApproval:
        manifest = verified.manifest
        digest = verified.lockfile.bundle_digest
        if grant is None or not grant.approved:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                "explicit fresh user EnvGrantApproval bound to this project and bundle digest is required",
                expected=digest,
            )
        if grant.project_id != self.project_id:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_INHERITANCE_FORBIDDEN,
                manifest.env_id,
                f"cannot inherit grants from foreign project {grant.project_id!r} into {self.project_id!r}",
                expected=self.project_id,
                actual=grant.project_id,
            )
        if not hmac.compare_digest(grant.bundle_digest, digest):
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                "EnvGrantApproval bundle_digest does not match candidate environment digest",
                expected=digest,
                actual=grant.bundle_digest,
            )
        missing_caps = manifest.requested_grants.capabilities - grant.approved_capabilities
        if missing_caps:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                f"unapproved required capabilities: {sorted(c.value for c in missing_caps)}",
            )
        ws_order = {WorkspaceAccess.NONE: 0, WorkspaceAccess.READ_ONLY: 1, WorkspaceAccess.READ_WRITE: 2}
        if ws_order[grant.workspace_access] < ws_order[manifest.requested_grants.workspace_access]:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                f"workspace_access {grant.workspace_access.value!r} does not satisfy required {manifest.requested_grants.workspace_access.value!r}",
            )
        if manifest.requested_grants.network and not grant.network:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                "environment requests network access which was not granted",
            )
        comp_order = {ComputeMode.DISABLED: 0, ComputeMode.ON_REQUEST: 1, ComputeMode.AUTO_BOUNDED: 2}
        if comp_order[grant.compute_mode] < comp_order[manifest.requested_grants.compute_mode]:
            raise ResearchEnvError(
                EnvErrorCode.GRANT_REQUIRED,
                manifest.env_id,
                f"compute_mode {grant.compute_mode.value!r} does not satisfy required {manifest.requested_grants.compute_mode.value!r}",
            )
        return grant

    def _materialize_bundle(self, target_dir: Path, verified: VerifiedEnvBundle) -> None:
        stage_dir = self._staging_dir / f"stage-{uuid.uuid4().hex[:12]}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        try:
            for rel, content in sorted(verified.payload_files.items()):
                dest = stage_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            (stage_dir / ENV_MANIFEST_FILENAME).write_bytes(
                canonical_json_bytes(verified.manifest.to_dict())
            )
            (stage_dir / ENV_LOCK_FILENAME).write_bytes(
                canonical_json_bytes(verified.lockfile.to_dict())
            )
            if target_dir.exists():
                shutil.rmtree(target_dir)
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(stage_dir), str(target_dir))
        except Exception:
            if stage_dir.exists():
                shutil.rmtree(stage_dir)
            raise

    def activate(
        self,
        bundle_path: Path,
        *,
        grant: EnvGrantApproval | None,
        expected_bundle_digest: str | None = None,
    ) -> InstalledEnvRecord:
        """Import and activate a verified environment into a clean project with fresh user grants."""
        verified = self._verify_bundle(bundle_path, expected_bundle_digest=expected_bundle_digest)
        manifest = verified.manifest
        if self.get_installed(manifest.env_id) is not None:
            raise ResearchEnvError(
                EnvErrorCode.ALREADY_INSTALLED,
                manifest.env_id,
                "environment is already installed; use update()",
            )
        approved_grant = self._enforce_fresh_grant(verified, grant)

        version_dir = (
            self._versions_dir
            / manifest.env_id
            / f"{manifest.version}-{verified.lockfile.bundle_digest[:12]}"
        )
        self._materialize_bundle(version_dir, verified)
        (self._runs_dir / manifest.env_id).mkdir(parents=True, exist_ok=True)

        record = InstalledEnvRecord(
            env_id=manifest.env_id,
            version=manifest.version,
            bundle_digest=verified.lockfile.bundle_digest,
            project_id=self.project_id,
            install_dir=str(version_dir),
            grant_approval=approved_grant,
            installed_at=datetime.now(UTC).isoformat(),
            execution_mode=manifest.defaults.execution_mode,
            dependency_lock=verified.lockfile.dependency_lock,
        )
        state = self._read_state()
        state["active"][manifest.env_id] = record.to_dict()
        state["history"].setdefault(manifest.env_id, [])
        self._write_state(state)
        return record

    def update(
        self,
        env_id: str,
        bundle_path: Path,
        *,
        grant: EnvGrantApproval | None,
        expected_bundle_digest: str | None = None,
    ) -> InstalledEnvRecord:
        """Update an installed environment to a new verified revision while preserving saved runs."""
        prior = self.get_installed(env_id)
        if prior is None:
            raise ResearchEnvError(
                EnvErrorCode.NOT_INSTALLED, env_id, "cannot update an uninstalled environment"
            )
        verified = self._verify_bundle(bundle_path, expected_bundle_digest=expected_bundle_digest)
        manifest = verified.manifest
        if manifest.env_id != env_id:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                env_id,
                f"update bundle env_id {manifest.env_id!r} does not match {env_id!r}",
            )
        approved_grant = self._enforce_fresh_grant(verified, grant)

        version_dir = (
            self._versions_dir
            / manifest.env_id
            / f"{manifest.version}-{verified.lockfile.bundle_digest[:12]}"
        )
        self._materialize_bundle(version_dir, verified)

        record = InstalledEnvRecord(
            env_id=manifest.env_id,
            version=manifest.version,
            bundle_digest=verified.lockfile.bundle_digest,
            project_id=self.project_id,
            install_dir=str(version_dir),
            grant_approval=approved_grant,
            installed_at=datetime.now(UTC).isoformat(),
            execution_mode=manifest.defaults.execution_mode,
            dependency_lock=verified.lockfile.dependency_lock,
        )
        state = self._read_state()
        state["history"].setdefault(env_id, []).append(prior.to_dict())
        state["active"][env_id] = record.to_dict()
        self._write_state(state)
        return record

    def rollback(
        self, env_id: str, *, grant: EnvGrantApproval | None = None
    ) -> InstalledEnvRecord:
        """Roll back to the previous verified environment revision while preserving all saved runs."""
        state = self._read_state()
        history: list[dict[str, Any]] = state["history"].get(env_id, [])
        if not history:
            raise ResearchEnvError(
                EnvErrorCode.ROLLBACK_UNAVAILABLE,
                env_id,
                "no previous environment revision available for rollback",
            )
        prev = InstalledEnvRecord.from_dict(history[-1])
        verified = self._verify_materialized_dir(
            Path(prev.install_dir), expected_bundle_digest=prev.bundle_digest
        )
        effective_grant = self._enforce_fresh_grant(verified, grant or prev.grant_approval)
        restored = InstalledEnvRecord(
            env_id=prev.env_id,
            version=prev.version,
            bundle_digest=prev.bundle_digest,
            project_id=self.project_id,
            install_dir=prev.install_dir,
            grant_approval=effective_grant,
            installed_at=datetime.now(UTC).isoformat(),
            execution_mode=prev.execution_mode,
            dependency_lock=prev.dependency_lock,
        )
        state["history"][env_id] = history[:-1]
        state["active"][env_id] = restored.to_dict()
        self._write_state(state)
        return restored

    def _save_run(self, record: SavedRunRecord) -> None:
        atomic_write_json(self._runs_dir / record.env_id / f"{record.run_id}.json", record.to_dict())

    def list_saved_runs(self, env_id: str) -> tuple[SavedRunRecord, ...]:
        env_runs_dir = self._runs_dir / env_id
        if not env_runs_dir.is_dir():
            return ()
        return tuple(
            SavedRunRecord.from_dict(json.loads(item.read_text(encoding="utf-8")))
            for item in sorted(env_runs_dir.glob("*.json"))
        )

    def get_saved_run(self, env_id: str, run_id: str) -> SavedRunRecord | None:
        run_path = self._runs_dir / env_id / f"{run_id}.json"
        if not run_path.is_file():
            return None
        return SavedRunRecord.from_dict(json.loads(run_path.read_text(encoding="utf-8")))

    def run_craftax_replay(
        self,
        env_id: str,
        *,
        execution_mode: ExecutionMode = ExecutionMode.RECORDED_REPLAY,
        session_id: str = "sess-craftax-repro",
        trial_id: str | None = None,
        columns: int = 84,
        measured_at: float = 1_700_000_000.0,
        fresh_scorer: FreshScorer | None = None,
        save_run: bool = True,
    ) -> CraftaxReplayResult:
        """Execute a verified Craftax environment in explicit recorded_replay or fresh_scoring mode."""
        installed = self.get_installed(env_id)
        if installed is None:
            raise ResearchEnvError(EnvErrorCode.NOT_INSTALLED, env_id, "environment is not installed")
        verified = self.verify_installed(env_id)
        manifest = verified.manifest
        defaults = manifest.defaults

        dataset_ref = next(
            (d for d in manifest.datasets if d.dataset_id == CRAFTAX_PUBLIC_DATASET_ID),
            manifest.datasets[0] if manifest.datasets else None,
        )
        if dataset_ref is None:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID, env_id, "environment declares no public dataset"
            )
        raw_fixture = verified.payload_files.get(dataset_ref.relpath)
        if raw_fixture is None:
            raise ResearchEnvError(
                EnvErrorCode.TAMPERED_INPUT, env_id, f"missing dataset {dataset_ref.relpath!r}"
            )
        actual_ds_sha = hashlib.sha256(raw_fixture).hexdigest()
        if not hmac.compare_digest(actual_ds_sha, dataset_ref.sha256):
            raise ResearchEnvError(
                EnvErrorCode.DIGEST_MISMATCH,
                dataset_ref.dataset_id,
                "dataset bytes failed SHA-256 verification before replay",
                expected=dataset_ref.sha256,
                actual=actual_ds_sha,
            )

        if execution_mode is ExecutionMode.RECORDED_REPLAY:
            fixture_doc = json.loads(raw_fixture.decode("utf-8"))
            baseline, candidate, provenance = load_craftax_public_pair(
                fixture_doc, receipt_path=CRAFTAX_PUBLIC_DATASET_RELPATH
            )
        elif execution_mode is ExecutionMode.FRESH_SCORING:
            if not installed.grant_approval.allow_fresh_scoring:
                raise ResearchEnvError(
                    EnvErrorCode.FRESH_SCORING_NOT_AUTHORIZED,
                    env_id,
                    "fresh_scoring requires explicit allow_fresh_scoring=True in EnvGrantApproval",
                )
            if installed.grant_approval.compute_mode is ComputeMode.DISABLED:
                raise ResearchEnvError(
                    EnvErrorCode.FRESH_SCORING_NOT_AUTHORIZED,
                    env_id,
                    "fresh_scoring refused because compute_mode is disabled",
                )
            if fresh_scorer is None:
                raise ResearchEnvError(
                    EnvErrorCode.FRESH_SCORING_NOT_AUTHORIZED,
                    env_id,
                    "fresh_scoring requires an explicit fresh_scorer executor; never falls back to recorded replay",
                )
            fixture_doc = json.loads(raw_fixture.decode("utf-8"))
            seeds = tuple(int(p["seed"]) for p in fixture_doc["pairs"][: defaults.seeds])
            baseline, candidate, provenance = fresh_scorer(seeds, defaults.max_steps)
        else:
            raise ResearchEnvError(
                EnvErrorCode.BUNDLE_INVALID,
                env_id,
                f"unsupported execution mode {execution_mode!r}",
            )

        wf_spec = manifest.workflows[0]
        run_id = f"run-{execution_mode.value}-{uuid.uuid4().hex[:10]}"
        eff_trial_id = trial_id or f"{env_id}:{manifest.version}:{execution_mode.value}"

        evaluator = PairedConfidenceEvaluator(name=manifest.evaluator.evaluator_name)
        eval_executor = make_evaluator_executor(
            evaluator,
            baseline_node_id="load_baseline",
            candidate_node_id="load_candidate",
            provenance=provenance,
            rule=manifest.evaluator.decision_rule,
            session_id=session_id,
            plugin_id="craftax",
            plugin_revision=manifest.version,
            now=measured_at,
        )

        views_holder: dict[str, Any] = {}

        def _publish_views(ctx: Any) -> dict[str, str]:
            eval_res = ctx.upstream_outputs["evaluate_paired"]
            surv_surfaces, ach_surfaces = build_craftax_evidence_views(
                eval_res,
                session_id=session_id,
                trial_id=eff_trial_id,
                measured_at=measured_at,
                columns=columns,
            )
            views_holder["survival"] = surv_surfaces
            views_holder["achievements"] = ach_surfaces
            return {
                "survival_view": surv_surfaces.desktop["view_id"],
                "achievements_view": ach_surfaces.desktop["view_id"],
            }

        runner = WorkflowRunner(
            wf_spec.graph,
            executors={
                "load_baseline": lambda _ctx: baseline,
                "load_candidate": lambda _ctx: candidate,
                "evaluate_paired": eval_executor,
                "publish_views": _publish_views,
            },
        )
        checkpoint = runner.run()
        eval_result = checkpoint.receipts["evaluate_paired"].output

        replay_result = CraftaxReplayResult(
            run_id=run_id,
            env_id=manifest.env_id,
            env_version=manifest.version,
            bundle_digest=verified.lockfile.bundle_digest,
            dataset_sha256=actual_ds_sha,
            execution_mode=execution_mode,
            baseline_rev=eval_result.provenance.baseline_rev,
            candidate_rev=eval_result.provenance.candidate_rev,
            evaluation=eval_result,
            survival_surfaces=views_holder["survival"],
            achievements_surfaces=views_holder["achievements"],
            workflow_checkpoint=checkpoint,
        )

        if save_run:
            self._save_run(
                SavedRunRecord(
                    run_id=run_id,
                    env_id=manifest.env_id,
                    env_version=manifest.version,
                    bundle_digest=verified.lockfile.bundle_digest,
                    execution_mode=execution_mode,
                    baseline_rev=replay_result.baseline_rev,
                    candidate_rev=replay_result.candidate_rev,
                    decision=eval_result.decision,
                    mean_step_delta=eval_result.mean_step_delta,
                    baseline_mean_steps=eval_result.baseline_mean_steps,
                    candidate_mean_steps=eval_result.candidate_mean_steps,
                    baseline_mean_achievements=eval_result.baseline_mean_achievements,
                    candidate_mean_achievements=eval_result.candidate_mean_achievements,
                    result_sha256=eval_result.result_sha256,
                    dataset_sha256=actual_ds_sha,
                    recorded_at=datetime.now(UTC).isoformat(),
                )
            )
        return replay_result
