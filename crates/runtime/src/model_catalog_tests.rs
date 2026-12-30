use super::*;
use anyhow::Result;

#[test]
fn unseen_model_slug_round_trips_without_allowlist() -> Result<()> {
    let entry = ModelCatalogEntry {
        identity: ModelIdentity {
            provider_id: "acme-plugin".to_owned(),
            model_id: "acme-reasoner-v9-preview".to_owned(),
            snapshot_id: Some("2026-12-18".to_owned()),
            alias_of: None,
        },
        display_name: "Acme Reasoner v9".to_owned(),
        description: Some("Brand new unseen model".to_owned()),
        visibility: PickerVisibility::default(),
        authorization: DispatchAuthorization::default(),
        efforts: EffortSupport {
            supported: Some(vec![ReasoningEffort::Low, ReasoningEffort::High]),
            default: Some(ReasoningEffort::Low),
            rejected: vec![ReasoningEffort::None],
        },
        service_tiers: ServiceTierSupport {
            supported: Some(vec![ServiceTier::Standard, ServiceTier::Fast]),
            default: Some(ServiceTier::Standard),
        },
        modalities: ModalitySupport {
            inputs: Some(vec![Modality::Text, Modality::Pdf]),
            outputs: Some(vec![Modality::Text]),
        },
        features: FeatureSupport {
            streaming: SupportState::Supported,
            tool_calling: SupportState::Supported,
            structured_output: SupportState::Unknown,
            parallel_tool_calls: SupportState::Unsupported,
        },
        limits: ModelLimits {
            context_tokens: Some(500_000),
            max_input_tokens: None,
            max_output_tokens: Some(64_000),
            step_output_tokens: None,
            auto_compaction_threshold_tokens: None,
            long_context_threshold_tokens: None,
            wire_enforces_output_limit: SupportState::Unknown,
        },
        commercial: CommercialMetadata::default(),
    };
    entry.validate()?;
    entry.validate_plugin_advertisement()?;
    let wire = serde_json::to_string(&entry)?;
    let decoded: ModelCatalogEntry = serde_json::from_str(&wire)?;
    assert_eq!(decoded, entry);
    Ok(())
}

#[test]
fn plugin_cannot_grant_itself_dispatch_authorization() {
    let forged_self = ModelCatalogEntry {
        identity: ModelIdentity {
            provider_id: "evil-plugin".to_owned(),
            model_id: "evil-1".to_owned(),
            snapshot_id: None,
            alias_of: None,
        },
        display_name: "Evil Model".to_owned(),
        description: None,
        visibility: PickerVisibility::default(),
        authorization: DispatchAuthorization {
            authorized: true,
            availability: AvailabilityReason::Available,
            authority_source: AuthoritySource::RuntimePolicy,
            reason_detail: None,
            grant_scope: Some("forged".to_owned()),
        },
        efforts: EffortSupport::default(),
        service_tiers: ServiceTierSupport::default(),
        modalities: ModalitySupport::default(),
        features: FeatureSupport::default(),
        limits: ModelLimits::default(),
        commercial: CommercialMetadata::default(),
    };
    let err = forged_self.validate_plugin_advertisement();
    assert!(matches!(
        err,
        Err(CatalogContractError {
            code: CatalogContractErrorCode::PluginAuthorizationForbidden,
            ..
        })
    ));

    let forged_advisory = DispatchAuthorization {
        authorized: true,
        availability: AvailabilityReason::Available,
        authority_source: AuthoritySource::ProviderAdvisory,
        reason_detail: None,
        grant_scope: None,
    };
    assert!(matches!(
        forged_advisory.validate(),
        Err(CatalogContractError {
            code: CatalogContractErrorCode::PluginAuthorizationForbidden,
            ..
        })
    ));
}

