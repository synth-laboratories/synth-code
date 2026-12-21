use super::*;
use crate::model_catalog::{
    CatalogScope, CommercialMetadata, DispatchAuthorization, EffortSupport, FeatureSupport,
    InterleavedReasoningSupport, ModalitySupport, ModelIdentity, ModelLimits, PickerVisibility,
    ServiceTierSupport,
};
use crate::profiles;

struct TestDb {
    dir: std::path::PathBuf,
    db: Connection,
    run: String,
}

impl Drop for TestDb {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn setup_db(label: &str) -> Result<TestDb> {
    let dir = std::env::temp_dir().join(format!(
        "model-catalog-dispatch-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let run = format!("run-{label}");
    {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [&run])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [&run])?;
        crate::journal::append_test_fact(&tx, &run, "run.started", 0, serde_json::json!({}))?;
        tx.commit()?;
    }
    let profile: crate::roles::Profile = serde_json::from_str(
        r#"{"protocol":1,"core":"chatgpt-subscription","side":"inkling-2-mini","wake":"manual"}"#,
    )?;
    profiles::configure(&mut db, &run, profile, None)?;
    Ok(TestDb { dir, db, run })
}

fn dynamic_record(
    provider: &str,
    model: &str,
    authorized: bool,
    tiers: Vec<ServiceTier>,
    efforts: Vec<ReasoningEffort>,
    affordances: RouteRuntimeAffordances,
) -> DynamicCatalogRecord {
    DynamicCatalogRecord {
        entry: ModelCatalogEntry {
            identity: ModelIdentity {
                provider_id: provider.to_owned(),
                model_id: model.to_owned(),
                snapshot_id: None,
                alias_of: None,
            },
            display_name: format!("{provider}:{model}"),
            description: None,
            visibility: PickerVisibility::default(),
            authorization: DispatchAuthorization {
                authorized,
                availability: if authorized {
                    AvailabilityReason::Available
                } else {
                    AvailabilityReason::Unavailable
                },
                authority_source: AuthoritySource::RuntimePolicy,
                reason_detail: None,
                grant_scope: authorized.then(|| "test-grant".to_owned()),
            },
            efforts: EffortSupport {
                supported: Some(efforts),
                default: Some(ReasoningEffort::Medium),
                rejected: vec![ReasoningEffort::None],
            },
            service_tiers: ServiceTierSupport {
                supported: Some(tiers),
                default: Some(ServiceTier::Standard),
            },
            modalities: ModalitySupport::default(),
            features: FeatureSupport {
                streaming: SupportState::Supported,
                tool_calling: SupportState::Supported,
                structured_output: SupportState::Supported,
                parallel_tool_calls: SupportState::Unsupported,
            },
            limits: ModelLimits::default(),
            commercial: CommercialMetadata::default(),
        },
        affordances,
        is_dynamic: true,
    }
}

fn select_req(
    provider: &str,
    model: &str,
    effort: Option<ReasoningEffort>,
    tier: Option<ServiceTier>,
) -> ModelSelectRequest {
    ModelSelectRequest {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope: CatalogScope {
            role: Some("core".to_owned()),
            ..CatalogScope::default()
        },
        provider_id: provider.to_owned(),
        model_id: model.to_owned(),
        effort,
        service_tier: tier,
        expected_revision: None,
        preserve_history_identity: true,
    }
}

#[test]
fn dynamic_provider_and_declared_service_tiers_succeed_and_fail_closed() -> Result<()> {
    let mut t = setup_db("dynamic-tiers")?;
    let ok_rec = dynamic_record(
        "deepseek-cloud",
        "deepseek-r2",
        true,
        vec![ServiceTier::Standard, ServiceTier::Fast, ServiceTier::Pro],
        vec![ReasoningEffort::Low, ReasoningEffort::Medium, ReasoningEffort::High],
        RouteRuntimeAffordances {
            cache_preserving_effort_change: SupportState::Supported,
            persistent_reasoning: SupportState::Unsupported,
            interleaved_reasoning: InterleavedReasoningSupport::CurrentTurnReplay,
        },
    );
    let revoked_rec = dynamic_record(
        "deepseek-cloud",
        "deepseek-revoked",
        false,
        vec![ServiceTier::Standard],
        vec![ReasoningEffort::Medium],
        RouteRuntimeAffordances::default(),
    );
    register_dynamic_entries(&mut t.db, &t.run, &[ok_rec, revoked_rec])?;

    // Fast and Pro succeed because entry declares them.
    let fast = catalog_select(
        &mut t.db,
        &t.run,
        &select_req("deepseek-cloud", "deepseek-r2", Some(ReasoningEffort::High), Some(ServiceTier::Fast)),
    )?;
    assert_eq!(fast.service_tier, Some(ServiceTier::Fast));
    assert_eq!(fast.applied, SelectionApplyTiming::Immediate);

    let pro = catalog_select(
        &mut t.db,
        &t.run,
        &select_req("deepseek-cloud", "deepseek-r2", Some(ReasoningEffort::High), Some(ServiceTier::Pro)),
    )?;
    assert_eq!(pro.service_tier, Some(ServiceTier::Pro));

    // Ultrafast is NOT in declared supported tiers -> fail closed.
    assert!(catalog_select(
        &mut t.db,
        &t.run,
        &select_req("deepseek-cloud", "deepseek-r2", None, Some(ServiceTier::Ultrafast)),
    )
    .is_err());

    // Revoked / unauthorized model fails closed.
    assert!(catalog_select(
        &mut t.db,
        &t.run,
        &select_req("deepseek-cloud", "deepseek-revoked", None, None),
    )
    .is_err());

    // Unknown provider and retired provider fail closed.
    assert!(catalog_select(&mut t.db, &t.run, &select_req("unregistered", "m1", None, None)).is_err());
    assert!(catalog_select(&mut t.db, &t.run, &select_req("codex", "gpt-5.3-codex", None, None)).is_err());
    // Shut-down bundled model fails closed.
    assert!(catalog_select(&mut t.db, &t.run, &select_req("chatgpt-subscription", "gpt-5.2-codex", None, None)).is_err());
    Ok(())
}

#[test]
fn core_withdrawal_stops_new_and_queued_inputs_without_a_turn() -> Result<()> {
    use engine_core::{
        input_queue::{Part, Submission},
        lifecycle::EntityId,
    };

    let mut t = setup_db("core-route-withdrawal")?;
    let provider = "chatgpt-subscription";
    let model = crate::models::selected(&t.db, &t.run, "core", provider)?
        .ok_or_else(|| anyhow::anyhow!("configured Core route"))?;
    let entry = |authorized| dynamic_record(
        provider,
        &model,
        authorized,
        vec![ServiceTier::Standard],
        vec![ReasoningEffort::Medium],
        RouteRuntimeAffordances::default(),
    );
    let request = |id: &str| Submission {
        id: EntityId(id.to_owned()),
        target: EntityId("core".to_owned()),
        parts: vec![Part::Text { text: "Keep my draft".to_owned() }],
        expected_turn_id: None,
        cause_seq: None,
    };
    let count = |db: &Connection, kind: &str| db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
        params![t.run, kind],
        |row| row.get::<_, i64>(0),
    );

