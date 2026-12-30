"""Headless CLI and slash handlers for Chautauqua Lite (local Lean verification).


"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synth_code import notebook_person as person
from synth_code import notebook_theory as theory
from synth_code.limits import LIMITS
from synth_code.notebook_chautauqua import AdversarialKind, AdversarialOutcome
from synth_code.notebook_chautauqua_doppio import DoppioExecutionMode
from synth_code.notebook_doppio_fetch import fetch_doppio
from synth_code.notebook_project import NotebookProject

__all__ = ("add_parsers", "dispatch", "extract_params", "format_slash")

_CLI_PARAM_KEYS = (
    "chautauqua_action",
    "file",
    "name",
    "block_id",
    "rationale",
    "expected_sha",
    "kind",
    "outcome",
    "timeout",
    "binary_path",
    "execution_mode",
    "docker_image",
    "ssh_host",
    "remote_binary_path",
    "lean_project",
    "lake_bin",
    "export_path",
    "module",
    "export_target",
)


def extract_params(args: dict[str, Any]) -> dict[str, Any]:
    """Extract Chautauqua Lite and Doppio CLI parameters from parsed args."""
    return {key: args[key] for key in _CLI_PARAM_KEYS if key in args and args[key] is not None}


def add_parsers(commands: Any) -> None:
    """Attach `chautauqua` subcommands under `synth-code notebook` and `/notebook`."""
    chautauqua_parser = commands.add_parser(
        "chautauqua", help="Chautauqua Lite local Lean verification"
    )
    subcommands = chautauqua_parser.add_subparsers(dest="chautauqua_action", required=True)

    summary_parser = subcommands.add_parser(
        "summary", help="Show lock, adversarial checks, and dependency floor"
    )
    summary_parser.add_argument("file")
    summary_parser.add_argument("name")
    summary_parser.add_argument("--block-id")

    lock_parser = subcommands.add_parser("lock", help="Lock a theorem or lemma statement by SHA-256")
    lock_parser.add_argument("file")
    lock_parser.add_argument("name")
    lock_parser.add_argument("--rationale", default="")
    lock_parser.add_argument("--block-id")

    unlock_parser = subcommands.add_parser("unlock", help="Explicitly unlock a locked statement")
    unlock_parser.add_argument("file")
    unlock_parser.add_argument("name")
    unlock_parser.add_argument("--rationale", required=True)
    unlock_parser.add_argument("--expected-sha", required=True)
    unlock_parser.add_argument("--block-id")

    adversarial_parser = subcommands.add_parser(
        "adversarial", help="Record a typed adversarial / definition-fidelity check"
    )
    adversarial_parser.add_argument("file")
    adversarial_parser.add_argument("name")
    adversarial_parser.add_argument(
        "--kind", required=True, choices=[kind.value for kind in AdversarialKind]
    )
    adversarial_parser.add_argument(
        "--outcome", required=True, choices=[outcome.value for outcome in AdversarialOutcome]
    )
    adversarial_parser.add_argument("--rationale", required=True)
    adversarial_parser.add_argument("--block-id")

    check_parser = subcommands.add_parser(
        "check", help="Run local Lean check (fails closed if locked statement drifted)"
    )
    check_parser.add_argument("file")
    check_parser.add_argument("name")
    check_parser.add_argument("--block-id", required=True)
    check_parser.add_argument("--timeout", type=int, default=30)

    subcommands.add_parser("doppio-status", help="Show Doppio verified checker status")

    subcommands.add_parser("doppio-fetch", help="Download the pinned Doppio checker and verify it")

    doppio_cfg = subcommands.add_parser("doppio-configure", help="Configure Doppio checker binary")
    doppio_cfg.add_argument("--binary-path")
    doppio_cfg.add_argument("--expected-sha")
    doppio_cfg.add_argument(
        "--execution-mode",
        choices=[
            "auto",
            DoppioExecutionMode.NATIVE_X86_64.value,
            DoppioExecutionMode.DOCKER_AMD64.value,
            DoppioExecutionMode.REMOTE_SSH.value,
            DoppioExecutionMode.CUSTOM_RUNNER.value,
        ],
    )
    doppio_cfg.add_argument("--docker-image")
    doppio_cfg.add_argument("--ssh-host")
    doppio_cfg.add_argument("--remote-binary-path")
    doppio_cfg.add_argument("--lean-project")
    doppio_cfg.add_argument("--lake-bin")

    doppio_chk = subcommands.add_parser(
        "doppio-check", help="Run Doppio formally-verified proof checker"
    )
    doppio_chk.add_argument("file")
    doppio_chk.add_argument("name")
    doppio_chk.add_argument("--export-path")
    doppio_chk.add_argument("--module")
    doppio_chk.add_argument("--export-target")
    doppio_chk.add_argument("--timeout", type=int, default=120)


def dispatch(project: NotebookProject, owner: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Execute a Chautauqua Lite CLI/slash verb against a local notebook project."""
    verb = params.get("chautauqua_action")
    if verb == "doppio-status":
        return theory.handle(project, owner, "doppio_status", {})
    if verb == "doppio-fetch":  # Not an action of `theory.handle`, which agents reach too.
        return fetch_doppio(owner)
    if verb == "doppio-configure":
        cfg_params: dict[str, Any] = {}
        for src_key, dst_key in (
            ("binary_path", "binary_path"),
            ("expected_sha", "expected_sha256"),
            ("execution_mode", "execution_mode"),
            ("docker_image", "docker_image"),
            ("ssh_host", "ssh_host"),
            ("remote_binary_path", "remote_binary_path"),
            ("lean_project", "lean_project"),
            ("lake_bin", "lake_bin"),
        ):
            if src_key in params and params[src_key] is not None:
                cfg_params[dst_key] = params[src_key]
        return theory.handle(project, owner, "doppio_configure", cfg_params)
    if verb == "doppio-check":
        req: dict[str, Any] = {
            "file": params.get("file"),
            "name": params.get("name"),
            "timeout_seconds": int(params.get("timeout", 120)),
        }
        for opt_key in ("export_path", "module", "export_target"):
            if params.get(opt_key):
                req[opt_key] = params[opt_key]
        return theory.handle(project, owner, "doppio_check", req)

    file = params.get("file")
    name = params.get("name")
    block_id = params.get("block_id")
    base: dict[str, Any] = {"file": file, "name": name}
    if block_id:
        base["block_id"] = block_id
    if verb == "summary":
        return theory.handle(project, owner, "chautauqua_summary", base)
    if verb == "lock":
        return theory.handle(
            project,
            owner,
            "lock_statement",
            {**base, "author": person.NOT_RECORDED, "rationale": params.get("rationale", "")},
        )
    if verb == "unlock":
        return theory.handle(
            project,
            owner,
            "unlock_statement",
            {
                **base,
                "author": person.NOT_RECORDED,
                "rationale": params.get("rationale"),
                "expected_statement_sha256": params.get("expected_sha"),
            },
        )
    if verb == "adversarial":
        return theory.handle(
            project,
            owner,
            "record_adversarial",
            {
                **base,
                "kind": params.get("kind"),
                "outcome": params.get("outcome"),
                "author": person.NOT_RECORDED,
                "rationale": params.get("rationale"),
            },
        )
    if verb == "check":
        request = {**base, "timeout_seconds": int(params.get("timeout", 30))}
        preview = theory.handle(project, owner, "preview", request)
        return theory.handle(
            project, owner, "check", {**request, "approval_digest": preview["approval_digest"]}
        )
    raise theory.TheoryError(f"unknown chautauqua verb {verb!r}")


