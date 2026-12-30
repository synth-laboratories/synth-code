"""Side Angel's refusal codes in words, by meaning. `labels.refusal_words` reads this table.

Every code the companion package, its Local Index and the runtime's Manager can send is here
(tests/test_side_angel_words.py walks them). One phrase may serve several codes: the exact code
stays in the refusal's details, and the phrase says what a person can see of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from .agent_accounts import key_accounts

_BY_MEANING: Mapping[str, str] = MappingProxyType({
    # What was asked
    "request not valid": """
        invalid desk_request_invalid desk_unexpected_params
        request_refused invalid_action invalid_command invalid_params invalid_method invalid_options
        invalid_request_id invalid_protocols object_required duplicate_field nonfinite_number
        invalid_attachment invalid_audience invalid_cursor invalid_deferral invalid_desktop_action
        invalid_evaluator invalid_frame invalid_lifecycle invalid_job_stop invalid_local_namespace
        invalid_memory_command invalid_note_operation invalid_outcome invalid_playbook_request
        invalid_portal_arguments invalid_portal_input invalid_portal_mount
        invalid_portal_name invalid_portal_page invalid_portal_mutation
        invalid_priority
        invalid_split invalid_surface invalid_view invalid_turn invalid_agent_turn invalid_checkpoint
        invalid_schedule invalid_source outcome_invalid deadline_invalid spec_date_invalid
        unexpected_target unexpected_signal message_invalid approval_invalid_decision
        invalid_preference_action invalid_notebook_arguments invalid_outline
        invalid_interaction invalid_layer invalid_reason invalid_flag invalid_key invalid_project_id
        preference_object_required epoch_required frame_required missing_page
        alias_required path_required invalid_attachment_frame invalid_chatgpt_default
        invalid_decision_all_choice invalid_decision_selection thread_invalid_input
        """,
    # A new thread from an old one
    "open a project first": "fork_project_required",
    "the copy is not the thread that was asked for": "fork_identity_changed",
    "choose another project folder": "move_project_required",
    "a folder that you closed is in this project": "move_project_closed",
    "the thread changed meanwhile · try again": "move_history_changed",
    "the copy did not finish · the thread is still here": "move_upload_failed",
    "the copy could not be checked · the thread is still here": "move_receipt_changed",
    # What a thread holds
    "the attachment did not arrive whole · attach it again": "attachment_changed attachment_incomplete",
    "attachment is not text": "invalid_attachment_text",
    "earlier messages not readable": "desktop_history_unreadable",
    "the output of this command is not there": "command_unavailable",
    "this reply is not there": "reply_unavailable",
    "the chosen sample is no longer the current one": "selected_sample_unavailable",
    "text moved in its file · search again": "source_moved",
    "only the owner of this thread can do that": "thread_owner_required",
    "too many saved thread settings": "thread_prefs_limit",
    "workflow not found": "box_workflow_not_found",
    "file not changed by this workflow": "box_workflow_change_not_found",
    "changes of this workflow are gone": "box_workflow_changes_unavailable",
    "workflow did not stop": "box_workflow_stop_refused",
    "not valid JSON": "invalid_json",
    "arguments not valid": "invalid_arguments",
    "this action does not exist": """
        unknown_session_command unknown_notebook_action unknown_portal_rpc_action
        app_request_refused
        """,
    "not supported here": """
        unknown_operation unsupported_operation unsupported_reference unsupported_accessibility_override
        unsupported_caller unknown_caller unsupported_usage_window unclassified_observation
        """,
    "message not valid": "missing_manager_message invalid_manager_access invalid_manager_order invalid_worker_identity invalid_desktop_message invalid_manager_message manager_message_required",
    "message too long": "manager_message_too_large",
    "nothing to change": "empty_preference",
    "no such setting": "unknown_preference_key",
    "settings not readable": """
        store_corrupt store_not_regular store_path_invalid store_schema_mismatch store_symlink_refused
        store_unknown_field store_unreadable
        """,
    "settings saved by another version": "store_migration_required",
    "setting not valid": "invalid_preference_value",
    "setting cannot be changed here": "layer_not_writable preference_authority_forbidden",
    # Sessions and connection
    "no answer from this session": """
        local_unavailable session_disconnected advisor_disconnected daemon_subscribe_refused
        daemon_subscription_retryable_refusal event_cursor_stalled invalid_daemon_event
        portal_daemon_unattached
        """,
    "no connection": "offline",
    # The turns of a bound Codex thread
    "Codex is not running": "codex_away",
    "this port is not Codex": "codex_port_in_use",
    "no port given": "codex_port_required",
    "Codex refused the token": "codex_token_refused",
    "token file not usable": "codex_token_file_refused",
    "no answer from Codex": "codex_silent",
    "answer from Codex too large": "codex_answer_too_large",
    "answer from Codex not readable": "codex_answer_unreadable",
    "Codex is too old · Update Codex": "codex_turns_not_listed",
    "Codex thread not found": "codex_thread_missing",
    "Codex thread is closed": "codex_thread_closed",
    "another Codex thread or folder": "codex_thread_foreign",
    "request failed": "bridge_request_failed control_reply_lost",
    "session changed": "session_changed desktop_session_changed snapshot_changed desktop_owner_required",
    "session busy": "session_busy",
    "session has too many panels": "session_view_full",
    "open a session first": "session_required named_owner_run_required",
    "session cannot be opened again": "invalid_saved_thread saved_thread_unavailable",
    "only the owner can do this": "owner_required authority_extension_forbidden",
    "session runs another version": "side_angel_unavailable incompatible_runtime daemon_v2_subscribe_unsupported",
    "app and session versions differ": "unsupported_bridge_protocol unsupported_bridge_version app_response_limit",
    "saved by another version": "incompatible_local_state",
    "project folder changed": "workspace_changed project_mismatch",
    "outside this project": "outside_project foreign_record",
    "private folder needed": "state_directory_must_be_private unsafe_settings_directory",
    "private file not usable": "invalid_local_file invalid_local_lock local_namespace_changed file_changed",
    "folder does not exist": "absolute_real_directory_required",
    "folder named twice": "advisor_duplicate_root duplicate_root",
    "changed elsewhere at the same time": "concurrent_edit request_conflict operation_conflict revision_changed",
    "already used for another request": "operation_reused",
    # Advisor
    "Advisor not connected": "advisor_owner_disconnected advisor_binding_required advisor_unbound advisor_revocation_pending",
    "Advisor settings changed": """
        advisor_profile_changed binding_identity_changed binding_preview_changed binding_conflict
        attachment_mismatch transport_metadata_required
        """,
    "Advisor access revoked": "advisor_revoked binding_revoked",
    "source of this advice changed": "advisor_citation_invalid advisor_citation_unavailable advisor_citation_changed",
    "Advisor is paused": "advisor_paused",
    "Advisor is connected to another session": """
        advisor_binding_conflict advisor_thread_already_bound advisor_foreign_event advisor_event_conflict
        advisor_claim_conflict advisor_invalid_claim recheck_conflict
        """,
    "open a session for Advisor first": "advisor_fresh_run_required advisor_dedicated_profile_required",
    "Advisor cannot read a private session": "advisor_private_trace_required",
    "Advisor spending limit reached": "advisor_cap_exhausted advisor_quota_exhausted",
    "Advisor checkpoints are off": "advisor_checkpoint_disabled",
    "Advisor cost not confirmed": """
        advisor_pending_reconciliation advisor_duplicate_settlement advisor_settlement_conflict
        advisor_settlement_mismatch advisor_receipt_missing advisor_charge_invalid advisor_exposure_invalid
        """,
    "Advisor model changed": "advisor_model_changed",
    "Advisor message out of date": "advisor_stale_event advisor_stale_turn advisor_turn_missing advisor_ack_required",
    "Advisor request not valid": """
        advisor_incomplete_event advisor_evidence_invalid advisor_funding_invalid advisor_identity_invalid
        advisor_limits_invalid advisor_provider_invalid advisor_read_output_invalid
        advisor_guidance_pointer_invalid
        """,
    "file not shared with Advisor": """
        file_not_granted outside_root hidden_path credential_file parent_traversal regular_file_required
        invalid_path invalid_root
        """,
    "file type not supported": "unsupported_encoding invalid_png invalid_png_crc",
    "file in use": "source_busy",
    "Codex session needed": "codex_session_required host_turn_required foreign_host_connection",
    "checkpoint not available": "checkpoint_not_available checkpoint_duplicated",
    "Codex settings changed": "config_preview_changed registration_changed destination_changed",
    "Codex settings not readable": "invalid_mcp_table managed_config_symlink",
    "Codex connection not valid": "invalid_registration registration_conflict",
    "not connected to Codex": "registration_missing",
    "still connected to Codex": "registration_remains",
    "Synth Code not installed": "absolute_launcher_required installed_client_required",
    # Manager
    "Manager not available": """
        manager_unavailable manager_team_unavailable manager_session_inactive manager_tools_disabled
        side_agent_unavailable
        """,
    "Manager session changed": """
        manager_session_changed manager_session_conflict manager_position_changed manager_parent_changed
        manager_preview_changed manager_profile_changed manager_operation_conflict manager_turn_changed
        """,
    "Manager account changed": "manager_account_changed",
    "open a Manager session first": """
        manager_session_required manager_origin_required manager_parent_required
        manager_fresh_run_required manager_dedicated_profile_required
        """,
    "too many Manager sessions": "manager_session_limit manager_position_limit",
    "Manager is still answering": "manager_reply_pending manager_settlement_pending",
    "Manager spending limit reached": "manager_cap_exhausted",
    "Manager needs a spending limit": "manager_allowance_required",
    "Manager needs a free model": "manager_free_required",
    "model for Manager not confirmed": "manager_model_unverified manager_explicit_routing",
    "agent not found": "manager_agent_missing manager_worker_missing",
    "more than one agent has this name": "manager_agent_ambiguous",
    "agent is busy": "manager_agent_busy",
    "agent is paused": "manager_agent_paused",
    "too many agents": "manager_agent_limit",
    "agent changed": "manager_worker_changed manager_target_changed manager_roster_invalid",
    "agent not connected": "manager_worker_disconnected",
    "choose an agent": "manager_worker_required manager_assignment_required",
    "already the same agent": "manager_same_agent",
    "proposal changed": "manager_proposal_changed invalid_manager_proposal",
    "no result yet": "manager_result_missing",
    "result too long": "manager_result_too_long",
    "panel not stored": "manager_panel_not_stored",
    "stop not confirmed": "manager_stop_unconfirmed",
    # Turns, jobs and messages
    "nothing is running": "turn_not_active active_turn_required",
    "turn changed": "desktop_turn_changed",
    "message changed": "message_changed submission_changed desktop_history_changed",
    "message not available": "advisor_notice_unavailable advisor_unknown_message advisor_stale_message message_unavailable submission_unavailable",
    "message belongs to another agent": "message_not_yours",
    "delivery not confirmed": "delivery_unconfirmed submission_requires_reconciliation",
    "nothing to resume": "nothing_to_resume",
    "session not readable now": "desktop_export_unreadable",
    "no longer waiting for that time": "wake_not_pending",
    "swarm not found here": "swarm_not_found",
    "nothing to undo": "nothing_to_undo",
    "provider not paused": "provider_not_paused",
    "paused": "paused",
    "agent did not take the message": "steering_refused",
    "a running turn takes plain text only": "steering_requires_plain_text",
    "job changed since it was shown": "source_grant_changed job_identity_mismatch",
    "job cannot be stopped from here": "job_stop_read_only",
    "action not available": "action_unavailable",
    "approval preview incomplete": "approval_preview_incomplete",
    "standing permissions could not be cleared": "standing_grants_not_cleared",
    "citation unavailable": "citation",
    "model not valid": "model_invalid",
    "provider not valid": "provider_invalid",
    "Cockpit context changed": "cockpit_context_changed",
    "Cockpit data incomplete": "cockpit_incomplete",
    "Cockpit selection changed": "cockpit_scope_changed",
    "Cockpit snapshot expired": "cockpit_snapshot_expired",
    "Cockpit snapshot does not match": "cockpit_snapshot_mismatch",
    "Cockpit snapshot removed": "cockpit_snapshot_removed",
    "Cockpit thread changed": "cockpit_thread_changed",
    "Cockpit thread not valid": "cockpit_thread_invalid",
    "too many turns to show in Cockpit": "cockpit_turn_limit",
    "Cockpit storage is unsafe": "unsafe_cockpit_store",
    "session folder is unsafe": "unsafe_sessions_directory",
    "Studio action refused": "desk_action_refused",
    "block too large for Studio": "desk_block_oversize",
    "Studio frame not valid": "desk_frame_invalid",
    "Studio identity not valid": "desk_identity_invalid",
    "Studio page not valid": "desk_page_invalid",
    "Studio page not found": "desk_page_missing",
    "private content cannot be transferred": "desk_private_transfer",
    "Studio project changed": "desk_project_changed",
    "Studio reply too large": "desk_reply_limit",
    "Studio review changed": "desk_review_changed",
    "Studio review not valid": "desk_review_invalid",
    "Studio review not confirmed": "desk_review_unconfirmed",
    "Studio revision changed": "desk_revision_changed",
    "Studio folder not valid": "desk_root_invalid",
    "Studio threads changed": "desk_threads_changed",
    "approval changed since it was shown": "approval_changed",
    "playbook changed": "playbook_revision_changed playbook_agent_changed",
    "automation not found": "automation_not_found",
    "automation refused": "temper_dag_refused",
    "automation source not available": "temper_dag_provenance_unavailable",
    "automations are in use elsewhere": "temper_store_busy",
    "automations not readable": "temper_store_lock_invalid temper_store_lock_unavailable temper_store_path_invalid",
    "monitor changed": "monitor_control_identity_changed",
    # Models and settings
    "model not available": "model_unavailable desktop_model_unavailable",
    "effort not available": "effort_unavailable",
    "speed not available": "speed_unavailable",
    "no effort change waiting": "no_pending_effort",
    "mode not available": "permission_mode_unavailable persistent_mode_unsupported",
    "mode not confirmed": "persistent_mode_unverified desktop_setting_unconfirmed",
    "settings changed elsewhere": "desktop_settings_changed preference_changed",
    "too many settings": "settings_limit",
    "ChatGPT sign-in needed": "chatgpt_sign_in_required",
    "account not connected": "agent_key_missing agent_key_no_key agent_key_off agent_key_disabled",
    "key is for another address": "agent_key_other_address agent_key_unknown_address",
    "key file not readable": "agent_key_unreadable",
    "account refused the key": "agent_key_refused",
    "ChatGPT plan needed": "subscription_quota_required",
    "provider not available": "provider_unavailable",
    "tool not available": "tool_unavailable",
    # Usage
    "usage not confirmed": """
        ambiguous_usage usage_conflict usage_total_conflict usage_tokens_changed usage_record_changed
        usage_snapshot_changed usage_scope_unverified usage_scan_incomplete usage_cursor_invalid
        usage_records_missing settlement_charge_changed settlement_identity_changed
        duplicate_settlement duplicate_served_response funding_proof_conflict metered_binding_invalid
        """,
    # Local Index
    "Local Index is off": "index_disabled",
    "Local Index was turned off": "index_revoked",
    "Local Index needs you as a reader": "invalid_index_roles",
    "no run ledger or research log in this project": "index_no_results_file",
    "several result files, choose one": "index_several_results_files",
    "file not previewed yet": "index_not_previewed",
    "file changed since the preview": "index_preview_changed",
    "file changed": "content_changed owner_receipt_changed root_changed source_changed log_chain_changed",
    "file not found": "source_missing",
    "file cannot be read": "source_unavailable source_inaccessible",
    "file too large": "file_too_large image_too_large text_too_large source_too_large ledger_limit log_limit",
    "not a run ledger": "ledger_invalid ledger_required",
    "a program is writing to this ledger": "live_ledger",
    "not a research log": "log_invalid source_invalid source_unsupported",
    "research log ends in the middle of a line": "log_incomplete",
    "research log needs its run name": "producer_required",
    "two results have the same name": "ambiguous_record",
    "search text not valid": "query_invalid",
    "no search yet": "no_search",
    "result changed since the search": "result_changed hit_not_in_result reference_out_of_scope",
    "choose a result": "hit_required index_reference_required",
    "choose two different results": "distinct_hits_required",
    "result no longer in the file": "record_missing",
    # Comparisons, decisions and evidence
    "comparison file needed": "comparison_required comparison_document_required",
    "comparison not complete": "incomplete_evidence unmatched_trial unmatched_dimension case_missing",
    "comparison uses another evaluator": "evaluator_mismatch",
    "comparison changed": "candidate_changed selection_changed",
    "another comparison is saved here": "comparison_exists",
    "Harbor job not finished": "harbor_job_unfinished",
    "Harbor results not readable": "harbor_receipt_invalid",
    "Harbor results incomplete": "harbor_trials_missing",
    "a result belongs to another Harbor job": "harbor_trial_of_another_job",
    "a task ran more than once in this job": "harbor_repeated_attempts",
    "job ran more than one agent": "harbor_agents_differ",
    "evidence needed": "source_required questions_require_evidence outcome_evidence_required recorded_decision_required",
    "evidence was already used": "duplicate_evidence",
    "newer evidence needed": "newer_evidence_required relative_evidence_required",
    "too much evidence": "context_limit advisor_brief_too_large advisor_message_limit evidence_limit context_budget_exceeded",
    "evidence was withdrawn": "advisor_context_withdrawn evidence_revoked",
    "decision changed": "decision_conflict decision_outcome_mismatch recommendation_changed",
    "decision not recorded": "decision_not_recorded",
    "choose what this replaces": "supersede_required",
    "cannot replace this": "cannot_supersede",
    "confirm this yourself": "personal_confirmation_required",
    # Questions
    "question not found": "question_missing question_or_choice_missing",
    "question changed": "question_changed question_reference_changed question_scope_changed",
    "question already closed": "question_closed question_answered question_superseded question_expired question_stale",
    "choice was not offered": "choice_not_offered",
    "each choice needs its tradeoff": "choice_needs_tradeoff",
    "already answered differently": "answer_conflict response_changed",
    "answer not available": "answer_unavailable",
    "answer too long": "response_limit",
    "too many open requests": "request_group_full",
    # Panels
    "panel not found": "block_missing",
    "panel name needed": "block_required",
    "panel name already used": "block_conflict panel_named_twice",
    "too many panels": "too_many_blocks",
    "panel not valid": "invalid_panel",
    "more than one panel in use": "one_panel_has_the_focus",
    "panel changed": "panel_changed frame_changed mirror_conflict redraw_required",
    "panel not available": "panel_unavailable",
    "display too small": "display_too_small",
    "panel is on another display": "wrong_display",
    "you are using this panel": "human_focus",
    "Rex not available": "rex_unavailable",
    "Rex layout changed": "rex_anchor_changed rex_focus_changed rex_placement_changed rex_redraw_required",
    "Rex did not confirm the panel": "rex_block_unconfirmed rex_placement_unconfirmed",
    "place in Rex needed": "rex_placement_required position_target_invalid",
    # Memory and guidance
    "memory not available": "memory_unavailable learning_unavailable",
    "note changed": "note_changed",
    "note not found": "note_missing",
    "note not valid": "invalid_note invalid_memory_note",
    "history is off": "history_disabled",
    "history not available": "history_invalid history_unselected history_withdrawn history_unavailable",
    "history changed": "history_duplicate history_note_invalid history_changed history_conflict",
    "history is full": "history_full",
    "history size not valid": "history_budget_invalid invalid_history_grant",
    "history changed since the preview": "history_preview_changed",
    "history preview expired": "history_preview_expired",
    "confirm who may read history": "history_reconfirm_roles",
    "guidance changed": "guidance_note_changed guidance_scope_changed guidance_changed guidance_preview_changed",
    "guidance not found": "guidance_ref_missing guidance_missing",
    "guidance not available": "advisor_guidance_unavailable guidance_withdrawn guidance_unavailable guidance_unbound",
    "guidance needs a kind": "guidance_category_required guidance_event_required",
    "guidance too long": "guidance_limit",
    "guidance text not allowed": "guidance_text_refused",
    "goal changed": "intent_changed intent_project_changed",
    "goal list is full": "intent_store_full",
    "too many changes to the order": "override_limit",
    "limit can only become narrower": "scope_not_narrower",
    # Measurement
    "measurement is off": "measurement_disabled",
    "measurement not available": "measurement_unavailable",
    "observation already sorted": "observation_already_classified",
    "too many observations": "observation_limit",
    "observation not found": "observation_missing",
    "observation was withdrawn": "observation_withdrawn",
    "study is full": "study_full",
    "task time limit passed": "task_lifetime_exceeded",
    # Plugins and notebooks
    "Hillclimb is off": "hillclimb_disabled",
    "plugin not found": "unknown_integration unsupported_pack_action",
    "not offered in this list": "unsupported_catalog_operation",
    "only refresh works here": "unsupported_keys_operation",
    "notebook belongs to another project": "notebook_other_workspace",
    "notebook not open in this session": "notebook_run_unattached",
    "notebook connection changed": "notebook_setup_changed",
    "notebook connection not readable": "notebook_setup_record_invalid",
    "disconnected · connection file not readable": "notebook_ended_run_file_unread",
    "connection file not readable": "notebook_unknown_run_file_unread",
    "disconnected · notebook of another session not readable": "notebook_other_run_unread",
})


def _invert(by_meaning: Mapping[str, str]) -> dict[str, str]:
    words: dict[str, str] = {}
    for phrase, codes in by_meaning.items():
        for code in codes.split():
            if code in words:
                raise ValueError(f"{code} has two meanings")
            words[code] = phrase
    return words


SIDE_ANGEL_WORDS: Mapping[str, str] = MappingProxyType(_invert({
    **_BY_MEANING, **{f"{account.label} not connected": account.sign_in_required for account in key_accounts()},
}))
