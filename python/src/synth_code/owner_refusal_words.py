"""Refusals of something the person did: a Rex panel, an MCP server, a pin. Codes from the client itself.

The runtime's own codes are in `tool_refusal_words`. `labels.REFUSAL_WORDS` is built from both.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__all__ = ["OWNER_REFUSAL_WORDS"]

_NOT_CONFIRMED: Final = "Rex did not confirm it"

OWNER_REFUSAL_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    # A side grant that does not pay (provider_problem.GrantCode).
    "side_grant_origin_mismatch": "the side grant is for another Synth service",
    "side_grant_expired": "the side grant has expired",
    "side_grant_revoked": "the side grant was revoked",
    "side_grant_exhausted": "the side grant is used up",
    # Floating or following a job or a tool call in Rex (rex_view.py).
    "rex_job_binding_invalid": "this session has no Rex panel for it",
    "rex_job_in_doubt": _NOT_CONFIRMED,
    "rex_job_not_owned": "it belongs to another session",
    "rex_job_port_unverified": "the page does not answer as this job",
    "rex_job_record_invalid": "the list of panels is not readable",
    "rex_job_reply_invalid": "Rex gave no readable answer",
    "rex_job_unavailable": "Rex is not running",
    "rex_tool_anchor_mismatch": "the call moved since it was shown",
    "rex_tool_follow_refused": "its output cannot be followed",
    "rex_tool_outcome_in_doubt": _NOT_CONFIRMED,
    "rex_tool_output_not_owned": "it belongs to another session",
    "rex_tool_reply_in_doubt": _NOT_CONFIRMED,
    "rex_tool_request_refused": "Rex refused it",
    "rex_tool_rex_unavailable": "Rex is not running",
    "rex_tool_split_in_doubt": _NOT_CONFIRMED,
    "rex_tool_start_required": "this call has not started",
    "rex_view_intent_not_owned": "it belongs to another session",
    # What the provider waits for before it takes the next call (shoal.py `_ADMISSION_REFUSALS`).
    **dict.fromkeys(("prior_call_in_flight", "call_in_progress", "session_turn_in_flight"), "the call before it still runs"),
    **dict.fromkeys(("rate_hold", "account_rate_limited"), "rate limit of this account reached"),
    **dict.fromkeys(("concurrency_hold", "concurrency_limit", "user_concurrency_limit"), "too many calls at once"),
    **dict.fromkeys(("request_rate_limit", "token_rate_limit", "user_rate_limit"), "your rate limit is reached"),
    **dict.fromkeys(("provider_rate_limited", "upstream_rate_limit_exceeded"), "rate limit of the model reached"),
    **dict.fromkeys(
        ("queue_full", "session_capacity_saturated", "model_capacity_limit", "call_admission_timeout"),
        "the model is overloaded",
    ),
    "already_exists": "the file exists already",
    # A panel script that offers choices this version cannot show.
    "incompatible_panel_script_choices": "the script needs another version",
    "panel_limit_exceeded": "too many live panels",
    "panel_trust_promotion_refused": "an agent cannot mark a panel as trusted",
    "model_routes_schema": "the model list is from another version",
    "workspace_required": "no project is open",
    "pin_receipt_not_a_trial": "that result is not a trial",
    # A block; the Mac app's `BlockCode.label` says the same.
    "block_panel_malformed": "panel unreadable",
    "block_view_corrupt": "saved view unreadable",
    "block_answer_corrupt": "saved answer unreadable",
    "block_missing": "panel not found",
    "block_removed": "panel removed",
    "block_call_not_json": "request unreadable",
    "block_call_malformed": "request incomplete",
    "block_call_version": "version not supported",
    "block_stale": "the panel changed",
    "block_method_unknown": "unknown action",
    "block_args_unknown": "unknown option",
    "block_args_missing": "option missing",
    "block_arg_invalid": "value not allowed",
    "block_filter_empty": "filter empty",
    "block_filter_range": "range reversed",
    "block_row_missing": "row not found",
    "block_row_hidden": "row hidden",
    "block_text_secret": "contains a secret",
})