    register_dynamic_entries(&mut t.db, &t.run, &[entry(true)])?;
    crate::input_queue::submit(&mut t.db, &t.run, request("early"))?;
    register_dynamic_entries(&mut t.db, &t.run, &[entry(false)])?;
    // An old idempotency key returns its original receipt, never a second input.
    crate::input_queue::submit(&mut t.db, &t.run, request("early"))?;
    let error = crate::input_queue::submit(&mut t.db, &t.run, request("late"))
        .err()
        .ok_or_else(|| anyhow::anyhow!("withdrawal must refuse a fresh submit"))?;
    assert_eq!(
        error.downcast_ref::<crate::fault::Refusal>().map(|r| r.failed_check),
        Some("model_dispatch_authorized")
    );
    let (_, profile) = profiles::load_active(&t.db, &t.run)?;
    let snapshot = crate::models::snapshot(&t.db, &t.run, Some(&profile))?;
    let targets = serde_json::to_value(&snapshot.targets)?;
    assert_eq!(targets[0]["role"], "core");
    assert_eq!(targets[0]["model"], model);
    assert_eq!(targets[0]["dispatch_refusal"], "model_dispatch_authorized");
    assert!(targets[1].get("dispatch_refusal").is_none());
    assert!(crate::input_queue::claim(&mut t.db)?.is_none());
    assert!(crate::input_queue::claim(&mut t.db)?.is_none());
    assert_eq!(count(&t.db, "input.received")?, 1);
    assert_eq!(count(&t.db, "input.not_delivered")?, 1);
    let denied_check: String = t.db.query_row(
        "SELECT json_extract(payload, '$.refusal.failed_check')
         FROM events WHERE run=?1 AND kind='input.not_delivered'",
        [&t.run],
        |row| row.get(0),
    )?;
    assert_eq!(denied_check, "model_dispatch_authorized");
    let selection = crate::models::set(
        &mut t.db, &t.run, "core", profile.core, Some(&model), None,
    );
    let denied = selection
        .err()
        .ok_or_else(|| anyhow::anyhow!("legacy selection must refuse a withdrawn route"))?;
    assert_eq!(
        denied.downcast_ref::<crate::fault::Refusal>().map(|r| r.failed_check),
        Some("model_dispatch_authorized")
    );
    for kind in ["input.admitted", "turn.reserved", "turn.started", "effect.dispatching"] {
        assert_eq!(count(&t.db, kind)?, 0, "unexpected {kind}");
    }
    register_dynamic_entries(&mut t.db, &t.run, &[entry(true)])?;
    crate::input_queue::submit(&mut t.db, &t.run, request("restored"))?;
    assert_eq!(count(&t.db, "input.received")?, 2);
    Ok(())
}

