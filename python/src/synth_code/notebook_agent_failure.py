"""The code a failed agent turn keeps: a refusal's own code, the system's error name, or a defect.

A defect is recorded so that the turn does not stay open, and it is raised again.
"""

from __future__ import annotations

import sqlite3

from .model_request import RequestRefused
from .notebook_access_refusal import AccessError
from .notebook_context_assembly import ContextAssemblyError
from .notebook_evidence_source import EvidenceError
from .notebook_experiment import ExperimentError
from .notebook_grant_binding import NotebookMCPError
from .notebook_local_runtime import LocalRuntimeError
from .notebook_model import ModelError
from .notebook_model_providers import ModelProviderError
from .notebook_outbound_gate import OutboundGateError
from .notebook_policy import PolicyError
from .notebook_project import ProjectError
from .notebook_provider_registry import ProviderRegistryError
from .notebook_refusal_frame import refusal_body, system_code
from .notebook_review import ReviewError
from .notebook_runtime import RuntimeConfigError
from .notebook_selection import AgentError
from .notebook_threads import ThreadError
from .notebook_views_schema import ViewError

__all__ = ("DEFECT", "EXPECTED", "failure_code")

DEFECT = "agent_internal_error"
_REFUSALS = (
    AccessError, AgentError, ContextAssemblyError, EvidenceError, ExperimentError, LocalRuntimeError, ModelError,
    ModelProviderError, NotebookMCPError, OutboundGateError, PolicyError, ProjectError,
    ProviderRegistryError, RequestRefused, ReviewError, RuntimeConfigError, ThreadError,
    ViewError,
)
EXPECTED = (*_REFUSALS, OSError, sqlite3.Error)


def failure_code(error: Exception) -> str:
    if isinstance(error, _REFUSALS):
        return refusal_body(error)["error"]
    if isinstance(error, OSError | sqlite3.Error):
        return system_code(error)
    return DEFECT