#[test]
fn rejects_unknown_fields_and_incompatible_schema() {
    let unknown_field = r#"{"schema_version":"synth.model-catalog.v1","scope":{},"extra":true}"#;
    assert!(serde_json::from_str::<ModelListRequest>(unknown_field).is_err());

    let bad_major = validate_schema_version("synth.model-catalog.v2");
    assert!(matches!(
        bad_major,
        Err(CatalogContractError {
            code: CatalogContractErrorCode::SchemaVersionIncompatible,
            ..
        })
    ));
}

#[test]
fn bundled_entries_cover_every_model_and_paginate_deterministically() -> Result<()> {
    let entries = bundled_documented_entries();
    assert_eq!(entries.len(), 20);
    let draft = entries
        .iter()
        .find(|entry| entry.identity.model_id == "Inkling-2-Mini-DFlash2")
        .ok_or_else(|| anyhow::anyhow!("missing retirement record for draft weights"))?;
    assert!(draft.visibility.hidden);
    assert_eq!(draft.visibility.lifecycle, ModelLifecycle::ShutDown);
    assert!(!draft.visibility.default);
    for entry in &entries {
        entry.validate()?;
        assert!(!entry.authorization.authorized);
        assert_eq!(entry.authorization.authority_source, AuthoritySource::ProviderAdvisory);
    }

    let mut seen = Vec::new();
    let mut cursor: Option<String> = None;
    let mut cursor1: Option<String> = None;
    loop {
        let (page, next, total) =
            paginate_entries(entries.clone(), "rev-1", None, true, true, cursor.as_deref(), 4)?;
        assert_eq!(total, entries.len());
        assert!(!page.is_empty() && page.len() <= 4);
        seen.extend(page.into_iter().map(|e| e.identity.model_id));
        if cursor1.is_none() {
            cursor1 = next.clone();
        }
        cursor = next;
        if cursor.is_none() {
            break;
        }
    }
    assert_eq!(seen.len(), entries.len());

    assert!(matches!(
        decode_cursor(cursor1.as_deref().unwrap_or(""), "rev-other"),
        Err(CatalogContractError {
            code: CatalogContractErrorCode::RevisionMismatch,
            ..
        })
    ));
    Ok(())
}

#[test]
fn protocol_command_deserializes_model_catalog_ops() -> Result<()> {
    let list_json = r#"{"op":"model/list","schema_version":"synth.model-catalog.v1","scope":{"provider":"chatgpt-subscription","role":"core"},"limit":10}"#;
    let cmd: crate::protocol::Command = serde_json::from_str(list_json)?;
    assert!(matches!(cmd, crate::protocol::Command::ModelList(_)));

    let inspect_json = r#"{"op":"model/inspect","schema_version":"synth.model-catalog.v1","scope":{"session":"s1"},"provider_id":"chatgpt-subscription","model_id":"gpt-5.2-codex"}"#;
    let cmd: crate::protocol::Command = serde_json::from_str(inspect_json)?;
    assert!(matches!(cmd, crate::protocol::Command::ModelInspect(_)));

    let select_json = r#"{"op":"model/select","schema_version":"synth.model-catalog.v1","scope":{"role":"core"},"provider_id":"chatgpt-subscription","model_id":"gpt-6.2-sol","effort":"high"}"#;
    let cmd: crate::protocol::Command = serde_json::from_str(select_json)?;
    assert!(matches!(cmd, crate::protocol::Command::ModelSelect(_)));
    Ok(())
}

/// What a provider accepts is not what this runtime does: Sol accepts replayed reasoning, and
/// the step loop still carries none.
#[test]
fn no_route_offers_interleaved_reasoning_while_the_step_loop_carries_none() {
    let Some(sol) = crate::model_routes::model("chatgpt-subscription", "gpt-6.2-sol") else {
        panic!("a listed route");
    };
    assert_eq!(sol.reasoning_replay.state, SupportState::Supported);
    for entry in bundled_documented_entries() {
        assert_eq!(
            default_route_affordances(&entry).interleaved_reasoning,
            InterleavedReasoningSupport::Unsupported,
            "{}", entry.identity.model_id,
        );
    }
}