#[test]
fn core_withdrawal_refuses_settings_for_the_exact_model() -> Result<()> {
    use crate::models::{self, Provider, STANDARD_SERVICE_TIER};

    let mut t = setup_db("core-withdrawal-settings")?;
    let provider = Provider::ChatGptSubscription;
    let provider_id = provider.id();
    let withdrawn = models::CHATGPT_SUBSCRIPTION_DEFAULT_MODEL;
    let alternative = "gpt-6.3-astra";
    let select_withdrawn = select_req(provider_id, withdrawn, None, Some(ServiceTier::Standard));
    let select_alternative = select_req(provider_id, alternative, None, Some(ServiceTier::Standard));
    let expect_withdrawn = |error: anyhow::Error| {
        assert_eq!(
            error.downcast_ref::<crate::fault::Refusal>().map(|r| r.failed_check),
            Some("model_dispatch_authorized"),
        );
    };

    models::set(&mut t.db, &t.run, "core", provider, Some(withdrawn), None)?;
    models::set_service_tier(&mut t.db, &t.run, "core", provider, withdrawn, STANDARD_SERVICE_TIER)?;
    crate::model_catalog::withdraw_core_for_test(&mut t.db, &t.run, provider_id, withdrawn)?;

    expect_withdrawn(
        models::set_service_tier(
            &mut t.db, &t.run, "core", provider, withdrawn, STANDARD_SERVICE_TIER,
        )
        .err()
        .ok_or_else(|| anyhow::anyhow!("the tier no-op must still check the selected model"))?,
    );
    expect_withdrawn(
        models::set(
            &mut t.db, &t.run, "core", provider, Some(withdrawn), None,
        )
        .err()
        .ok_or_else(|| anyhow::anyhow!("the model no-op must still check the selected model"))?,
    );
    expect_withdrawn(
        catalog_select(&mut t.db, &t.run, &select_withdrawn)
            .err()
            .ok_or_else(|| anyhow::anyhow!("catalog selection must check the requested model"))?,
    );

    catalog_select(&mut t.db, &t.run, &select_alternative)?;
    models::set_service_tier(&mut t.db, &t.run, "core", provider, alternative, STANDARD_SERVICE_TIER)?;
    t.db.execute(
        "INSERT INTO pending_settings(run, role, provider, model, effort, seq)
         SELECT run, 'core', ?2, NULL, NULL, max(seq)
         FROM profiles WHERE run=?1 GROUP BY run",
        params![t.run, provider_id],
    )?;
    let prior = crate::settings_boundary::pending(&t.db, &t.run, "core")?
        .ok_or_else(|| anyhow::anyhow!("legacy reset must be staged"))?;
    let head = |db: &Connection| {
        db.query_row("SELECT max(seq) FROM events WHERE run=?1", [&t.run], |row| row.get::<_, i64>(0))
    };
    let before = head(&t.db)?;
    expect_withdrawn(
        models::set(&mut t.db, &t.run, "core", provider, None, None)
            .err()
            .ok_or_else(|| anyhow::anyhow!("reset must check the provider default"))?,
    );
    expect_withdrawn(
        crate::settings_boundary::apply_now(&mut t.db, &t.run, "core")
            .err()
            .ok_or_else(|| anyhow::anyhow!("a queued reset must check the provider default at application"))?,
    );
    assert_eq!(head(&t.db)?, before);
    assert_eq!(models::selected(&t.db, &t.run, "core", provider_id)?.as_deref(), Some(alternative));
    assert_eq!(crate::settings_boundary::pending(&t.db, &t.run, "core")?, Some(prior));
    Ok(())
}

