use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use serde::Serialize;

macro_rules! domain_refusal_codes {
    ($($variant:ident => ($code:literal, $stage:ident $(, $label:literal)?)),+ $(,)?) => {
        #[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
        pub enum DomainRefusalCode {
            $(#[serde(rename = $code)] $variant),+
        }

        impl DomainRefusalCode {
            pub(crate) fn name(self) -> &'static str {
                match self { $(Self::$variant => $code),+ }
            }

            pub(crate) fn label(self) -> &'static str {
                match self { $(Self::$variant => domain_refusal_codes!(@label $code $(, $label)?)),+ }
            }

            fn stage(self) -> Stage {
                match self { $(Self::$variant => Stage::$stage),+ }
            }
        }
    };
    (@label $code:literal) => { $code };
    (@label $code:literal, $label:literal) => { $label };
}

domain_refusal_codes! {
    AdvisorUnbound => ("advisor_unbound", Admission),
    AdvisorBindingConflict => ("advisor_binding_conflict", Admission),
    AdvisorRevoked => ("advisor_revoked", Admission),
    AdvisorPaused => ("advisor_paused", Admission),
    AdvisorProfileChanged => ("advisor_profile_changed", Admission),
    AdvisorDedicatedProfileRequired => ("advisor_dedicated_profile_required", Admission),
    AdvisorPrivateTraceRequired => ("advisor_private_trace_required", Admission),
    AdvisorOwnerDisconnected => ("advisor_owner_disconnected", Admission),
    AdvisorForeignEvent => ("advisor_foreign_event", Admission),
    AdvisorCheckpointDisabled => ("advisor_checkpoint_disabled", Admission),
    AdvisorIncompleteEvent => ("advisor_incomplete_event", Request),
    AdvisorEvidenceInvalid => ("advisor_evidence_invalid", Request),
    AdvisorEventConflict => ("advisor_event_conflict", Admission),
    AdvisorStaleEvent => ("advisor_stale_event", Admission),
    AdvisorBriefTooLarge => ("advisor_brief_too_large", Request),
    RexViewUnbound => ("rex_view_unbound", Admission),
    RexTargetInvalid => ("rex_target_invalid", Request),
    RexEffectIdInvalid => ("rex_effect_id_invalid", Request),
    RexEffectIdentityConflict => ("rex_effect_identity_conflict", Admission),
    UnknownRexEffect => ("unknown_rex_effect", Admission),
    InvalidSourceRegistration => ("invalid_source_registration", Request),
    SourceIdentityConflict => ("source_identity_conflict", Admission),
    SourceRegistryLimit => ("source_registry_limit", Admission),
    UnknownSource => ("unknown_source", Admission),
    SourceDialectMismatch => ("source_dialect_mismatch", Admission),
    InvalidSourcePayload => ("invalid_source_payload", Request),
    SourcePayloadLimit => ("source_payload_limit", Request),
    UnknownSourceStream => ("unknown_source_stream", Request),
    SourceRevisionStale => ("source_revision_stale", Admission),
    SourceModeMismatch => ("source_mode_mismatch", Request),
    SourceOffsetMismatch => ("source_offset_mismatch", Admission),
    SourceOffsetExhausted => ("source_offset_exhausted", Admission),
    SourceLiveLimit => ("source_live_limit", Admission),
    ViewGrantRequired => ("view_grant_required", Admission),
    UiConfirmationMissing => ("ui_confirmation_missing", Admission),
    InvalidRunGoal => ("invalid_run_goal", Request),
    PlanRevisionConflict => ("plan_revision_conflict", Admission),
    UiRevisionConflict => ("ui_revision_conflict", Admission),
    ViewRevisionConflict => ("view_revision_conflict", Admission),
    ViewRevisionExhausted => ("view_revision_exhausted", Admission),
    ViewLayoutUnreadable => ("view_layout_unreadable", Admission),
    ViewUndoEmpty => ("view_undo_empty", Admission),
    ViewComposerProtected => ("view_composer_protected", Admission),
    ViewApprovalProtected => ("view_approval_protected", Admission),
    ActivityGroupRoutineToolRequired => ("activity_group_routine_tool_required", Admission),
    ActivityGroupAnchorRequired => ("activity_group_anchor_required", Admission),
    UnknownActivityGroup => ("unknown_activity_group", Admission),
    ActivityGroupConflict => ("activity_group_conflict", Admission),
    ViewPinAnchorRequired => ("view_pin_anchor_required", Admission),
    InvalidViewState => ("invalid_view_state", Request),
    UnknownProviderApproval => ("unknown_provider_approval", Admission),
    ProviderApprovalKindMismatch => ("provider_approval_kind_mismatch", Admission),
    ProviderApprovalResponseLimit => ("provider_approval_response_limit", Request),
    ProviderApprovalDecisionConflict => ("provider_approval_decision_conflict", Admission),
    ProviderApprovalClosed => ("provider_approval_closed", Admission),
    UnknownTurn => ("unknown_turn", Admission),
    InvalidSteer => ("invalid_steer", Request),
    InvalidMonitorControl => ("invalid_monitor_control", Request),
    MonitorControlConflict => ("monitor_control_conflict", Admission),
    MonitorControlMissing => ("monitor_control_missing", Admission),
    MonitorControlIdentityChanged => ("monitor_control_identity_changed", Admission),
    AutomationControlInvalid => ("automation_control_invalid", Request),
    AutomationNotFound => ("automation_not_found", Admission),
    AutomationRevisionChanged => ("automation_revision_changed", Admission),
    AutomationAlreadyPaused => ("automation_already_paused", Admission),
    AutomationAlreadyActive => ("automation_already_active", Admission),
    AutomationAlreadyFinished => ("automation_already_finished", Admission),
    AutomationRunNowUnavailable => ("automation_run_now_unavailable", Admission),
    AutomationCancelUnavailable => ("automation_cancel_unavailable", Admission),
    AutomationUnreadable => ("automation_unreadable", Admission),
    AutomationScheduleUnavailable => ("automation_schedule_unavailable", Admission),
    AutomationOperationConflict => ("automation_operation_conflict", Admission),
    AutomationIdInUse => ("automation_id_in_use", Admission),
    AutomationPanelAlreadyLinked => ("automation_panel_already_linked", Admission),
    SteeringIdentityConflict => ("steering_identity_conflict", Admission),
    ActiveProviderTurnRequired => ("active_provider_turn_required", Admission),
    InvalidTurnIdentity => ("invalid_turn_identity", Request),
    TurnIdentityConflict => ("turn_identity_conflict", Admission),
    TurnCauseRequired => ("turn_cause_required", Admission),
    ProviderPaused => ("provider_paused", Admission),
    CoreSignInRequired => ("core_sign_in_required", Admission),
    ProviderRetired => ("provider_retired", Admission),
    RoleBusy => ("role_busy", Admission),
    EditTurnIdentityConflict => ("edit_turn_identity_conflict", Admission),
    MachineReservationRequired => ("machine_reservation_required", Admission),
    ReservedTurnIdentity => ("reserved_turn_identity", Admission),
    ExplicitSwarmRequestRequired => ("explicit_swarm_request_required", Admission),
    InvalidSwarmCeiling => ("invalid_swarm_ceiling", Request),
    InvalidQuestion => ("invalid_question", Request),
    InvalidSwarmRequest => ("invalid_swarm_request", Request),
    CoreEditRequired => ("core_edit_required", Admission),
    WakeIdentityConflict => ("wake_identity_conflict", Admission),
    WakeKeyEmpty => ("wake_key_empty", Request),
    WakeKeyTooLong => ("wake_key_too_long", Request),
    WakeLimitExceeded => ("wake_limit_exceeded", Admission),
    WakeRoleUnknown => ("wake_role_unknown", Admission),
    WakeKeyReserved => ("wake_key_reserved", Request), // lane:advisorfollow
    HillclimbWakeReservationRequired => ("hillclimb_wake_reservation_required", Admission),
    UnknownNotification => ("unknown_notification", Admission),
    OpenAgentRequired => ("open_agent_required", Admission),
    ContextDocMissing => ("context_doc_missing", Admission), // lane:context
    InvalidMessageText => ("invalid_message_text", Request),
    InvalidMessageTarget => ("invalid_message_target", Request),
    MessagePermissionDenied => ("message_permission_denied", Admission),
    TurnNotSteerable => ("turn_not_steerable", Admission),
    LegacyAgentEnvelope => ("legacy_agent_envelope", Request),
    AgentMailboxFull => ("agent_mailbox_full", Admission),
    AgentAssignmentLimit => ("agent_assignment_limit", Admission),
    SubagentInputUnsupported => ("subagent_input_unsupported", Admission),
    SubagentFinished => ("subagent_finished", Admission),
    NodeRequired => ("node_required", Admission),
    TargetNotFound => ("target_not_found", Admission),
    TargetAccessDenied => ("target_access_denied", Admission),
    TargetSymlinkDenied => ("target_symlink_denied", Admission),
    CapabilityRequirementLimit => ("capability_requirement_limit", Request),
    InvalidCapabilityRequirement => ("invalid_capability_requirement", Request),
    CapabilityUnavailable => ("capability_unavailable", Admission),
    MachineLimit => ("machine_limit", Request),
    InvalidMachine => ("invalid_machine", Request),
    UnsatisfiedService => ("unsatisfied_service", Admission),
    TransitionLimit => ("transition_limit", Request),
    InvalidTransition => ("invalid_transition", Request),
    InvalidMachineEffect => ("invalid_machine_effect", Request),
    MachineBudgetExhausted => ("machine_budget_exhausted", Admission),
    InvalidRun => ("invalid_run", Request),
    InvalidCause => ("invalid_cause", Request),
    PluginResearchUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:research"),
    PluginSwarmsUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:swarms"),
    InvalidFact => ("invalid_fact", Request),
    IdentityConflict => ("identity_conflict", Admission),
    IdentityReservedForEdit => ("identity_reserved_for_edit", Admission),
    InvalidEditRequest => ("invalid_edit_request", Request),
    EditSourceRevisionConflict => ("edit_source_revision_conflict", Admission),
    EditIdentityConflict => ("edit_identity_conflict", Admission),
    UnknownEffect => ("unknown_effect", Admission),
    ApprovalDigestConflict => ("approval_digest_conflict", Admission),
    EffectAlreadyDispatched => ("effect_already_dispatched", Admission),
    ApprovalDenied => ("approval_denied", Admission),
    ApprovalDeferred => ("approval_deferred", Admission), // SUB-328
    DeferNotOffered => ("defer_not_offered", Admission), // SUB-328
    ApprovalAlreadyAnswered => ("approval_already_answered", Admission), // SUB-328
    ApprovalRequired => ("approval_required", Admission),
    PluginGrantRevoked => ("plugin_grant_revoked", Admission),
    ApprovalGrantUnavailable => ("approval_grant_unavailable", Admission), // SYN-6659
    ApprovalGrantNotInForce => ("approval_grant_not_in_force", Admission), // SUB-583
    ExtraFolderRefused => ("extra_folder_refused", Admission),
    BoxCoreOnly => ("box_core_only", Admission),
    StandingApprovalRefused => ("standing_approval_refused", Admission), // SUB-583
    InvalidTargetOrEffect => ("invalid_target_or_effect", Request),
    EditTooLarge => ("edit_too_large", Request),
    ExpectedRevisionRequired => ("expected_revision_required", Request),
    CommandTakesNoBody => ("command_takes_no_body", Request),
    InvalidRevision => ("invalid_revision", Request),
    ActiveProfileRequired => ("active_profile_required", Admission),
    AssessmentIdentityConflict => ("assessment_identity_conflict", Admission),
    BoundedRegularFileRequired => ("bounded_regular_file_required", Admission),
    JsonArrayRequired => ("json_array_required", Request),
    JsonIndexOutOfRange => ("json_index_out_of_range", Request),
    JsonItemTooLarge => ("json_item_too_large", Admission),
    CampaignRevisionConflict => ("campaign_revision_conflict", Admission),
    CampaignRevisionLimit => ("campaign_revision_limit", Admission),
    CampaignRevisionRequired => ("campaign_revision_required", Admission),
    CandidateAlreadyFrozen => ("candidate_already_frozen", Admission),
    CandidateMeasurementConflict => ("candidate_measurement_conflict", Request),
    CapabilityGrantRequired => ("capability_grant_required", Admission),
    CheckpointIdentityConflict => ("checkpoint_identity_conflict", Admission),
    CheckpointOutOfOrder => ("checkpoint_out_of_order", Admission),
    ChildrenOutstanding => ("children_outstanding", Admission),
    CommandDeadline => ("command_deadline", Admission),
    ConstraintRevisionRequired => ("constraint_revision_required", Admission),
    CursorAhead => ("cursor_ahead", Request),
    DocumentIdentityRequired => ("document_identity_required", Request),
    DocumentKindConflict => ("document_kind_conflict", Admission),
    DocumentOperationConflict => ("document_operation_conflict", Admission),
    DocumentRevisionConflict => ("document_revision_conflict", Admission),
    DocumentRevisionExhausted => ("document_revision_exhausted", Admission),
    DocumentScopeDenied => ("document_scope_denied", Admission),
    ExpectedRevision => ("expected_revision", Request),
    ExperimentSourcesRequired => ("experiment_sources_required", Request),
    FileGrew => ("file_grew", Admission),
    FrozenCandidateRequired => ("frozen_candidate_required", Admission),
    GradeAlreadyWoken => ("grade_already_woken", Admission),
    GradeCohortConflict => ("grade_cohort_conflict", Admission),
    HillclimbGradeRequired => ("hillclimb_grade_required", Admission),
    InvalidHillclimbWakeGrant => ("invalid_hillclimb_wake_grant", Admission),
    IdenticalGradePolicies => ("identical_grade_policies", Request),
    InvalidAttentionRule => ("invalid_attention_rule", Request),
    InvalidCampaign => ("invalid_campaign", Request),
    InvalidCandidate => ("invalid_candidate", Request),
    InvalidCheckpoint => ("invalid_checkpoint", Request),
    CompactionSummaryMissing => ("compaction_summary_missing", Admission),
    SettingsApplyRoleBusy => ("settings_apply_role_busy", Admission),
    BlobTooLarge => ("blob_too_large", Request),
    BlobSizeMismatch => ("blob_size_mismatch", Request),
    InvalidBlobEncoding => ("invalid_blob_encoding", Request),
    InvalidBlobId => ("invalid_blob_id", Request),
    InvalidBlobOffset => ("invalid_blob_offset", Request),
    InvalidBlobPage => ("invalid_blob_page", Request),
    UnknownBlob => ("unknown_blob", Admission),
    InvalidComparison => ("invalid_comparison", Request),
    InvalidDisposition => ("invalid_disposition", Request),
    UnknownDocumentKind => ("unknown_document_kind", Request),
    InvalidDocumentText => ("invalid_document_text", Request),
    InvalidExperiment => ("invalid_experiment", Request),
    InvalidExperimentDigest => ("invalid_experiment_digest", Request),
    InvalidExperimentFields => ("invalid_experiment_fields", Request),
    InvalidExperimentOutcome => ("invalid_experiment_outcome", Request),
    InvalidGrade => ("invalid_grade", Request),
    InvalidGradingMeasurement => ("invalid_grading_measurement", Request),
    InvalidModelRole => ("invalid_model_role", Request),
    InvalidNode => ("invalid_node", Request),
    InvalidOperation => ("invalid_operation", Request),
    InvalidPageLimit => ("invalid_page_limit", Request),
    HistorySnapshotTooLarge => ("history_snapshot_too_large", Request),
    InvalidPluginComposition => ("invalid_plugin_composition", Request),
    InvalidPolicyIdentity => ("invalid_policy_identity", Request),
    InvalidProfile => ("invalid_profile", Request),
    InvalidProviderModel => ("invalid_provider_model", Request),
    InvalidReasoningEffort => ("invalid_reasoning_effort", Request),
    ReasoningEffortUnsupported => ("reasoning_effort_unsupported", Request),
    ReasoningEffortUnverifiedRoute => ("reasoning_effort_unverified_route", Admission),
    PersistentReasoningUnsupported => ("persistent_reasoning_unsupported", Request),
    PersistentReasoningUnverifiedRoute => ("persistent_reasoning_unverified_route", Admission),
    PersistentReasoningNotCarried => ("persistent_reasoning_not_carried", Admission),
    ExecutionModeUnsupported => ("execution_mode_unsupported", Request),
    InvalidServiceTier => ("invalid_service_tier", Request),
    InvalidTarget => ("invalid_target", Request),
    HiddenTargetRefused => ("hidden_target_refused", Request),
    OffLimits => ("off_limits", Request),
    NetworkClosed => ("network_closed", Request),
    SecurityPreferencesProtected => ("security_preferences_protected", Request),
    InvalidViewer => ("invalid_viewer", Request),
    InvalidWake => ("invalid_wake", Request),
    InvalidWakeIntent => ("invalid_wake_intent", Request),
    InvalidWorkerBranch => ("invalid_worker_branch", Admission),
    ModelProfileRequired => ("model_profile_required", Admission),
    ModelProviderMismatch => ("model_provider_mismatch", Admission),
    ModelTargetProviderRequired => ("model_target_provider_required", Admission),
    NodeIdentityConflict => ("node_identity_conflict", Admission),
    OpenDelegatedNodeRequired => ("open_delegated_node_required", Admission),
    OperationIdentityConflict => ("operation_identity_conflict", Admission),
    OutstandingWork => ("outstanding_work", Admission),
    ParentClosedOrDepthExhausted => ("parent_closed_or_depth_exhausted", Admission),
    ParentRequired => ("parent_required", Admission),
    ProfileBoundaryBusy => ("profile_boundary_busy", Admission),
    ProfileRevisionConflict => ("profile_revision_conflict", Admission),
    ProfileRevisionRequired => ("profile_revision_required", Admission),
    ResearchCapabilityRequired => ("research_capability_required", Admission),
    ResultTooLarge => ("result_too_large", Request),
    RollbackRequiresPreviousProfile => ("rollback_requires_previous_profile", Admission),
    RunAlreadyEnded => ("run_already_ended", Admission),
    RunEnded => ("run_ended", Admission),
    ServiceTierModelChanged => ("service_tier_model_changed", Admission),
    StaleProfileRevision => ("stale_profile_revision", Admission),
    TargetAlreadyExists => ("target_already_exists", Admission),
    TargetRevisionConflict => ("target_revision_conflict", Admission),
    RecordedRevisionUnavailable => ("recorded_revision_unavailable", Admission),
    FileChangedOutsideRun => ("file_changed_outside_run", Admission), // SYN-6694
    TerminalConflict => ("terminal_conflict", Admission),
    TurnOutstanding => ("turn_outstanding", Admission),
    UnknownExperimentSource => ("unknown_experiment_source", Admission),
    ForkHistoryEmpty => ("fork_history_empty", Admission),
    ProjectHistoryBusy => ("project_history_busy", Admission),
    ProjectHistoryLimit => ("project_history_limit", Admission),
    ProjectHistoryInvalid => ("project_history_invalid", Admission),
    UnknownRun => ("unknown_run", Admission),
    UnknownViewer => ("unknown_viewer", Admission),
    UnsupportedModelProvider => ("unsupported_model_provider", Request),
    UnsupportedServiceTier => ("unsupported_service_tier", Request),
    ViewerAccessDenied => ("viewer_access_denied", Admission),
    ViewerIdentityConflict => ("viewer_identity_conflict", Admission),
    ViewerLimit => ("viewer_limit", Admission),
    ViewerRevoked => ("viewer_revoked", Admission),
    WakeBudgetExhausted => ("wake_budget_exhausted", Admission),
    TemperConfigInvalid => ("temper_config_invalid", Request), // lane:limits
    TemperConfigOutOfBounds => ("temper_config_out_of_bounds", Request), // lane:limits
    WakePredicateUnsatisfied => ("wake_predicate_unsatisfied", Admission),
    WorkerBranchRequired => ("worker_branch_required", Admission),
    WorkspaceWriteUnsupported => ("workspace_write_unsupported", Admission),
    WorkflowWorkspaceMismatch => ("workflow_workspace_mismatch", Admission),
    PluginMemoryUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:memory"),
    PluginSubagentsUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:subagents"), // lane:pubedition
    PluginSkillsUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:skills"),
    PluginHillclimbUnavailable => ("plugin_unavailable", Admission, "plugin_unavailable:hillclimb"),
    InvalidGlyphRegistration => ("invalid_glyph_registration", Request), // lane:glyph2
    GlyphSourceAlreadyRegistered => ("glyph_source_already_registered", Admission), // lane:glyph2
    GlyphSourcePathConflict => ("glyph_source_path_conflict", Admission), // lane:scriptlaunch
    InvalidMemoryRead => ("invalid_memory_read", Request), // SYN-6247
    InvalidEvidenceBinding => ("invalid_evidence_binding", Request), // SYN-6492
    InvalidViewIntent => ("invalid_view_intent", Request), // SYN-6551
    ViewIntentConflict => ("view_intent_conflict", Admission), // SYN-6551
    InvalidMcpEvent => ("invalid_mcp_event", Request),
    RequiredReviewOutstanding => ("required_review_outstanding", Admission),
    SubstitutedReviewRefused => ("substituted_review_refused", Admission),
    PrerequisiteIncomplete => ("prerequisite_incomplete", Admission),
    DependencyBlocked => ("dependency_blocked", Admission),
}