def format_slash(report: dict[str, Any]) -> str:
    """Concise terminal formatting for `/notebook chautauqua ...`."""
    if "verdict" in report and "execution_mode" in report:
        return (
            f"Doppio · {report.get('name')} · verdict={report.get('verdict')} · "
            f"mode={report.get('execution_mode')} · {str(report.get('receipt_id', ''))[:LIMITS.doppio_receipt_shown_chars]}"
        )
    if "trust_anchor" in report and "execution_mode" in report:
        state = (
            "ready"
            if report.get("ready")
            else ("unconfigured" if not report.get("configured") else "unavailable")
        )
        pinned = "yes" if report.get("hash_matches") else "no"
        return f"Doppio · {state} · mode={report.get('execution_mode')} · pinned={pinned}"
    if report.get("service") == "chautauqua-doppio" and "receipts" in report:
        return f"Doppio receipts · {len(report['receipts'])}"
    if "receipt_id" in report:
        return f"Chautauqua Lite check · {report.get('status')} · {report['receipt_id'][:12]}"
    lock = report["statement_lock"]
    adversarial = report["adversarial"]
    floor = report["floor"]
    doppio = report.get("doppio")
    doppio_suffix = f" · doppio={doppio['state']}" if isinstance(doppio, dict) else ""
    return (
        f"Chautauqua Lite · {report['name']} · "
        f"lock={lock['state']} · adversarial={adversarial['state']} · floor={floor['state']}"
        f"{doppio_suffix}"
    )