#[test]
fn same_key_entitlement_replacement_invalidates_the_catalog_revision() -> Result<()> {
    let mut t = setup_db("catalog-revoke")?;
    let provider = "deepseek-cloud";
    let model = "deepseek-r2";
    let entry = |authorized| {
        dynamic_record(
            provider,
            model,
            authorized,
            vec![ServiceTier::Standard],
            vec![ReasoningEffort::Medium],
            RouteRuntimeAffordances::default(),
        )
    };
    let list_request = ModelListRequest {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope: CatalogScope::default(),
        include_hidden: false,
        include_unavailable: true,
        cursor: None,
        limit: 20,
    };
    let inspect_request = ModelInspectRequest {
        schema_version: MODEL_CATALOG_SCHEMA_VERSION.to_owned(),
        scope: CatalogScope::default(),
        provider_id: provider.to_owned(),
        model_id: model.to_owned(),
    };
    register_dynamic_entries(&mut t.db, &t.run, &[entry(true)])?;
    let before = catalog_list(&t.db, &t.run, &list_request)?;
    let before_inspect = catalog_inspect(&t.db, &t.run, &inspect_request)?;
    assert_eq!(before.revision, before_inspect.revision);
    assert!(before_inspect.model.authorization.authorized);

    register_dynamic_entries(&mut t.db, &t.run, &[entry(false)])?;
    let after = catalog_list(&t.db, &t.run, &list_request)?;
    let after_inspect = catalog_inspect(&t.db, &t.run, &inspect_request)?;
    assert_eq!(before.total_count, after.total_count);
    assert_ne!(before.revision, after.revision);
    assert_eq!(after.revision, after_inspect.revision);
    assert!(!after_inspect.model.authorization.authorized);

    let mut selection = select_req(provider, model, None, None);
    selection.expected_revision = Some(before.revision);
    let Err(stale) = catalog_select(&mut t.db, &t.run, &selection) else {
        anyhow::bail!("the replaced catalog revision must be rejected");
    };
    assert_eq!(
        stale.downcast_ref::<CatalogContractError>().map(|error| error.code),
        Some(CatalogContractErrorCode::RevisionMismatch)
    );

    selection.expected_revision = Some(after.revision);
    let Err(denied) = catalog_select(&mut t.db, &t.run, &selection) else {
        anyhow::bail!("the current catalog must reject the revoked model");
    };
    assert_eq!(
        denied.downcast_ref::<crate::fault::Refusal>().map(|error| error.failed_check),
        Some("model_dispatch_authorized")
    );
    Ok(())
}

#[test]
fn selection_apply_timing_and_persistent_mode_validation() -> Result<()> {
    let mut t = setup_db("timing-persistent")?;

    // Active thread + cache-preserving route (gpt-6.3-astra) => Immediate.
    let astra = catalog_select_with_options(
        &mut t.db,
        &t.run,
        &select_req("chatgpt-subscription", "gpt-6.3-astra", Some(ReasoningEffort::High), None),
        CatalogSelectOptions {
            execution_mode: ExecutionMode::Standard,
            active_thread_override: Some(true),
        },
    )?;
    assert_eq!(astra.applied, SelectionApplyTiming::Immediate);

    // Active thread + unknown cache-preserving support (gpt-5.4) => AfterCompaction.
    let deferred = catalog_select_with_options(
        &mut t.db,
        &t.run,
        &select_req("chatgpt-subscription", "gpt-5.4", Some(ReasoningEffort::Low), None),
        CatalogSelectOptions {
            execution_mode: ExecutionMode::Standard,
            active_thread_override: Some(true),
        },
    )?;
    assert_eq!(deferred.applied, SelectionApplyTiming::AfterCompaction);

    // Persistent mode succeeds on gpt-6.3-astra with effort=None.
    let persistent_ok = catalog_select_with_options(
        &mut t.db,
        &t.run,
        &select_req("chatgpt-subscription", "gpt-6.3-astra", None, None),
        CatalogSelectOptions {
            execution_mode: ExecutionMode::Persistent,
            active_thread_override: Some(false),
        },
    )?;
    assert_eq!(persistent_ok.model_id, "gpt-6.3-astra");

    // Persistent mode rejects fixed effort on gpt-6.3-astra and rejects ineligible models.
    assert!(catalog_select_with_options(
        &mut t.db,
        &t.run,
        &select_req("chatgpt-subscription", "gpt-6.3-astra", Some(ReasoningEffort::High), None),
        CatalogSelectOptions {
            execution_mode: ExecutionMode::Persistent,
            active_thread_override: Some(false),
        },
    )
    .is_err());
    assert!(catalog_select_with_options(
        &mut t.db,
        &t.run,
        &select_req("chatgpt-subscription", "gpt-6.2-sol", None, None),
        CatalogSelectOptions {
            execution_mode: ExecutionMode::Persistent,
            active_thread_override: Some(false),
        },
    )
    .is_err());
    Ok(())
}
