"""Test a plugin where its code can reach nothing of the owner's.

The code sees the interpreter and a disposable copy of its own folder: no home folder, project,
key or network. It may start processes, because its tests are a pytest run, and those are
confined the same way. The report is what the plugin's own process says about it.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from synth_code_plugins._sdk.backend_process import BackendRefused, invoke_backend
from synth_code_plugins._sdk.contracts import Permission

from ..limits import LIMITS
from ..plugin_sdk import compute_plugin_tree_digest
from .models import AuthoringError, AuthoringErrorCode

__all__ = ("AuthorTestReport", "check_plugin_in_sandbox")

_WORKER = "synth_code.plugin_authoring._author_test_worker"


@dataclass(frozen=True, slots=True)
class AuthorTestReport:
    compatible: bool
    digest: str
    """Of the files that ran, taken before their code could change them."""
    body: dict[str, object]


def check_plugin_in_sandbox(source: Path) -> AuthorTestReport:
    """The report on the plugin at ``source``, or a refusal that says the tests did not run."""
    with tempfile.TemporaryDirectory(prefix="synth_plugin_test_") as scratch:
        copy = Path(scratch).resolve() / "plugins" / source.name
        shutil.copytree(source, copy, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        digest = compute_plugin_tree_digest(copy)
        try:
            body = invoke_backend(
                Path(sys.executable), Path(sys.base_prefix), _WORKER, copy.parent,
                frozenset({Permission.SUBPROCESS}), {"plugin": str(copy)},
                timeout=LIMITS.plugin_author_test_seconds,
            )
        except BackendRefused as refusal:
            raise AuthoringError(
                AuthoringErrorCode.TEST_NOT_RUN, source.name, f"{refusal.stage}: {refusal.code} ({refusal.cause})"
            ) from refusal
    compatible = body.get("compatible")
    if not isinstance(compatible, bool):
        raise AuthoringError(AuthoringErrorCode.TEST_NOT_RUN, source.name, "the report does not say whether it passed")
    return AuthorTestReport(compatible, digest, body)
