"""Multi-provider ModelProviderService adapters with strict capability and refusal contracts (SUB-593).

Implements one shared `ModelProviderService` contract across Synth (including
`inkling-2-mini` and `ember-1.1`), ChatGPT/Codex, DeepSeek, and Local providers.
Every adapter validates enablement, credentials, catalog eligibility/revocation,
and `effort`/`tier`/`streaming`/`tools` capabilities BEFORE sending, reports exact
typed refusal/fault reasons without silent rerouting or policy/billing changes,
supports cooperative cancellation, preserves `None` vs measured `0` usage
attribution, and produces deterministic replay records.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from synth_code.model_runtime.catalog_cache import (
    CatalogAuthorizationError,
    CatalogModelEntry,
    CatalogPage,
    CatalogPartitionKey,
    FetchResponse,
    FetchStatus,
    ModelCatalogCache,
)
from synth_code.model_runtime.code_mode import CancellationToken

from ._provider_transport import (
    PROVIDER_CODEX,
    PROVIDER_DEEPSEEK,
    PROVIDER_LOCAL,
    PROVIDER_SYNTH,
    ProviderCredentials,
    ProviderTransport,
    ScriptedProviderTransport,
    ScriptedTransportReply,
    TransportFaultError,
    TransportResult,
    build_usage_attribution,
    default_codex_models,
    default_deepseek_models,
    default_local_models,
    default_synth_models,
)
from .contracts import (
    HARNESS_SERVICE_VERSION,
    INTERFACE_MODEL_PROVIDER,
    ModelCallStatus,
    ModelCapability,
    ModelProviderError,
    ModelRequest,
    ModelResponse,
    ProviderFailureReason,
    ProviderReplayRecord,
    ServiceProvenance,
    compute_provenance_digest,
    require_non_empty,
)

__all__ = (
    "PROVIDER_CODEX",
    "PROVIDER_DEEPSEEK",
    "PROVIDER_LOCAL",
    "PROVIDER_SYNTH",
    "BaseModelProviderAdapter",
    "CodexModelProviderAdapter",
    "DeepSeekModelProviderAdapter",
    "LocalModelProviderAdapter",
    "MultiProviderModelService",
    "ProviderCredentials",
    "ProviderTransport",
    "ScriptedProviderTransport",
    "ScriptedTransportReply",
    "SynthModelProviderAdapter",
    "TransportFaultError",
    "TransportResult",
    "build_usage_attribution",
    "default_codex_models",
    "default_deepseek_models",
    "default_local_models",
    "default_multi_provider_service",
    "default_synth_models",
)


def _capability_to_catalog_entry(cap: ModelCapability) -> CatalogModelEntry:
    return CatalogModelEntry(
        model_id=cap.model_id,
        provider=cap.provider_id,
        display_name=cap.display_name,
        efforts=tuple(sorted(cap.supported_efforts)),
        default_effort=cap.default_effort,
        service_tiers=tuple(sorted(cap.supported_tiers)),
        requires_paid_or_restricted_auth=cap.requires_paid_or_restricted_auth,
        eligible=cap.eligible,
        availability_reason=cap.availability_reason,
        metadata=(
            ("billing_source", cap.billing_source),
            ("default_tier", cap.default_tier),
            ("supports_streaming", cap.supports_streaming),
            ("supports_tools", cap.supports_tools),
        ),
    )


def _catalog_entry_to_capability(entry: CatalogModelEntry) -> ModelCapability:
    meta = dict(entry.metadata)
    tiers = frozenset(entry.service_tiers) if entry.service_tiers else frozenset({"standard"})
    default_tier = str(meta.get("default_tier", "standard"))
    if default_tier not in tiers:
        default_tier = sorted(tiers)[0]
    return ModelCapability(
        provider_id=entry.provider,
        model_id=entry.model_id,
        display_name=entry.display_name,
        supported_efforts=frozenset(entry.efforts),
        default_effort=entry.default_effort,
        supported_tiers=tiers,
        default_tier=default_tier,
        supports_streaming=bool(meta.get("supports_streaming", True)),
        supports_tools=bool(meta.get("supports_tools", True)),
        eligible=entry.eligible,
        billing_source=str(meta.get("billing_source", f"{entry.provider}_billing")),
        requires_paid_or_restricted_auth=entry.requires_paid_or_restricted_auth,
        availability_reason=entry.availability_reason,
    )


class BaseModelProviderAdapter:
    """Shared fail-closed ModelProviderService contract for one model provider."""

    def __init__(
        self,
        *,
        provider_id: str,
        models: Sequence[ModelCapability],
        credentials: ProviderCredentials,
        transport: ProviderTransport | None = None,
        enabled: bool = True,
        package_id: str | None = None,
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
        endpoint: str | None = None,
        account_id: str = "local-account",
        org_id: str = "local-org",
        workspace_id: str = "local-workspace",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._provider_id = require_non_empty(provider_id, "provider_id")
        self._credentials = credentials
        self._transport: ProviderTransport = transport or ScriptedProviderTransport()
        self._enabled = bool(enabled)
        self._clock = clock
        self._catalog_revision_counter = 1
        self._partition = CatalogPartitionKey(
            endpoint=endpoint or f"https://{self._provider_id}.synth.invalid/v1",
            provider=self._provider_id,
            account_id=account_id,
            org_id=org_id,
            workspace_id=workspace_id,
            policy_rev="pol-1",
            client_rev=version,
        )
        self._catalog_cache = ModelCatalogCache(clock=clock)
        self._catalog_cache.activate_scope(self._partition)
        pkg = package_id or f"synth.provider.{self._provider_id}"
        sid = f"synth.provider.{self._provider_id}"
        self._provenance = ServiceProvenance(
            service_id=sid,
            interface_name=INTERFACE_MODEL_PROVIDER,
            package_id=pkg,
            version=version,
            digest=compute_provenance_digest(
                service_id=sid,
                interface_name=INTERFACE_MODEL_PROVIDER,
                package_id=pkg,
                version=version,
                contract_metadata={"provider_id": self._provider_id},
            ),
            profile_name=profile_name,
        )
        self._refresh_catalog(models, revision="rev-1")

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    @property
    def transport(self) -> ProviderTransport:
        return self._transport

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def catalog_cache(self) -> ModelCatalogCache:
        return self._catalog_cache

    @property
    def partition(self) -> CatalogPartitionKey:
        return self._partition

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def set_credentials(self, credentials: ProviderCredentials) -> None:
        self._credentials = credentials

    def update_catalog(
        self,
        models: Sequence[ModelCapability],
        *,
        revision: str | None = None,
    ) -> tuple[ModelCapability, ...]:
        """Refresh eligible models dynamically without rebuilding runtime or client."""
        self._catalog_revision_counter += 1
        rev = revision or f"rev-{self._catalog_revision_counter}"
        self._refresh_catalog(models, revision=rev)
        return self.discover_models()

    def register_discovered_model(self, model: ModelCapability) -> tuple[ModelCapability, ...]:
        """Add or update one model in the live catalog without rebuilding runtime or clients."""
        if model.provider_id != self._provider_id:
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=model.model_id,
                detail=f"model provider {model.provider_id!r} does not match adapter {self._provider_id!r}",
                capability="provider_id",
            )
        current = [cap for cap in self.discover_models() if cap.model_id != model.model_id]
        current.append(model)
        return self.update_catalog(current)

    def revoke_model(self, model_id: str, *, reason: str = "model_grant_revoked") -> None:
        """Revoke dispatch authorization for one model without altering active drafts."""
        self._catalog_cache.revoke_grant(self._partition, reason=reason, model_ids=(model_id,))

    def discover_models(self, *, provider_id: str | None = None) -> tuple[ModelCapability, ...]:
        if provider_id is not None and provider_id != self._provider_id:
            return ()
        snapshot = self._catalog_cache.get(self._partition, allow_bundled=False)
        if snapshot is None:
            return ()
        revoked = snapshot.revoked_model_ids
        return tuple(
            _catalog_entry_to_capability(entry)
            for entry in snapshot.models
            if entry.model_id not in revoked
        )

    def validate_request(self, request: ModelRequest) -> ModelCapability:
        """Fail closed BEFORE sending on disable, missing creds, revocation, or unsupported caps."""
        if request.provider_id != self._provider_id:
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=request.provider_id,
                model_id=request.model_id,
                detail=f"adapter {self._provider_id!r} refused request targeting {request.provider_id!r}",
                capability="provider_id",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        if not self._enabled:
            raise ModelProviderError(
                ProviderFailureReason.PROVIDER_DISABLED,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"provider {self._provider_id!r} is disabled",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        if not self._credentials.present:
            raise ModelProviderError(
                ProviderFailureReason.CREDENTIALS_MISSING,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"credentials missing for {self._credentials.credential_ref!r}",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )

        snapshot = self._catalog_cache.get(self._partition, allow_bundled=False)
        if snapshot is not None and request.model_id in snapshot.revoked_model_ids:
            raise ModelProviderError(
                ProviderFailureReason.MODEL_REVOKED,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"model {request.model_id!r} was revoked ({snapshot.stale_reason or 'revoked'})",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )

        try:
            entry = self._catalog_cache.require_dispatch_authorization(
                self._partition,
                request.model_id,
                paid_or_restricted=True,
            )
        except CatalogAuthorizationError as exc:
            reason = (
                ProviderFailureReason.MODEL_NOT_FOUND
                if exc.code == "model_not_in_catalog"
                else ProviderFailureReason.MODEL_REVOKED
            )
            raise ModelProviderError(
                reason,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=exc.message,
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            ) from exc

        cap = _catalog_entry_to_capability(entry)
        self._validate_capabilities(request, cap)
        return cap

    def invoke(
        self,
        request: ModelRequest,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ModelResponse:
        cap = self.validate_request(request)
        effective_billing = request.billing_source or cap.billing_source
        replay_key = request.replay_key()

        if cancellation is not None and cancellation.is_cancelled:
            usage = build_usage_attribution(
                provider_id=self._provider_id,
                model_id=request.model_id,
                billing_source=effective_billing,
                usage_payload=None,
                unavailable_reason="cancelled_before_send",
            )
            detail = cancellation.reason or "cancelled_before_send"
            record = ProviderReplayRecord(
                replay_key=replay_key,
                provider_id=self._provider_id,
                model_id=request.model_id,
                billing_source=effective_billing,
                approval_policy=request.approval_policy,
                status=ModelCallStatus.CANCELLED,
                output_text="",
                chunks=(),
                tool_calls=(),
                usage=usage,
                provenance=self._provenance,
                failure_reason=ProviderFailureReason.CANCELLED,
                failure_detail=detail,
            )
            return ModelResponse(
                request_id=request.request_id,
                provider_id=self._provider_id,
                model_id=request.model_id,
                billing_source=effective_billing,
                approval_policy=request.approval_policy,
                status=ModelCallStatus.CANCELLED,
                output_text="",
                chunks=(),
                tool_calls=(),
                usage=usage,
                provenance=self._provenance,
                replay_record=record,
                replayed=False,
                failure_reason=ProviderFailureReason.CANCELLED,
                failure_detail=detail,
            )

        try:
            raw = self._transport.invoke(request, cap, cancellation=cancellation)
        except Exception as exc:
            raise ModelProviderError(
                ProviderFailureReason.PROVIDER_FAULT,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"{type(exc).__name__}: {exc}",
                billing_source=effective_billing,
                approval_policy=request.approval_policy,
            ) from exc

        usage = build_usage_attribution(
            provider_id=self._provider_id,
            model_id=request.model_id,
            billing_source=effective_billing,
            usage_payload=raw.usage_payload,
            unavailable_reason=raw.usage_unavailable_reason,
        )
        status = ModelCallStatus.CANCELLED if raw.cancelled else ModelCallStatus.COMPLETED
        failure_reason = ProviderFailureReason.CANCELLED if raw.cancelled else None
        failure_detail = raw.cancel_reason if raw.cancelled else None

        record = ProviderReplayRecord(
            replay_key=replay_key,
            provider_id=self._provider_id,
            model_id=request.model_id,
            billing_source=effective_billing,
            approval_policy=request.approval_policy,
            status=status,
            output_text=raw.output_text,
            chunks=raw.chunks,
            tool_calls=raw.tool_calls,
            usage=usage,
            provenance=self._provenance,
            failure_reason=failure_reason,
            failure_detail=failure_detail,
        )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self._provider_id,
            model_id=request.model_id,
            billing_source=effective_billing,
            approval_policy=request.approval_policy,
            status=status,
            output_text=raw.output_text,
            chunks=raw.chunks,
            tool_calls=raw.tool_calls,
            usage=usage,
            provenance=self._provenance,
            replay_record=record,
            replayed=False,
            failure_reason=failure_reason,
            failure_detail=failure_detail,
        )

    def replay(
        self,
        record: ProviderReplayRecord,
        request: ModelRequest,
    ) -> ModelResponse:
        """Deterministically replay a recorded provider invocation with zero live transport calls."""
        if record.provider_id != self._provider_id or request.provider_id != self._provider_id:
            raise ModelProviderError(
                ProviderFailureReason.REPLAY_MISMATCH,
                provider_id=request.provider_id,
                model_id=request.model_id,
                detail=(
                    f"replay provider mismatch: adapter={self._provider_id!r} "
                    f"record={record.provider_id!r} request={request.provider_id!r}"
                ),
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        expected_key = request.replay_key()
        if record.replay_key != expected_key:
            raise ModelProviderError(
                ProviderFailureReason.REPLAY_MISMATCH,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"replay_key mismatch: expected {expected_key}, got {record.replay_key}",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=record.provider_id,
            model_id=record.model_id,
            billing_source=record.billing_source,
            approval_policy=record.approval_policy,
            status=record.status,
            output_text=record.output_text,
            chunks=record.chunks,
            tool_calls=record.tool_calls,
            usage=record.usage,
            provenance=record.provenance,
            replay_record=record,
            replayed=True,
            failure_reason=record.failure_reason,
            failure_detail=record.failure_detail,
        )

    def _validate_capabilities(self, request: ModelRequest, cap: ModelCapability) -> None:
        if request.billing_source is not None and request.billing_source != cap.billing_source:
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=(
                    f"requested billing_source {request.billing_source!r} does not match "
                    f"model billing_source {cap.billing_source!r}"
                ),
                capability="billing_source",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        if request.effort is not None and request.effort not in cap.supported_efforts:
            supported = ", ".join(sorted(cap.supported_efforts)) or "none"
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"effort {request.effort!r} is unsupported for {request.model_id!r} (supported: {supported})",
                capability="effort",
                billing_source=cap.billing_source,
                approval_policy=request.approval_policy,
            )
        if request.service_tier not in cap.supported_tiers:
            supported = ", ".join(sorted(cap.supported_tiers)) or "none"
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=(
                    f"service_tier {request.service_tier!r} is unsupported for {request.model_id!r} "
                    f"(supported: {supported})"
                ),
                capability="tier",
                billing_source=cap.billing_source,
                approval_policy=request.approval_policy,
            )
        if request.stream and not cap.supports_streaming:
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"streaming is unsupported for {request.model_id!r}",
                capability="streaming",
                billing_source=cap.billing_source,
                approval_policy=request.approval_policy,
            )
        if request.tools and not cap.supports_tools:
            raise ModelProviderError(
                ProviderFailureReason.UNSUPPORTED_CAPABILITY,
                provider_id=self._provider_id,
                model_id=request.model_id,
                detail=f"tool calling is unsupported for {request.model_id!r}",
                capability="tools",
                billing_source=cap.billing_source,
                approval_policy=request.approval_policy,
            )

    def _refresh_catalog(self, models: Sequence[ModelCapability], *, revision: str) -> None:
        entries = tuple(_capability_to_catalog_entry(m) for m in models)

        def _fetcher(_partition: CatalogPartitionKey, _etag: str | None) -> FetchResponse:
            return FetchResponse(
                status=FetchStatus.OK,
                catalog_revision=revision,
                etag=f"etag-{revision}",
                pages=(
                    CatalogPage(
                        page_index=0,
                        total_pages=1,
                        catalog_revision=revision,
                        items=entries,
                        etag=f"etag-{revision}",
                    ),
                ),
                ttl_seconds=3600.0,
            )

        self._catalog_cache.refresh(self._partition, _fetcher, force=True)


class SynthModelProviderAdapter(BaseModelProviderAdapter):
    """Synth provider adapter supporting `inkling-2-mini`, `ember-1.1`, and discovered models."""

    def __init__(
        self,
        *,
        models: Sequence[ModelCapability] | None = None,
        credentials: ProviderCredentials | None = None,
        transport: ProviderTransport | None = None,
        enabled: bool = True,
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_SYNTH,
            models=default_synth_models() if models is None else models,
            credentials=credentials or ProviderCredentials(present=True, credential_ref="synth:lease"),
            transport=transport,
            enabled=enabled,
            package_id="synth.provider.synth",
            version=version,
            profile_name=profile_name,
        )


class CodexModelProviderAdapter(BaseModelProviderAdapter):
    """ChatGPT / Codex subscription provider adapter."""

    def __init__(
        self,
        *,
        models: Sequence[ModelCapability] | None = None,
        credentials: ProviderCredentials | None = None,
        transport: ProviderTransport | None = None,
        enabled: bool = True,
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_CODEX,
            models=default_codex_models() if models is None else models,
            credentials=credentials
            or ProviderCredentials(present=True, credential_ref="codex:oauth_session"),
            transport=transport,
            enabled=enabled,
            package_id="synth.provider.codex",
            version=version,
            profile_name=profile_name,
        )


class DeepSeekModelProviderAdapter(BaseModelProviderAdapter):
    """Separate DeepSeek provider adapter adhering to the identical ModelProviderService contract."""

    def __init__(
        self,
        *,
        models: Sequence[ModelCapability] | None = None,
        credentials: ProviderCredentials | None = None,
        transport: ProviderTransport | None = None,
        enabled: bool = True,
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_DEEPSEEK,
            models=default_deepseek_models() if models is None else models,
            credentials=credentials
            or ProviderCredentials(present=True, credential_ref="deepseek:api_key"),
            transport=transport,
            enabled=enabled,
            package_id="synth.provider.deepseek",
            version=version,
            profile_name=profile_name,
        )


class LocalModelProviderAdapter(BaseModelProviderAdapter):
    """Separate local provider adapter adhering to the identical ModelProviderService contract."""

    def __init__(
        self,
        *,
        models: Sequence[ModelCapability] | None = None,
        credentials: ProviderCredentials | None = None,
        transport: ProviderTransport | None = None,
        enabled: bool = True,
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        super().__init__(
            provider_id=PROVIDER_LOCAL,
            models=default_local_models() if models is None else models,
            credentials=credentials
            or ProviderCredentials(present=True, credential_ref="local:runtime_socket"),
            transport=transport,
            enabled=enabled,
            package_id="synth.provider.local",
            version=version,
            profile_name=profile_name,
        )


class MultiProviderModelService:
    """Composes multiple provider adapters under one ModelProviderService without silent fallback."""

    def __init__(
        self,
        adapters: Sequence[BaseModelProviderAdapter],
        *,
        service_id: str = "synth.harness.model_provider",
        package_id: str = "synth.builtin.harness",
        version: str = HARNESS_SERVICE_VERSION,
        profile_name: str = "default",
    ) -> None:
        self._adapters: dict[str, BaseModelProviderAdapter] = {}
        for adapter in adapters:
            if adapter.provider_id in self._adapters:
                raise ValueError(f"duplicate provider adapter {adapter.provider_id!r}")
            self._adapters[adapter.provider_id] = adapter
        self._provenance = ServiceProvenance(
            service_id=service_id,
            interface_name=INTERFACE_MODEL_PROVIDER,
            package_id=package_id,
            version=version,
            digest=compute_provenance_digest(
                service_id=service_id,
                interface_name=INTERFACE_MODEL_PROVIDER,
                package_id=package_id,
                version=version,
                contract_metadata={"providers": sorted(self._adapters)},
            ),
            profile_name=profile_name,
        )

    @property
    def provenance(self) -> ServiceProvenance:
        return self._provenance

    def adapter(self, provider_id: str) -> BaseModelProviderAdapter:
        found = self._adapters.get(provider_id)
        if found is None:
            raise ModelProviderError(
                ProviderFailureReason.PROVIDER_DISABLED,
                provider_id=provider_id,
                model_id="*",
                detail=f"provider {provider_id!r} is not registered in this profile",
            )
        return found

    def provider_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._adapters))

    def discover_models(self, *, provider_id: str | None = None) -> tuple[ModelCapability, ...]:
        if provider_id is not None:
            adapter = self._adapters.get(provider_id)
            return () if adapter is None else adapter.discover_models(provider_id=provider_id)
        discovered: list[ModelCapability] = []
        for pid in sorted(self._adapters):
            discovered.extend(self._adapters[pid].discover_models(provider_id=pid))
        return tuple(discovered)

    def validate_request(self, request: ModelRequest) -> ModelCapability:
        return self._require_adapter_for_request(request).validate_request(request)

    def invoke(
        self,
        request: ModelRequest,
        *,
        cancellation: CancellationToken | None = None,
    ) -> ModelResponse:
        return self._require_adapter_for_request(request).invoke(request, cancellation=cancellation)

    def replay(self, record: ProviderReplayRecord, request: ModelRequest) -> ModelResponse:
        return self._require_adapter_for_request(request).replay(record, request)

    def _require_adapter_for_request(self, request: ModelRequest) -> BaseModelProviderAdapter:
        adapter = self._adapters.get(request.provider_id)
        if adapter is None:
            raise ModelProviderError(
                ProviderFailureReason.PROVIDER_DISABLED,
                provider_id=request.provider_id,
                model_id=request.model_id,
                detail=f"provider {request.provider_id!r} is not registered; refusing silent reroute",
                billing_source=request.billing_source,
                approval_policy=request.approval_policy,
            )
        return adapter


def default_multi_provider_service(
    *,
    profile_name: str = "default",
    version: str = HARNESS_SERVICE_VERSION,
) -> MultiProviderModelService:
    """Create the default shipped MultiProviderModelService with Synth, Codex, DeepSeek, and Local."""
    return MultiProviderModelService(
        adapters=(
            SynthModelProviderAdapter(version=version, profile_name=profile_name),
            CodexModelProviderAdapter(version=version, profile_name=profile_name),
            DeepSeekModelProviderAdapter(version=version, profile_name=profile_name),
            LocalModelProviderAdapter(version=version, profile_name=profile_name),
        ),
        profile_name=profile_name,
        version=version,
    )