#[derive(Debug)]
enum ValidationCheck {
    Required,
    Limit { expected: u64, actual: u64 },
}

/// Keep validation failures small until the owner-facing refusal is needed.
#[derive(Debug)]
pub(crate) struct ValidationRefusal<'a> {
    code: DomainRefusalCode,
    run: Option<&'a str>,
    turn: Option<&'a str>,
    failed_check: &'static str,
    check: ValidationCheck,
}

impl<'a> ValidationRefusal<'a> {
    pub(crate) fn required(
        code: DomainRefusalCode,
        run: Option<&'a str>,
        failed_check: &'static str,
    ) -> Self {
        Self {
            code,
            run,
            turn: None,
            failed_check,
            check: ValidationCheck::Required,
        }
    }

    pub(crate) fn limit(
        code: DomainRefusalCode,
        run: Option<&'a str>,
        failed_check: &'static str,
        expected: u64,
        actual: u64,
    ) -> Self {
        Self {
            code,
            run,
            turn: None,
            failed_check,
            check: ValidationCheck::Limit { expected, actual },
        }
    }

    pub(crate) fn with_turn(mut self, turn: &'a str) -> Self {
        self.turn = Some(turn);
        self
    }
}

impl From<ValidationRefusal<'_>> for anyhow::Error {
    fn from(failure: ValidationRefusal<'_>) -> Self {
        let refusal = match failure.check {
            ValidationCheck::Required => failure.code.required(failure.run, failure.failed_check),
            ValidationCheck::Limit { expected, actual } => {
                failure
                    .code
                    .limit(failure.run, failure.failed_check, expected, actual)
            }
        };
        match failure.turn {
            Some(turn) => refusal.with_turn(turn).into(),
            None => refusal.into(),
        }
    }
}

