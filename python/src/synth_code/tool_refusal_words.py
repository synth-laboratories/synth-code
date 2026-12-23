"""Why the runtime refused a call, in words, by meaning. `labels.REFUSAL_WORDS` is built on this table.

Every code of `ToolRefusalCode`, `DomainRefusalCode`, `McpRefusalCode` and `RefusalCode`, and every code an adapter
raises as `BackendRefused`, has words here or in `labels` (tests/test_tool_refusal_words.py reads them). One phrase
may serve several codes: the exact code stays in the call's details, and the phrase says what a person can see of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

__all__ = ["ADVANCE_BLOCKED_WORDS", "TOOL_REFUSAL_WORDS"]

# Why a decision that Advisor reviewed does not go ahead yet: `Blocked` in src/handoff_decision.rs.
ADVANCE_BLOCKED_WORDS: Mapping[str, str] = MappingProxyType({
    "decision_missing": "Advance pending · no decision yet",
    "review_pending": "Advance pending · review not finished",
    "evidence_stale": "Review evidence stale",
    "deadline_expired": "Review expired",
    "advisor_abstained": "Advance pending · Advisor abstained",
    "advisor_does_not_support_advance": "Advance pending · Advisor does not support it",
    "disposition_pending": "Advance pending · Core has not answered Advisor",
    "disposition_does_not_support_advance": "Advance pending · Core did not accept the advice",
})

_BY_MEANING: Mapping[str, str] = MappingProxyType({
    # What was asked
    "request not valid": """
        tool_arguments_invalid mcp_arguments_invalid invalid_request invalid_frame unsupported_protocol
        unsupported_server_request legacy_agent_envelope command_takes_no_body automation_control_invalid
        activity_group_anchor_required activity_group_routine_tool_required invalid_operation invalid_revision
        invalid_cause invalid_checkpoint invalid_fact invalid_node invalid_question invalid_page_limit
        invalid_transition invalid_view_intent invalid_view_state invalid_viewer invalid_disposition
        invalid_mcp_event invalid_source_payload invalid_source_registration invalid_glyph_registration
        invalid_attention_rule invalid_capability_requirement invalid_plugin_composition invalid_run
        invalid_turn_identity reserved_turn_identity turn_cause_required
        """,
    "input too large": "input_limit source_payload_limit",
    "name already used": """
        activity_group_conflict assessment_identity_conflict checkpoint_identity_conflict edit_identity_conflict
        edit_turn_identity_conflict identity_conflict identity_reserved_for_edit input_conflict
        operation_identity_conflict source_identity_conflict steering_identity_conflict turn_identity_conflict
        viewer_identity_conflict wake_identity_conflict automation_id_in_use automation_operation_conflict
        """,
    # Tools and grants
    "tool not available": "tool_unavailable unknown_tool capability_unavailable workspace_write_unsupported",
    "not in this edition": "edition_unavailable approval_grant_unavailable",
    "not allowed for this agent": """
        agent_change_not_granted capability_grant_required document_scope_denied message_permission_denied
        research_capability_required mcp_tool_not_granted
        """,
    "too many permissions asked for": "capability_requirement_limit",
    "agent settings not valid": "agent_profile_refused invalid_profile temper_config_invalid temper_config_out_of_bounds",
    "agent settings changed meanwhile": "profile_revision_conflict stale_profile_revision",
    "agent settings not set": "active_profile_required model_profile_required profile_revision_required",
    "no earlier agent settings": "rollback_requires_previous_profile",
    "agent is working": "role_busy profile_boundary_busy settings_apply_role_busy turn_outstanding",
    "credentials stay closed": "credential_file_refused",
    "guide not found": "guide_unknown",
    "this guide is for you, not for agents": "guide_operator_only",
    "pack not found": "pack_unknown",
    "pack not in this build": "pack_unavailable",
    "you declined it": "pack_offer_declined",
    "you said later": "pack_offer_deferred approval_deferred",
    "pack is off": "pack_not_enabled memory_pack_disabled",
    "memory change not valid": "memory_adopt_refused",
    "memory request not valid": "invalid_memory_read",
    # Files and edits
    "path outside the project or not valid": "invalid_target invalid_target_or_effect",
    "hidden file or folder": "hidden_target_refused",
    "link not followed": "target_symlink_denied",
    "not a regular file, or too large": "bounded_regular_file_required",
    "not a text file": "target_not_utf8",
    "file too large": "file_grew edit_too_large",
    "file revision not available": "recorded_revision_unavailable",
    "file changed meanwhile": "edit_source_revision_conflict",
    "edit not valid": "invalid_edit_request",
    "only the main agent can edit": "core_edit_required",
    "not a JSON list": "json_array_required",
    "no such item in the list": "json_index_out_of_range",
    "list item too large": "json_item_too_large",
    "result too large": "result_too_large mcp_result_too_large history_snapshot_too_large",
    "stored text not found": "unknown_blob",
    "stored text not valid": """
        blob_size_mismatch blob_too_large invalid_blob_encoding invalid_blob_id invalid_blob_offset invalid_blob_page
        """,
    # Approvals and effects
    "you denied it": "approval_denied",
    "needs your approval": "approval_required",
    "request changed": "approval_digest_conflict provider_approval_kind_mismatch",
    "always-allow is not on": "approval_grant_not_in_force",
    "needs your approval each time": "standing_approval_refused",
    "only a pack offer can wait": "defer_not_offered",
    "already decided": "approval_already_answered provider_approval_closed provider_approval_decision_conflict",
    "approval no longer open": "unknown_provider_approval",
    "too many open approvals": "provider_approval_limit",
    "answer too long": "provider_approval_response_limit",
    "already started": "effect_already_dispatched",
    "change not found": "unknown_effect",
    "change not made": "effect_delivery_refused",
    # Views
    "view changed meanwhile": "ui_revision_conflict view_revision_conflict view_intent_conflict",
    "views not available here": "ui_unavailable",
    "you turned view changes off": "ui_control_disabled",
    "needs your answer first": "ui_confirmation_pending ui_confirmation_missing",
    "too many view changes in this turn": "ui_turn_limit",
    "too many views open": "ui_panel_limit",
    "too many items in the footer": "ui_pill_limit",
    "view is closed": "ui_panel_closed",
    "view not found": "ui_target_unknown",
    "nothing to undo": "ui_undo_empty view_undo_empty",
    "calls cannot be grouped": "ui_group_invalid",
    "group not found": "unknown_activity_group",
    "approval cards stay in place": "view_approval_protected",
    "the message field stays in place": "view_composer_protected",
    "views not allowed for this agent": "view_grant_required",
    "saved layout not readable": "view_layout_unreadable",
    "nothing to pin it to": "view_pin_anchor_required",
    "too many view changes in this session": "view_revision_exhausted",
    # Messages, checks and wakes
    "message not valid": "notice_text_invalid invalid_message_text invalid_steer",
    "no more messages in this turn": "steering_budget_exhausted",
    "recipient not found": "invalid_message_target",
    "no such message to forward": "message_not_delivered",
    "nothing open to answer": "handoff_not_open",
    "too many unread messages": "agent_mailbox_full",
    "notification not found": "unknown_notification",
    "check not saved": "monitor_probe_refused",
    "check not valid": "invalid_monitor_control",
    "check changed meanwhile": "monitor_control_conflict",
    "monitor changed": "monitor_control_identity_changed",
    "removed": "monitor_control_missing",
    "waiting for a result is not available": "monitor_wake_unavailable",
    "wake not valid": "invalid_wake invalid_wake_intent wake_key_empty wake_key_reserved",
    "wake condition not met": "wake_predicate_unsatisfied",
    "agent to wake not found": "wake_role_unknown",
    "no more wakes in this session": "wake_budget_exhausted",
    "automation not found": "automation_not_found",
    "not readable · you can remove it": "automation_unreadable",
    "already running": "automation_already_active",
    "already finished": "automation_already_finished",
    "already paused": "automation_already_paused",
    "nothing to cancel": "automation_cancel_unavailable",
    "cannot run now": "automation_run_now_unavailable",
    "schedule cannot be read now": "automation_schedule_unavailable",
    "automation changed meanwhile": "automation_revision_changed",
    "view already linked": "automation_panel_already_linked",
    "workflow not valid": "invalid_machine invalid_machine_effect transition_limit",
    "too many workflows": "machine_limit",
    "no more steps in this workflow": "machine_budget_exhausted machine_reservation_required",
    "a needed service is off": "unsatisfied_service",
    # Subagents and turns
    "another subagent has this name": "node_identity_conflict",
    "subagent not found": "node_required",
    "no running agent has this name": "open_agent_required open_delegated_node_required",
    "subagent already finished": "terminal_conflict",
    "it had finished": "subagent_finished",
    "subagents still running": "children_outstanding",
    "work still running": "outstanding_work",
    "over the subagent limit": "agent_assignment_limit",
    "too many subagents inside each other": "parent_closed_or_depth_exhausted",
    "parent not found": "parent_required",
    "only you can start a swarm": "explicit_swarm_request_required",
    "swarm request not valid": "invalid_swarm_ceiling invalid_swarm_request",
    "worker branch not valid": "invalid_worker_branch worker_branch_required",
    "turn not found": "unknown_turn",
    "turn takes no messages now": "turn_not_steerable active_provider_turn_required",
    "session not found": "unknown_run",
    "nothing to fork yet": "fork_history_empty",
    "session has ended": "run_already_ended run_ended",
    "too many agents at once": "worker_capacity",
    "earlier summary not found": "compaction_summary_missing",
    "instructions file not found": "context_doc_missing",
    # Models
    "model not valid": "invalid_model_role invalid_provider_model",
    "model not on this account": "model_provider_mismatch model_target_provider_required unsupported_model_provider",
    "effort not available for this model": """
        invalid_reasoning_effort reasoning_effort_unsupported reasoning_effort_unverified_route
        """,
    "speed not available for this model": "invalid_service_tier unsupported_service_tier service_tier_model_changed",
    "kept reasoning not available for this model": """
        persistent_reasoning_not_carried persistent_reasoning_unsupported persistent_reasoning_unverified_route
        """,
    "model is paused": "provider_paused",
    "model no longer offered": "provider_retired",
    # Research
    "run not part of this session": "run_out_of_scope workflow_workspace_mismatch",
    "evidence link not valid": "evidence_ref_invalid invalid_evidence_binding",
    "research action not done": "research_effect_refused",
    "launch already exists": "research_launch_already_exists",
    "finding not saved": "research_record_refused",
    "job not started in this session": "script_result_unknown_stream",
    "experiment not valid": """
        invalid_experiment invalid_experiment_digest invalid_experiment_fields invalid_experiment_outcome
        execution_mode_unsupported
        """,
    "experiment source not found": "experiment_sources_required unknown_experiment_source",
    "campaign not valid": "invalid_campaign campaign_revision_required",
    "campaign changed meanwhile": "campaign_revision_conflict",
    "too many campaign changes": "campaign_revision_limit",
    "candidate not valid": "invalid_candidate invalid_policy_identity",
    "candidate cannot change now": "candidate_already_frozen",
    "candidate not frozen yet": "frozen_candidate_required",
    "candidate already measured": "candidate_measurement_conflict",
    "comparison not valid": "invalid_comparison",
    "candidate is the baseline": "identical_grade_policies",
    "score not valid": "invalid_grade invalid_grading_measurement",
    "scores are not of one group": "grade_cohort_conflict",
    "no score yet": "hillclimb_grade_required",
    "this score was already used": "grade_already_woken",
    "Hillclimb wake not valid": "invalid_hillclimb_wake_grant hillclimb_wake_reservation_required",
    "constraint not found": "constraint_revision_required",
    "an earlier step is not done": "checkpoint_out_of_order dependency_blocked prerequisite_incomplete",
    "review still open": "required_review_outstanding",
    "review is not the one asked for": "substituted_review_refused",
    # Documents and sources
    "document changed meanwhile": "document_revision_conflict document_operation_conflict",
    "document not found": "document_identity_required",
    "document has another type": "document_kind_conflict",
    "document type not known": "unknown_document_kind",
    "too many document changes": "document_revision_exhausted",
    "document text not valid": "invalid_document_text",
    "changed meanwhile": "expected_revision expected_revision_required",
    "source not found": "unknown_source unknown_source_stream",
    "source changed meanwhile": "source_revision_stale source_offset_mismatch cursor_ahead",
    "source has another type": "source_dialect_mismatch source_mode_mismatch",
    "source is full": "source_offset_exhausted",
    "too many sources": "source_live_limit source_registry_limit",
    "source already added": "glyph_source_already_registered glyph_source_path_conflict",
    # Rex and other clients
    "Rex pane not found": "rex_target_invalid rex_view_unbound",
    "Rex request not valid": "rex_effect_id_invalid rex_effect_identity_conflict unknown_rex_effect",
    "viewer has no access": "unknown_viewer viewer_access_denied viewer_revoked",
    "too many viewers": "viewer_limit",
    "no answer in time": "command_deadline frame_timeout mcp_timeout mcp_run_timeout",
    "wait too long": "watch_timeout_limit",
    # Advisor
    "Advisor is connected to another session": "advisor_binding_conflict advisor_event_conflict advisor_foreign_event",
    "too much evidence": "advisor_brief_too_large",
    "Advisor checkpoints are off": "advisor_checkpoint_disabled",
    "open a session for Advisor first": "advisor_dedicated_profile_required",
    "Advisor request not valid": "advisor_evidence_invalid advisor_incomplete_event",
    "Advisor not connected": "advisor_owner_disconnected advisor_unbound",
    "Advisor is paused": "advisor_paused",
    "Advisor cannot read a private session": "advisor_private_trace_required",
    "Advisor settings changed": "advisor_profile_changed",
    "Advisor access revoked": "advisor_revoked",
    "Advisor message out of date": "advisor_stale_event",
    # Extensions and research programs
    "extension files changed since they were installed": "plugin_integrity_failed plugin_manifest_invalid",
    "extension settings not valid": "plugin_source_invalid",
    "not allowed here": "plugin_not_allowed plugin_endpoint_denied plugin_permission_denied",
    "no matching Python on this computer": "plugin_python_unavailable",
    "extension stopped": "plugin_backend_failed",
    "extension timed out": "plugin_backend_timeout",
    "extension said no": "plugin_backend_refused plugin_ui_refused",
    "extension not turned on": "plugin_enable_refused",
    "extension not available": "plugin_adapter_unavailable",
    "no answer from the extension · it may have run": "plugin_call_in_doubt hillclimb_outcome_in_doubt",
    "this action does not exist": "plugin_verb_denied",
    "invalid arguments": "plugin_request_invalid hillclimb_request_invalid hillclimb_run_id_invalid",
    "invalid reply": "plugin_output_invalid plugin_backend_invalid runtime_reply_invalid",
    "no command sandbox on this system": "plugin_sandbox_unavailable",
    "no earlier version": "plugin_undo_unavailable",
    "not in this build": "hosted_action_unavailable plugin_edition_unavailable",
    "Index runs by its own command": "local_index_own_command",
    "access changed meanwhile": "alpha_grant_changed",
    "access is already open": "alpha_request_not_needed",
    "built-in packs not readable": """
        default_on_seals_corrupt default_on_seals_invalid default_on_seals_not_regular default_on_seals_path_invalid
        default_on_seals_schema_invalid default_on_seals_symlink_refused default_on_seals_unreadable
        """,
    "Glyph stopped": "glyph_feed_exited",
    "Glyph has no data": "glyph_feed_unavailable glyph_request_missing",
    "open the Glyph panel first": "glyph_mount_required",
    "Glyph panel changed meanwhile": "glyph_request_changed glyph_view_changed",
    "Glyph panel not valid": "glyph_view_invalid",
    "Harbor results not valid": "harbor_job_reference_invalid harbor_source_counts_mismatch",
    "no Harbor results linked": "harbor_source_unbound",
    "Harbor results changed meanwhile": "harbor_trial_identity_changed",
    "Hillclimb is not running": "hillclimb_host_unavailable",
    "Hillclimb cannot start this run": "hillclimb_preflight_refused hillclimb_ar_admission_invalid",
    "Hillclimb request changed": "hillclimb_request_changed",
    "Docker image changed": "hillclimb_ar_docker_image_changed",
    "Docker image not available": "hillclimb_ar_docker_image_unavailable",
    "evaluator refused the policy": "workspace_evaluator_refused",
    # Side agents
    "its answer was not readable": """
        advice_decision_unrouted missing_advice_message invalid_advice_json invalid_advice_fields
        """,
    # MCP servers
    "server not found": "mcp_server_unknown",
    "server is off": "mcp_server_disabled",
    "sign-in needed": "mcp_auth_required",
    "sign-in failed": "mcp_auth_failed",
    "sign-in does not cover this": "mcp_scope_insufficient",
    "server has no such tool": "mcp_tool_unknown",
    "server changed its tools": "mcp_catalog_drift",
    "no connection to the server": "mcp_transport_failed",
    "no answer · it may have run": "mcp_call_in_doubt",
    "server not trusted in this project": "mcp_workspace_untrusted",
    "project's server settings not used": "mcp_workspace_config_refused",
    "no session to call from": "mcp_caller_unnamed",
    "too many calls in one script": "mcp_run_call_limit",
    "a script may only read": "mcp_run_write_refused",
    "script failed": "mcp_run_script_error",
    "server connection could not start": "mcp_host_failed",
})
TOOL_REFUSAL_WORDS: Mapping[str, str] = MappingProxyType(
    {code: words for words, codes in _BY_MEANING.items() for code in codes.split()}
)
