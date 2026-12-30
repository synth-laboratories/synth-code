"""Authorized behavioral test suite for SUB-605 plugin compatibility checks.

It runs the plugin's code as this user, without a sandbox: hooks and tools in this process,
its tests in a child process.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..program_env import named_env
from .approvals import ApprovalBook
from .bundle import build_bundle
from .bundle_models import BundleFormat, PackageError, PackageErrorCode, TrustDecision
from .contracts import (
    ApprovalTier,
    JsonObject,
    PluginManifest,
    SdkErrorCode,
    SdkValidationError,
    parse_semver,
)
from .packaging import PackageManager
from .runtime import LocalPluginHost

if TYPE_CHECKING:
    from .compat import CompatibilityCheckResult, HostCompatibilityProfile

__all__ = (
    "INPUTS_DIR",
    "author_inputs",
    "run_behavioral_checks",
    "run_plugin_pytest",
)


INPUTS_DIR = "tests/inputs"


def author_inputs(plugin_dir: Path) -> dict[str, JsonObject]:
    """`tests/inputs/<tool id>.json`: the input its author says each tool should be tried with."""
    inputs: dict[str, JsonObject] = {}
    for path in sorted((plugin_dir / INPUTS_DIR).glob("*.json")):
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"{INPUTS_DIR}/{path.name} must hold one JSON object")  # noqa: TRY004 - the content of a file is wrong, not an argument's type
        inputs[path.stem] = value
    return inputs


def _synthesize_sample_value(schema: Mapping[str, Any]) -> Any:
    # Preserve relationships such as matched, unique seeds across two trial arms.
    examples = schema.get("examples")
    if isinstance(examples, list) and examples:
        return copy.deepcopy(examples[0])
    raw_type = schema.get("type")
    kind = raw_type[0] if isinstance(raw_type, list) and raw_type else raw_type
    if kind == "object":
        props = schema.get("properties", {})
        required = schema.get("required", list(props.keys()))
        obj: dict[str, Any] = {}
        for key in required:
            if key in props and isinstance(props[key], dict):
                obj[key] = _synthesize_sample_value(props[key])
        return obj
    if kind == "array":
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            return [_synthesize_sample_value(item_schema), _synthesize_sample_value(item_schema)]
        return []
    if kind == "string":
        return "compat-sample"
    if kind == "integer":
        return int(schema.get("minimum", 1))
    if kind == "number":
        return float(schema.get("minimum", 1.0))
    if kind == "boolean":
        return True
    return None



def run_behavioral_checks(
    plugin_dir: Path,
    manifest: PluginManifest,
    profile: HostCompatibilityProfile,
    checks: list[CompatibilityCheckResult],
    sample_inputs: Mapping[str, JsonObject] | None,
) -> None:
    from .compat import CompatibilityCheckResult

    host = LocalPluginHost()

    # 1. Activation & typed RPC round-trip
    try:
        given = author_inputs(plugin_dir) if sample_inputs is None else sample_inputs
        receipt = host.load(plugin_dir, approved_grants=manifest.grants.capabilities)
        with contextlib.chdir(plugin_dir):
            for tool in manifest.tools:
                if tool.approval is not ApprovalTier.READ:
                    continue
                written = given.get(tool.id)
                sample = (
                    _synthesize_sample_value(manifest.schemas[tool.input_schema_ref])
                    if written is None
                    else dict(written)
                )
                try:
                    host.invoke_tool(manifest.id, tool.id, sample, approved_tiers=frozenset({ApprovalTier.READ}))
                except Exception as exc:
                    broke_contract = isinstance(exc, SdkValidationError) and exc.code is not SdkErrorCode.INPUT_INVALID
                    if written is not None or broke_contract:
                        raise
                    # A value made up from the schema proves nothing about a tool that needs a real one.
                    checks.append(
                        CompatibilityCheckResult(
                            check_id="behavior.tool_input_missing",
                            category="behavior",
                            passed=False,
                            severity="error",
                            diagnostic=f"{tool.id} was not tried: no written input, and a made-up one gave {exc}",
                            remediation=f"Write an input for it in {INPUTS_DIR}/{tool.id}.json.",
                        )
                    )
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.activation",
                category="behavior",
                passed=True,
                severity="error",
                diagnostic=f"activated cleanly (gen={receipt.generation}) and passed typed RPC checks",
                remediation="none",
            )
        )
    except Exception as exc:  # noqa: BLE001 - plugin code; the check fails with the cause
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.activation",
                category="behavior",
                passed=False,
                severity="error",
                diagnostic=f"activation or RPC check failed: {exc}",
                remediation="Ensure plugin register(ctx) and tool handlers match declared input/output JSON Schemas.",
            )
        )
        host.unload(manifest.id)
        return

    # 2. Cleanup & reload without duplicate hooks
    try:
        before_counts = host.hook_counts(manifest.id)
        host.reload(manifest.id, approved_grants=manifest.grants.capabilities)
        after_counts = host.hook_counts(manifest.id)
        host.unload(manifest.id)
        unloaded_counts = host.hook_counts(manifest.id)
        cleanup_ok = (before_counts == after_counts) and all(v == 0 for v in unloaded_counts.values())
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.cleanup",
                category="behavior",
                passed=cleanup_ok,
                severity="error",
                diagnostic=(
                    f"reload preserved exact hook counts {after_counts} and unload disposed all hooks"
                    if cleanup_ok
                    else f"hook leak detected (before={before_counts}, after={after_counts}, unloaded={unloaded_counts})"
                ),
                remediation="Register cleanup callbacks and avoid mutating global hook tables outside PluginContext.",
            )
        )
    except Exception as exc:  # noqa: BLE001 - plugin code; the check fails with the cause
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.cleanup",
                category="behavior",
                passed=False,
                severity="error",
                diagnostic=f"cleanup/reload failed: {exc}",
                remediation="Fix plugin reload or cleanup callbacks.",
            )
        )

    # 3. Denied actions (missing grants + missing approval tier)
    denied_ok = True
    denied_detail = "denied unapproved grants and elevated tool tiers cleanly"
    if manifest.grants.capabilities:
        probe_host = LocalPluginHost()
        try:
            probe_host.load(plugin_dir, approved_grants=frozenset())
            denied_ok = False
            denied_detail = "plugin loaded without required capabilities"
        except SdkValidationError as exc:
            if exc.code is not SdkErrorCode.PERMISSION_DENIED:
                denied_ok = False
                denied_detail = f"unexpected error code {exc.code.value} on missing grants"
    elevated_tools = [t for t in manifest.tools if t.approval is not ApprovalTier.READ]
    if denied_ok and elevated_tools:
        probe_host = LocalPluginHost()
        probe_host.load(plugin_dir, approved_grants=manifest.grants.capabilities)
        tool = elevated_tools[0]
        sample = _synthesize_sample_value(manifest.schemas[tool.input_schema_ref])
        try:
            probe_host.invoke_tool(
                manifest.id, tool.id, sample, approved_tiers=frozenset({ApprovalTier.READ})
            )
            denied_ok = False
            denied_detail = f"elevated tool {tool.id!r} executed without {tool.approval.value} approval"
        except SdkValidationError as exc:
            if exc.code is not SdkErrorCode.PERMISSION_DENIED:
                denied_ok = False
                denied_detail = f"unexpected error {exc.code.value} when approval missing"
        finally:
            probe_host.unload(manifest.id)
    checks.append(
        CompatibilityCheckResult(
            check_id="behavior.denied_actions",
            category="behavior",
            passed=denied_ok,
            severity="error",
            diagnostic=denied_detail,
            remediation="Ensure plugin declares required capabilities and respects runtime approval tiers.",
        )
    )

    # 4. Event replay idempotency
    replay_ok = True
    replay_detail = "no triggers declared (replay trivially idempotent)"
    if manifest.triggers:
        rhost = LocalPluginHost()
        rhost.load(plugin_dir, approved_grants=manifest.grants.capabilities)
        try:
            trig = manifest.triggers[0]
            # A trigger can require typed fields absent from the tool input schema.
            event_path = plugin_dir / INPUTS_DIR / "events" / f"{trig.id}.json"
            if event_path.is_file():
                ev_payload = json.loads(event_path.read_text(encoding="utf-8"))
                if not isinstance(ev_payload, dict):
                    raise ValueError(f"Expected an event object in {event_path.name}")
            else:
                ev_payload = {f: "replay-key-1" for f in trig.dedupe_key_fields}
                if manifest.tools:
                    ev_payload.update(_synthesize_sample_value(manifest.schemas[manifest.tools[0].input_schema_ref]))
            first = rhost.dispatch_event(trig.event_type, ev_payload, dedupe_key="compat-replay-1")
            second = rhost.dispatch_event(trig.event_type, ev_payload, dedupe_key="compat-replay-1")
            replay_ok = len(first) == 1 and len(second) == 1 and second[0].status == "deduplicated"
            replay_detail = (
                f"duplicate event delivery deduplicated cleanly (first={first[0].status}, second={second[0].status})"
                if replay_ok
                else f"replay failed deduplication: first={first}, second={second}"
            )
        except Exception as exc:  # noqa: BLE001 - plugin code; the check fails with the cause
            replay_ok = False
            replay_detail = f"replay check failed: {exc}"
        finally:
            rhost.unload(manifest.id)
    checks.append(
        CompatibilityCheckResult(
            check_id="behavior.replay",
            category="behavior",
            passed=replay_ok,
            severity="error",
            diagnostic=replay_detail,
            remediation="Ensure trigger handlers tolerate replay and declare deterministic dedupe_key_fields.",
        )
    )

    # 5 & 6. Isolated crash recovery + transactional upgrade & rollback
    with tempfile.TemporaryDirectory(prefix="synth_compat_pkg_") as tmp:
        tmp_path = Path(tmp)
        bundle_v1 = tmp_path / "v1.tar.gz"
        v2_src = tmp_path / "v2_src"
        shutil.copytree(plugin_dir, v2_src)
        parsed = parse_semver(manifest.version)
        next_ver = f"{parsed.major}.{parsed.minor}.{parsed.patch + 1}"
        toml_path = v2_src / "plugin.toml"
        toml_path.write_text(
            toml_path.read_text(encoding="utf-8").replace(
                f'version = "{manifest.version}"', f'version = "{next_ver}"', 1
            ),
            encoding="utf-8",
        )
        bundle_v2 = tmp_path / "v2.tar.gz"
        m1 = build_bundle(
            plugin_dir,
            bundle_v1,
            bundle_format=BundleFormat.TAR_GZ,
            available_dependencies=profile.available_dependencies,
        )
        m2 = build_bundle(
            v2_src,
            bundle_v2,
            bundle_format=BundleFormat.TAR_GZ,
            available_dependencies=profile.available_dependencies,
        )

        store = tmp_path / "store"
        approvals = ApprovalBook(tmp_path / "approvals")
        pm = PackageManager(
            store,
            approvals=approvals,
            host_version=profile.host_version,
            host_api_version=profile.sdk_api_version,
            available_dependencies=profile.available_dependencies,
        )
        t1 = TrustDecision(True, m1.content_digest, m1.requested_grants.capabilities, "compat-suite")
        pm.install(bundle_v1, trust=t1)
        sentinel = pm.user_data_dir(manifest.id) / "user_state.txt"
        sentinel.write_text("keep-me", encoding="utf-8")

        # 5. Crash recovery on interrupted upgrade
        t2 = TrustDecision(True, m2.content_digest, m2.requested_grants.capabilities, "compat-suite")

        def _crash(phase: str) -> None:
            if phase == "before_commit":
                raise RuntimeError("simulated power loss")

        crash_triggered = False
        try:
            pm.upgrade(manifest.id, bundle_v2, trust=t2, _fault_hook=_crash)
        except RuntimeError:
            crash_triggered = True
        pm_restarted = PackageManager(
            store,
            approvals=approvals,
            host_version=profile.host_version,
            host_api_version=profile.sdk_api_version,
            available_dependencies=profile.available_dependencies,
        )
        recovered = pm_restarted.get_installed(manifest.id)
        crash_ok = (
            crash_triggered
            and bool(pm_restarted.last_recovery_receipts)
            and recovered is not None
            and recovered.version == manifest.version
            and sentinel.read_text(encoding="utf-8") == "keep-me"
        )
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.crash_recovery",
                category="behavior",
                passed=crash_ok,
                severity="error",
                diagnostic=(
                    f"interrupted upgrade recovered to {manifest.version} with user data intact"
                    if crash_ok
                    else "interrupted upgrade failed to recover cleanly"
                ),
                remediation="Ensure bundle files remain deterministic and free of symlinks.",
            )
        )

        # 6. Upgrade + grant non-carryover + rollback
        upgrade_ok = True
        upgrade_detail = ""
        try:
            # Stale trust decision (v1 digest) MUST be refused for v2!
            stale_refused = False
            try:
                pm_restarted.upgrade(manifest.id, bundle_v2, trust=t1)
            except PackageError as exc:
                stale_refused = exc.code is PackageErrorCode.TRUST_REQUIRED
            upgraded = pm_restarted.upgrade(manifest.id, bundle_v2, trust=t2)
            rolled = pm_restarted.rollback(manifest.id)
            upgrade_ok = (
                stale_refused
                and upgraded.version == next_ver
                and rolled.version == manifest.version
                and sentinel.read_text(encoding="utf-8") == "keep-me"
            )
            upgrade_detail = (
                f"upgraded {manifest.version} -> {next_ver} (stale trust refused) and rolled back cleanly"
                if upgrade_ok
                else "upgrade/rollback verification failed"
            )
        except Exception as exc:  # noqa: BLE001 - plugin code; the check fails with the cause
            upgrade_ok = False
            upgrade_detail = f"upgrade/rollback failed: {exc}"
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.upgrade",
                category="behavior",
                passed=upgrade_ok,
                severity="error",
                diagnostic=upgrade_detail,
                remediation="Ensure plugin manifests upgrade cleanly without breaking schema contracts.",
            )
        )


_PYTEST_CONFIGS = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")


def _own_pytest_config(plugin_dir: Path) -> str:
    """The plugin's own pytest file or an empty one. Without a name pytest reads the folders above."""
    return next((str(plugin_dir / name) for name in _PYTEST_CONFIGS if (plugin_dir / name).is_file()), os.devnull)


