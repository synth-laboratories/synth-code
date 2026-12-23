"""The last test of a plugin's code, and whether it still speaks for the code and product here (SUB-605).

Actor: the person who runs `plugin-author test`. Operation: keep the verdict of that run. Resource: this
project's own state folder, never the project itself, which could ship a verdict of its own. The digest
and the versions are the host's; only the verdict and the check names come from the plugin's process.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .native import NativeRuntimeRefused, product_version
from .plugin_sdk import compute_plugin_tree_digest

__all__ = ("PluginTestReport", "TestVerdict", "keep_report", "last_report")

_SCHEMA = "synth-code/plugin-test/v1"
_FOLDER = "plugin-tests"
_PLUGIN_ID = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_CHECK_ID = re.compile(r"[a-z][a-z0-9_.-]{0,159}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FIELDS = frozenset({"schema", "digest", "host_version", "passed", "checks", "failed"})


class TestVerdict(StrEnum):
    __test__ = False

    NOT_TESTED = "not_tested"
    PASSED = "passed"
    FAILED = "failed"
    BUILD_CHANGED = "build_changed"
    HOST_CHANGED = "host_changed"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True, kw_only=True)
class PluginTestReport:
    verdict: TestVerdict
    host_version: str | None = None
    checks: int | None = None
    failed: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        match self.verdict:
            case TestVerdict.NOT_TESTED:
                return "Not tested"
            case TestVerdict.PASSED:
                return f"Passed · {self.checks} checks"
            case TestVerdict.FAILED:
                return f"Failed · {len(self.failed)} of {self.checks} checks"
            case TestVerdict.BUILD_CHANGED:
                return "Changed since its test"
            case TestVerdict.HOST_CHANGED:
                return f"Tested on {self.host_version}"
            case TestVerdict.UNREADABLE:
                return "Test report unreadable"

    def to_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict.value,
            "label": self.label,
            "host_version": self.host_version,
            "checks": self.checks,
            "failed": list(self.failed),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class _Kept:
    digest: str
    host_version: str
    passed: bool
    checks: int
    failed: tuple[str, ...]


def keep_report(state: Path, plugin_id: str, digest: str, answer: Mapping[str, object]) -> None:
    """Keep the verdict for the exact files that ran. A malformed answer raises ``ValueError``."""
    checks = answer.get("checks")
    if not isinstance(checks, list) or not all(isinstance(row, Mapping) for row in checks):
        raise ValueError("the report names no checks")
    kept = _decode({
        "schema": _SCHEMA,
        "digest": digest,
        "host_version": _host(),
        "passed": answer.get("compatible"),
        "checks": len(checks),
        "failed": [row.get("check_id") for row in checks if row.get("passed") is not True],
    })
    path = _path(state, plugin_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=path.parent, prefix=".report-")  # mkstemp makes it 0600.
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({
                "schema": _SCHEMA, "digest": kept.digest, "host_version": kept.host_version,
                "passed": kept.passed, "checks": kept.checks, "failed": list(kept.failed),
            }, stream)
        os.replace(partial, path)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise


def last_report(state: Path, plugin_id: str, *, digest: str | None, source: Path | None) -> PluginTestReport:
    """The last verdict, judged against the installed ``digest`` or the files now in ``source``."""
    if _PLUGIN_ID.fullmatch(plugin_id) is None:
        return PluginTestReport(verdict=TestVerdict.NOT_TESTED)
    try:
        with _path(state, plugin_id).open("rb") as stream:
            raw = stream.read(LIMITS.backend_process_bytes_max + 1)
    except FileNotFoundError:
        return PluginTestReport(verdict=TestVerdict.NOT_TESTED)
    except OSError:
        return PluginTestReport(verdict=TestVerdict.UNREADABLE)
    try:
        if len(raw) > LIMITS.backend_process_bytes_max:
            raise ValueError("oversized")
        kept = _decode(json.loads(raw))
    except (ValueError, RecursionError):
        return PluginTestReport(verdict=TestVerdict.UNREADABLE)
    now = compute_plugin_tree_digest(source) if digest is None and source is not None else digest
    if now != kept.digest:
        verdict = TestVerdict.BUILD_CHANGED
    elif _host() != kept.host_version:
        verdict = TestVerdict.HOST_CHANGED
    else:
        verdict = TestVerdict.PASSED if kept.passed else TestVerdict.FAILED
    return PluginTestReport(
        verdict=verdict, host_version=kept.host_version, checks=kept.checks, failed=kept.failed
    )


def _host() -> str:
    """The installed release, or `source` when the code runs from a checkout that was never installed."""
    try:
        return product_version()
    except NativeRuntimeRefused:
        return "source"


def _path(state: Path, plugin_id: str) -> Path:
    if _PLUGIN_ID.fullmatch(plugin_id) is None:
        raise ValueError("the plugin has no valid id")
    return state / _FOLDER / f"{plugin_id}.json"


def _decode(raw: object) -> _Kept:
    if not isinstance(raw, dict) or raw.keys() != _FIELDS or raw["schema"] != _SCHEMA:
        raise ValueError("not a kept test report")
    digest, host, passed, checks, failed = (raw[name] for name in ("digest", "host_version", "passed", "checks", "failed"))
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None or not isinstance(host, str) or not host:
        raise ValueError("the report names no build")
    if type(passed) is not bool or type(checks) is not int or not isinstance(failed, list):
        raise ValueError("the report has no verdict")
    names = tuple(name for name in failed if isinstance(name, str) and _CHECK_ID.fullmatch(name))
    if len(names) != len(failed) or len(names) > checks or (passed and not checks):
        raise ValueError("the report's checks do not add up")
    return _Kept(digest=digest, host_version=host, passed=passed, checks=checks, failed=names)
