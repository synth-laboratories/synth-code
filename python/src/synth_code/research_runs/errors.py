"""Every reason a research run or environment refuses. Two causes never share a code."""

from __future__ import annotations

from enum import StrEnum

__all__ = ("ResearchCode", "ResearchRefused", "Stage")


class Stage(StrEnum):
    DECODE = "decode"
    VALIDATE = "validate"
    ADMIT = "admit"
    TRIAL = "trial"
    SCORE = "score"
    DECIDE = "decide"
    JOURNAL = "journal"
    VIEW = "view"
    PACK = "pack"
    OPEN = "open"


class ResearchCode(StrEnum):
    FILE_TOO_LARGE = "research_file_too_large"
    FILE_UNREADABLE = "research_file_unreadable"
    NOT_TOML = "research_not_toml"
    NOT_JSON = "research_not_json"
    FIELD_UNKNOWN = "research_field_unknown"
    FIELD_MISSING = "research_field_missing"
    FIELD_INVALID = "research_field_invalid"
    VERSION_UNKNOWN = "research_version_unknown"
    NAME_REPEATED = "research_name_repeated"
    STEP_UNKNOWN = "research_step_unknown"
    STEP_TYPE = "research_step_type"
    STEP_CYCLE = "research_step_cycle"
    SAME_REVISION = "research_same_revision"
    METRIC_UNKNOWN = "research_metric_unknown"
    LIMIT_EXCEEDED = "research_limit_exceeded"
    EVALUATOR_UNKNOWN = "research_evaluator_unknown"
    EVALUATOR_MIXED = "research_evaluator_mixed"
    COHORT_MISMATCH = "research_cohort_mismatch"
    DATASET_CHANGED = "research_dataset_changed"
    PROVIDER_UNREACHABLE = "research_provider_unreachable"
    PROVIDER_ANSWER = "research_provider_answer"
    PROVIDER_NOT_LOCAL = "research_provider_not_local"
    SPEND_NOT_APPROVED = "research_spend_not_approved"
    SPEND_LIMIT = "research_spend_limit"
    RUN_CHANGED = "research_run_changed"
    RUN_MISSING = "research_run_missing"
    RUN_PAUSED = "research_run_paused"
    RUN_NOT_PAUSED = "research_run_not_paused"
    RUN_CANCELLED = "research_run_cancelled"
    RUN_FINISHED = "research_run_finished"
    RETRY_NOT_FAILED = "research_retry_not_failed"
    JOURNAL_CONFLICT = "research_journal_conflict"
    JOURNAL_CORRUPT = "research_journal_corrupt"
    VIEW_MISSING = "research_view_missing"
    ROW_MISSING = "research_row_missing"
    ENVIRONMENT_MISSING = "research_environment_missing"
    ENVIRONMENT_PATH = "research_environment_path"
    ENVIRONMENT_CHANGED = "research_environment_changed"
    ENVIRONMENT_LEAK = "research_environment_leak"
    ENVIRONMENT_IDENTITY = "research_environment_identity"
    ENVIRONMENT_NO_PREVIOUS = "research_environment_no_previous"
    DEPENDENCY_MISSING = "research_dependency_missing"
    DEPENDENCY_VERSION = "research_dependency_version"
    APPROVAL_MISMATCH = "research_approval_mismatch"


class ResearchRefused(ValueError):
    """One refusal: its code, the stage that refused, and what was wrong."""

    def __init__(self, code: ResearchCode, stage: Stage, detail: str) -> None:
        super().__init__(detail)
        self.code, self.stage = code, stage

    def payload(self) -> dict[str, str]:
        return {"service": "research", "stage": self.stage.value, "code": self.code.value, "detail": str(self)}