def run_plugin_pytest(
    plugin_dir: Path, checks: list[CompatibilityCheckResult]
) -> None:
    from .compat import CompatibilityCheckResult

    tests_dir = plugin_dir / "tests"
    test_files = list(tests_dir.glob("test_*.py")) if tests_dir.is_dir() else []
    if not test_files:
        return
    if find_spec("pytest") is None:
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.plugin_tests_not_run",
                category="behavior",
                passed=False,
                severity="error",
                diagnostic=f"{len(test_files)} test file(s) did not run: {sys.executable} has no pytest",
                remediation="Install pytest for this Python and test again.",
            )
        )
        return
    sdk_python_root = str(Path(__file__).resolve().parents[2])
    # The plugin's tests see the names a stdio MCP server sees, not the keys this shell holds.
    env = named_env()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing_pp = os.environ.get("PYTHONPATH", "")
    abs_entries = [sdk_python_root]
    for item in existing_pp.split(os.pathsep):
        if item:
            abs_entries.append(str(Path(item).resolve()))
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(abs_entries))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "--rootdir",
            str(plugin_dir),
            "--confcutdir",
            str(plugin_dir),
            "-c",
            _own_pytest_config(plugin_dir),
            "-o",
            "addopts=",
            str(tests_dir),
            "-q",
        ],
        cwd=plugin_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        checks.append(
            CompatibilityCheckResult(
                check_id="behavior.plugin_tests",
                category="behavior",
                passed=False,
                severity="error",
                diagnostic="plugin pytest suite timed out after 30s",
                remediation="Keep plugin unit tests fast, deterministic, and offline.",
            )
        )
        return
    passed = proc.returncode == 0
    summary_line = (stdout.strip().splitlines() or [stderr.strip() or "no output"])[-1]
    checks.append(
        CompatibilityCheckResult(
            check_id="behavior.plugin_tests",
            category="behavior",
            passed=passed,
            severity="error",
            diagnostic=f"plugin tests exited {proc.returncode}: {summary_line}",
            remediation="Fix failing tests under tests/ before publishing.",
        )
    )