impl DomainRefusalCode {
    pub(crate) fn check(
        self,
        run: Option<&str>,
        failed_check: &'static str,
        expected: CheckValue,
        actual: CheckValue,
    ) -> Refusal {
        Refusal {
            code: RefusalCode::Domain(self),
            stage: self.stage(),
            retryable: false,
            retry_after_ms: None,
            failed_check,
            expected,
            actual,
            ids: FaultIds {
                run: run.map(str::to_owned),
                turn: None,
            },
        }
    }

    pub(crate) fn required(self, run: Option<&str>, failed_check: &'static str) -> Refusal {
        self.check(
            run,
            failed_check,
            CheckValue::Flag(true),
            CheckValue::Flag(false),
        )
    }

    pub(crate) fn limit(
        self,
        run: Option<&str>,
        failed_check: &'static str,
        expected: u64,
        actual: u64,
    ) -> Refusal {
        self.check(
            run,
            failed_check,
            CheckValue::Count(expected),
            CheckValue::Count(actual),
        )
    }

    pub(crate) fn signed(
        self,
        run: Option<&str>,
        failed_check: &'static str,
        expected: i64,
        actual: i64,
    ) -> Refusal {
        self.check(
            run,
            failed_check,
            CheckValue::Signed(expected),
            CheckValue::Signed(actual),
        )
    }

    // The caller supplies the name of the violated range and enforces it before constructing this.
    pub(crate) fn range(
        self,
        run: Option<&str>,
        failed_check: &'static str,
        min: u64,
        max: u64,
        actual: u64,
    ) -> Refusal {
        debug_assert!(min <= max && !(min..=max).contains(&actual));
        let violated_bound = if actual < min { min } else { max };
        self.limit(run, failed_check, violated_bound, actual)
    }

    pub(crate) fn text<'a>(
        self,
        run: Option<&'a str>,
        failed_check: &'static str,
        text: &str,
        max_bytes: u64,
    ) -> Result<(), ValidationRefusal<'a>> {
        let bytes = text.len() as u64;
        if bytes > max_bytes {
            return Err(ValidationRefusal::limit(
                self,
                run,
                failed_check,
                max_bytes,
                bytes,
            ));
        }
        if text.trim().is_empty() {
            return Err(ValidationRefusal::limit(self, run, failed_check, 1, 0));
        }
        Ok(())
    }
}

impl Refusal {
    pub(crate) fn with_turn(mut self, turn: &str) -> Self {
        if crate::journal::identifier(turn) {
            self.ids.turn = Some(turn.to_owned());
        }
        self
    }
}
