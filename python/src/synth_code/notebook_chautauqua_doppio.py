"""First-class integration for Lean's Doppio formally-verified x86-64 proof checker.

Upstream: https://github.com/leanprover/doppio (https://leanprover.github.io/doppio/).
Stores owner configuration in `owner/doppio-tool.json` and auditable verification receipts
in `owner/chautauqua-doppio.json` inside the private `0700` owner directory.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from synth_code.notebook_chautauqua import enforce_statement_lock, statement_digest
from synth_code.notebook_lock import let_go
from synth_code.notebook_project import NotebookProject, _read, _write
from synth_code.notebook_theory_source import (
    TheoryError,
    locate,
    read_sources,
)

from .limits import LIMITS
from .notebook_chautauqua_doppio_binding import current_binding
from .notebook_chautauqua_doppio_runner import docker_binary, run_container, run_local
from .notebook_lean_export import ExportError, export_statement
from .notebook_lean_worker import SANDBOX, LeanStopped, StopReason
from .notebook_theory_epistemic import STANDARD_AXIOMS

__all__ = (
    "DOPPIO_PINNED_BINARY_SHA256",
    "DOPPIO_REPO",
    "DOPPIO_TRUST_ANCHOR",
    "DOPPIO_WEBSITE",
    "DoppioExecutionMode",
    "DoppioVerdict",
    "configure_doppio",
    "doppio_status",
    "doppio_summary",
    "handle_doppio",
    "list_doppio_receipts",
    "run_doppio_check",
    "verify_export_contains_target",
)

DOPPIO_REPO = "https://github.com/leanprover/doppio"
DOPPIO_WEBSITE = "https://leanprover.github.io/doppio/"
DOPPIO_PINNED_BINARY_SHA256 = "ad803a392c206e5ace44983dac0fac5e2b6b59371b280e47b41e69c58fa17bfa"
DOPPIO_TRUST_ANCHOR: dict[str, Any] = {
    "repo": DOPPIO_REPO,
    "website": DOPPIO_WEBSITE,
    "binary_relpath": "checker/bin/doppio",
    "binary_sha256": DOPPIO_PINNED_BINARY_SHA256,
    "soundness_theorems": ["Doppio.sound", "Doppio.safe"],
    "lean_toolchain": "leanprover/lean4:v4.37.0",
    "con_leche_commit": "e3f386afa3429c9cae6e8f1280710eb23a120683",
    "kraken_commit": "f354d1e3462ad3c6d4c8a66fa336ea7d6ed831e0",
    "axioms": ["Classical.choice", "Quot.sound", "propext"],
}

_CONFIG_FILE = "doppio-tool.json"
_RECEIPTS_FILE = "chautauqua-doppio.json"
_DEFAULT_DOCKER_IMAGE = "alpine:3.20"
_MAX_RECORDS = LIMITS.notebook_theory_max_receipts
_MAX_BINARY_BYTES = LIMITS.doppio_binary_bytes_max
_MAX_EXPORT_BYTES = LIMITS.doppio_export_bytes_max
_MAX_DIAGNOSTICS_CHARS = LIMITS.doppio_diagnostics_chars_max
_TIMEOUT_DEFAULT = LIMITS.doppio_timeout_seconds_default
_TIMEOUT_MAX = LIMITS.doppio_timeout_seconds_max

_DIGEST_RE = re.compile(r"^[a-f0-9]{64}\Z")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}\Z")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,127}\Z")
_REMOTE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/@+-]{1,511}\Z")
_VERDICT_RE = re.compile(r"\bverdict\s+(\d+)\b", re.IGNORECASE)


class DoppioVerdict(StrEnum):
    ACCEPTED = "accepted"
    # The soundness theorem is about one binary. The yes of any other program is not Doppio's.
    ACCEPTED_BY_ANOTHER = "accepted_by_another_binary"
    REJECTED = "rejected"
    EMPTY_EXPORT = "empty_export"
    BINARY_HASH_MISMATCH = "binary_hash_mismatch"
    EXPORT_FAILED = "export_failed"
    UNAVAILABLE = "unavailable"
    TIMED_OUT = "timed_out"
    ERROR = "error"


class DoppioExecutionMode(StrEnum):
    NATIVE_X86_64 = "native_x86_64"
    DOCKER_AMD64 = "docker_amd64"
    REMOTE_SSH = "remote_ssh"
    CUSTOM_RUNNER = "custom_runner"
    UNAVAILABLE = "unavailable"


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _require_string(params: Mapping[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TheoryError(f"missing {key}")
    return value.strip()


def _validate_store_shape(filename: str, payload: dict[str, Any]) -> None:
    if filename == _RECEIPTS_FILE and not isinstance(payload.get("receipts"), list):
        raise TheoryError(f"invalid doppio store {filename}")
    if filename == _CONFIG_FILE and not isinstance(payload, dict):
        raise TheoryError(f"invalid doppio store {filename}")


def _load_store(
    descriptor: int, owner: Path, filename: str, default: dict[str, Any]
) -> dict[str, Any]:
    if not (owner / filename).is_file():
        return json.loads(json.dumps(default))
    try:
        parsed = json.loads(_read(descriptor, filename))
    except json.JSONDecodeError as exc:
        raise TheoryError(f"corrupt doppio store {filename}") from exc
    if not isinstance(parsed, dict):
        raise TheoryError(f"invalid doppio store {filename}")
    _validate_store_shape(filename, parsed)
    return parsed


def _write_verified_store(descriptor: int, filename: str, payload: dict[str, Any]) -> None:
    _validate_store_shape(filename, payload)
    _write(descriptor, filename, _json_bytes(payload))
    persisted = json.loads(_read(descriptor, filename))
    assert isinstance(persisted, dict)
    _validate_store_shape(filename, persisted)


def _read_store_shared(owner: Path, filename: str, default: dict[str, Any]) -> dict[str, Any]:
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        return _load_store(descriptor, owner, filename, default)
    finally:
        let_go(descriptor)


def _sha256_file(path: Path, *, seal: Path | None = None) -> str:
    digest, total = hashlib.sha256(), 0
    with path.open("rb") as handle, (seal.open("xb") if seal else nullcontext()) as copy:
        while chunk := handle.read(LIMITS.doppio_read_chunk_bytes):
            total += len(chunk)
            if total > _MAX_BINARY_BYTES:
                raise TheoryError("doppio binary exceeds size limit")
            if copy is not None:
                copy.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def _is_elf_x86_64(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            hdr = handle.read(20)
    except OSError:
        return False
    return len(hdr) >= 20 and hdr[:4] == b"\x7fELF" and hdr[4] == 2 and hdr[18:20] == b"\x3e\x00"


def _trim_diagnostics(text: str) -> str:
    cleaned = text.strip()
    return (
        cleaned
        if len(cleaned) <= _MAX_DIAGNOSTICS_CHARS
        else cleaned[: _MAX_DIAGNOSTICS_CHARS - 14] + "\n...[truncated]"
    )


def verify_export_contains_target(
    raw: bytes, target: str, permitted: frozenset[str] = STANDARD_AXIOMS
) -> tuple[bool, int, str | None]:
    """Structural check only. The receipt and kernel type digest authorize the bytes separately."""
    if not target or not raw or len(raw) > _MAX_EXPORT_BYTES or not permitted <= STANDARD_AXIOMS:
        return False, 0, "empty_export: invalid target, size or policy"
    names = {0: ""}
    count, matches = 0, 0
    final = False
    try:
        for line in raw.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict):
                return False, count, "empty_export: malformed row"
            final = False
            if "in" in row:
                index = row["in"]
                part = row["str"] if "str" in row else row["num"]
                parent = names[part["pre"]]
                segment = part["str"] if "str" in row else str(part["i"])
                if index in names or not isinstance(segment, str):
                    return False, count, "empty_export: invalid name"
                names[index] = f"{parent}.{segment}" if parent else segment
            for kind in ("thm", "axiom", "def", "opaque"):
                if kind not in row:
                    continue
                count += 1
                value = row[kind]
                name = names[value["name"]]
                if kind == "axiom" and name not in permitted:
                    return False, count, "empty_export: unapproved_axiom outside checked policy"
                if name == target:
                    if kind != "thm" or "value" not in value or "type" not in value:
                        return False, count, "empty_export: target is not a theorem"
                    matches += 1
                    final = True
    except (LookupError, ValueError, TypeError, RecursionError):
        return False, count, "empty_export: malformed export"
    if not final or matches != 1:
        return False, count, "empty_export: expected one exact final theorem"
    return True, count, None


def _read_config(owner: Path) -> dict[str, Any]:
    config = _read_store_shared(owner, _CONFIG_FILE, {})
    if not config.get("binary_path") and (
        env_bin := os.environ.get("SYNTH_NOTEBOOK_DOPPIO", "").strip()
    ):
        return {**config, "binary_path": env_bin}
    return config


def _resolve_execution_mode(
    config: Mapping[str, Any], binary_path: Path | None
) -> tuple[DoppioExecutionMode, str | None]:
    requested = str(config.get("execution_mode") or "auto")
    unavailable = DoppioExecutionMode.UNAVAILABLE
    if requested == "remote_ssh":
        return unavailable, "remote checker confinement unavailable"
    if not binary_path or not binary_path.is_file():
        return unavailable, "doppio binary not configured"
    if requested in {"docker_amd64", "native_x86_64"} or (
        requested == "auto" and _is_elf_x86_64(binary_path)
    ):
        if not docker_binary():
            return unavailable, "confined amd64 execution requires Docker"
        return DoppioExecutionMode.DOCKER_AMD64, None
    if (
        requested in {"custom_runner", "auto"}
        and SANDBOX.is_file()
        and os.access(binary_path, os.X_OK)
    ):
        return DoppioExecutionMode.CUSTOM_RUNNER, None
    return unavailable, "no confined checker available"


def doppio_status(owner: Path) -> dict[str, Any]:
    """Return passive local Doppio readiness, binary hash status, and trust anchor."""
    config = _read_config(owner)
    raw_bin = config.get("binary_path")
    binary_path = Path(raw_bin) if isinstance(raw_bin, str) and raw_bin.strip() else None
    binary_exists = binary_path is not None and binary_path.is_file()
    expected_sha = str(config.get("expected_sha256") or DOPPIO_PINNED_BINARY_SHA256)
    actual_sha: str | None = None
    hash_error: str | None = None
    if binary_exists:
        assert binary_path is not None
        try:
            actual_sha = _sha256_file(binary_path)
        except (OSError, TheoryError) as exc:
            hash_error = str(exc)
    hash_matches = bool(actual_sha is not None and actual_sha == expected_sha)
    mode, mode_reason = _resolve_execution_mode(config, binary_path)
    reason = mode_reason or hash_error
    if actual_sha and not hash_matches:
        reason = "binary_hash_mismatch"
    configured = bool(
        binary_path is not None or (config.get("ssh_host") and config.get("remote_binary_path"))
    )
    ready = mode is not DoppioExecutionMode.UNAVAILABLE and hash_error is None and hash_matches
    return {
        "configured": configured,
        "ready": ready,
        "binary_path": str(binary_path) if binary_path else None,
        "binary_exists": binary_exists,
        "binary_sha256": actual_sha,
        "expected_sha256": expected_sha,
        "pinned_sha256": DOPPIO_PINNED_BINARY_SHA256,
        "hash_matches": hash_matches,
        "execution_mode": mode.value,
        "configured_mode": str(config.get("execution_mode") or "auto"),
        "docker_image": str(config.get("docker_image") or _DEFAULT_DOCKER_IMAGE),
        "docker_available": docker_binary() is not None,
        "ssh_host": config.get("ssh_host"),
        "remote_binary_path": config.get("remote_binary_path"),
        "lean_project": config.get("lean_project"),
        "lake_bin": config.get("lake_bin"),
        "reason": reason,
        "trust_anchor": DOPPIO_TRUST_ANCHOR,
    }


def _validate_abs_path(value: Any, *, field: str, owner: Path) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not value.strip():
        raise TheoryError(f"invalid {field}")
    path = Path(value.strip())
    if not path.is_absolute():
        raise TheoryError(f"{field} must be an absolute path")
    if path.resolve(strict=False).is_relative_to(owner.resolve(strict=True)):
        raise TheoryError(f"{field} overlaps private owner directory")
    return str(path)


def _validate_pattern(
    value: Any, pattern: re.Pattern[str], field: str, *, allow_empty: bool = False
) -> str | None:
    if value is None or value == "":
        if allow_empty:
            return None
        raise TheoryError(f"invalid {field}")
    if not isinstance(value, str) or not pattern.fullmatch(value.strip()):
        raise TheoryError(f"invalid {field}")
    return value.strip()


def configure_doppio(owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Persist validated Doppio runner configuration into `owner/doppio-tool.json`."""
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        config = _load_store(descriptor, owner, _CONFIG_FILE, {})
        for path_field in ("binary_path", "lean_project", "lake_bin"):
            if path_field in params:
                config[path_field] = _validate_abs_path(
                    params[path_field], field=path_field, owner=owner
                )
        if "expected_sha256" in params:
            raw_sha = params["expected_sha256"]
            if raw_sha is None or raw_sha == "":
                config["expected_sha256"] = DOPPIO_PINNED_BINARY_SHA256
            elif isinstance(raw_sha, str) and _DIGEST_RE.fullmatch(raw_sha.strip().lower()):
                config["expected_sha256"] = raw_sha.strip().lower()
            else:
                raise TheoryError("invalid expected_sha256")
        elif "expected_sha256" not in config:
            config["expected_sha256"] = DOPPIO_PINNED_BINARY_SHA256
        if "allow_unpinned" in params and params["allow_unpinned"] is not None:
            if params["allow_unpinned"] is not False:
                raise TheoryError(
                    "allow_unpinned is refused: only a checker with the expected SHA-256 runs"
                )
            config.pop("allow_unpinned", None)
        if "execution_mode" in params and params["execution_mode"] is not None:
            raw_mode = params["execution_mode"]
            allowed = {"auto", "native_x86_64", "docker_amd64", "remote_ssh", "custom_runner"}
            if not isinstance(raw_mode, str) or raw_mode not in allowed:
                raise TheoryError(f"invalid execution_mode {raw_mode!r}")
            config["execution_mode"] = raw_mode
        if "docker_image" in params and params["docker_image"] is not None:
            config["docker_image"] = _validate_pattern(
                params["docker_image"], _IMAGE_RE, "docker_image"
            )
        if "ssh_host" in params:
            config["ssh_host"] = _validate_pattern(
                params["ssh_host"], _SSH_HOST_RE, "ssh_host", allow_empty=True
            )
        if "remote_binary_path" in params:
            config["remote_binary_path"] = _validate_pattern(
                params["remote_binary_path"],
                _REMOTE_PATH_RE,
                "remote_binary_path",
                allow_empty=True,
            )
        config["configured_at"] = datetime.now(UTC).isoformat()
        _write_verified_store(descriptor, _CONFIG_FILE, config)
    finally:
        let_go(descriptor)
    return doppio_status(owner)


def _store_receipt(owner: Path, entry: dict[str, Any]) -> dict[str, Any]:
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        store = _load_store(descriptor, owner, _RECEIPTS_FILE, {"receipts": []})
        store["receipts"].append(entry)
        if len(store["receipts"]) > _MAX_RECORDS:
            store["receipts"] = store["receipts"][-_MAX_RECORDS:]
        _write_verified_store(descriptor, _RECEIPTS_FILE, store)
        return entry
    finally:
        let_go(descriptor)


def _resolve_export_file(project: NotebookProject, owner: Path, raw_path: str) -> Path:
    if "\x00" in raw_path:
        raise TheoryError("invalid export_path")
    path = Path(raw_path)
    if ".." in path.parts:
        raise TheoryError("export_path cannot traverse outside project root")
    root_resolved, owner_resolved = project.root.resolve(strict=True), owner.resolve(strict=True)
    raw_target = path if path.is_absolute() else (root_resolved / path)
    if raw_target.is_symlink():
        raise TheoryError("export_path cannot be a symlink")
    candidate = raw_target.resolve(strict=False)
    if candidate.is_relative_to(owner_resolved):
        raise TheoryError("export_path overlaps private owner directory")
    if not candidate.is_relative_to(root_resolved):
        raise TheoryError("export_path escapes project root")
    if candidate.suffix.lower() != ".ndjson":
        raise TheoryError("export_path must be an .ndjson file")
    if not candidate.is_file():
        raise TheoryError(f"export file not found: {raw_path}")
    return candidate


def _parse_verdict(stdout: str, stderr: str, returncode: int) -> tuple[DoppioVerdict, int | None]:
    matches = list(_VERDICT_RE.finditer(f"{stdout}\n{stderr}"))
    if not matches:
        return (DoppioVerdict.REJECTED if returncode != 0 else DoppioVerdict.ERROR), None
    if len(matches) != 1 or len(matches[0].group(1)) > 10:
        return DoppioVerdict.ERROR, None
    code = int(matches[0].group(1))
    if code == 0 and returncode == 0:
        return DoppioVerdict.ACCEPTED, code
    return DoppioVerdict.REJECTED, code


def _invoke_doppio(
    mode: DoppioExecutionMode, binary: Path, export: Path, config: Mapping[str, Any], timeout: int
) -> tuple[DoppioVerdict, int | None, int | None, str]:
    try:
        if mode is DoppioExecutionMode.DOCKER_AMD64:
            result = run_container(
                binary, export, config.get("docker_image") or _DEFAULT_DOCKER_IMAGE, timeout
            )
        elif mode is DoppioExecutionMode.CUSTOM_RUNNER:
            result = run_local(binary, export, timeout)
        else:
            return DoppioVerdict.UNAVAILABLE, None, None, "no confined checker"
    except (OSError, subprocess.SubprocessError) as exc:
        return DoppioVerdict.ERROR, None, None, _trim_diagnostics(str(exc))
    if isinstance(result, LeanStopped):
        verdict = (
            DoppioVerdict.TIMED_OUT
            if result.reason == StopReason.TIME_LIMIT
            else DoppioVerdict.ERROR
        )
        return verdict, None, None, result.detail
    verdict, code = _parse_verdict(result.output, "", result.code)
    return verdict, code, result.code, _trim_diagnostics(result.output)


def run_doppio_check(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Run Doppio verification on a Lean declaration, enforcing lock, export, and hash invariants."""
    file, name = _require_string(params, "file"), _require_string(params, "name")
    timeout = params.get("timeout_seconds", _TIMEOUT_DEFAULT)
    if type(timeout) is not int or not 1 <= timeout <= _TIMEOUT_MAX:
        raise TheoryError("timeout outside supported bounds")
    export_target = _require_string(params, "export_target") if "export_target" in params else name

    declaration = locate(file, read_sources(project.root, file, [])[file], name)
    enforce_statement_lock(project, owner, file=file, name=name)

    project_id = project.read().project_id
    stmt_sha = statement_digest(declaration.statement)
    config = _read_config(owner)
    raw_bin = config.get("binary_path")
    binary_path = Path(raw_bin) if isinstance(raw_bin, str) and raw_bin.strip() else None
    expected_sha = str(config.get("expected_sha256") or DOPPIO_PINNED_BINARY_SHA256)
    mode, mode_reason = _resolve_execution_mode(config, binary_path)
    start = time.monotonic()
    binding: dict = {}
    raw_export_path = params.get("export_path")
    export_source = "explicit_file" if raw_export_path is not None else "staged_theory"

    def _finish(verdict: DoppioVerdict, **extra: Any) -> dict[str, Any]:
        now = datetime.now(UTC).isoformat()
        export_sha, binary_sha = extra.get("export_sha"), extra.get("binary_sha")
        rid = hashlib.sha256(
            _json_bytes([project_id, file, name, stmt_sha, export_sha, verdict.value, now])
        ).hexdigest()
        return _store_receipt(
            owner,
            {
                "receipt_id": rid,
                "project_id": project_id,
                "file": file,
                "name": name,
                "export_target": export_target,
                "statement_sha256": stmt_sha,
                "source_digest": declaration.source_digest,
                "export_sha256": export_sha,
                "export_declarations": extra.get("decl_count", 0),
                "export_source": export_source,
                "binding": binding,
                "execution_mode": mode.value,
                "binary_path": str(binary_path) if binary_path else None,
                "binary_sha256": binary_sha,
                "expected_sha256": expected_sha,
                "pinned_match": bool(
                    binary_sha is not None and binary_sha == DOPPIO_PINNED_BINARY_SHA256
                ),
                "verdict": verdict.value,
                "verdict_code": extra.get("verdict_code"),
                "exit_code": extra.get("exit_code"),
                "accepted": verdict is DoppioVerdict.ACCEPTED,
                "refusal_code": extra.get("refusal_code"),
                "diagnostics": extra.get("diagnostics", ""),
                "elapsed_seconds": round(time.monotonic() - start, 3),
                "recorded_at": now,
                "trust_anchor": DOPPIO_TRUST_ANCHOR,
            },
        )

    if (
        binary_path
        and binary_path.is_file()
        and (actual_sha := _sha256_file(binary_path)) != expected_sha
    ):
        return _finish(
            DoppioVerdict.BINARY_HASH_MISMATCH,
            binary_sha=actual_sha,
            refusal_code="binary_hash_mismatch",
        )
    if mode is DoppioExecutionMode.UNAVAILABLE or binary_path is None:
        return _finish(
            DoppioVerdict.UNAVAILABLE, refusal_code="doppio_unavailable", diagnostics=mode_reason
        )
    if export_target != name:
        return _finish(DoppioVerdict.EXPORT_FAILED, refusal_code="target_mismatch")
    try:
        binding = current_binding(project, owner, declaration)
    except (TheoryError, OSError) as exc:
        return _finish(
            DoppioVerdict.EXPORT_FAILED,
            refusal_code="theory_binding_required",
            diagnostics=str(exc),
        )
    if params.get("module", binding["module"]) != binding["module"]:
        return _finish(DoppioVerdict.EXPORT_FAILED, refusal_code="module_mismatch")
    path = owner / "doppio-latest.ndjson"
    if raw_export_path is not None:
        path = _resolve_export_file(project, owner, _require_string(params, "export_path"))
    if path.is_symlink() or not path.is_file():
        return _finish(DoppioVerdict.EXPORT_FAILED, refusal_code="staged_export_missing")
    with path.open("rb") as stream:
        export_bytes = stream.read(_MAX_EXPORT_BYTES + 1)
    export_sha = hashlib.sha256(export_bytes).hexdigest()
    if not export_bytes or len(export_bytes) > _MAX_EXPORT_BYTES:
        return _finish(DoppioVerdict.EMPTY_EXPORT, refusal_code="empty_export")
    if export_sha != binding["staged_export_sha256"]:
        return _finish(
            DoppioVerdict.EXPORT_FAILED,
            refusal_code="export_digest_mismatch",
            export_sha=export_sha,
        )
    valid, decl_count, error = verify_export_contains_target(
        export_bytes, name, frozenset(binding["allowed_axioms"])
    )
    if not valid:
        return _finish(DoppioVerdict.EMPTY_EXPORT, refusal_code="empty_export", diagnostics=error)
    with tempfile.TemporaryDirectory(prefix="chautauqua_doppio_") as folder:
        tmp_export = Path(folder).resolve() / "target.ndjson"
        tmp_export.write_bytes(export_bytes)
        try:
            kernel_digest = export_statement(tmp_export)
        except ExportError as exc:
            return _finish(
                DoppioVerdict.EXPORT_FAILED, refusal_code="invalid_statement", diagnostics=str(exc)
            )
        if kernel_digest != binding["kernel_statement_sha256"]:
            return _finish(DoppioVerdict.EXPORT_FAILED, refusal_code="statement_mismatch")
        sealed = tmp_export.parent / "bin" / "doppio"
        sealed.parent.mkdir()
        actual_sha = _sha256_file(binary_path, seal=sealed)
        if actual_sha != expected_sha:
            raise TheoryError("binary_hash_mismatch: the checker changed while it was checked")
        tmp_export.chmod(0o444)
        sealed.chmod(0o555)
        verdict, verdict_code, exit_code, diag = _invoke_doppio(
            mode, sealed, tmp_export, config, timeout
        )
        if verdict is DoppioVerdict.ACCEPTED and (
            _sha256_file(sealed) != actual_sha or _sha256_file(tmp_export) != export_sha
        ):
            return _finish(DoppioVerdict.ERROR, refusal_code="sealed_inputs_changed")
    if verdict is DoppioVerdict.ACCEPTED:
        try:
            enforce_statement_lock(project, owner, file=file, name=name)
            if current_binding(project, owner, declaration) != binding:
                raise TheoryError("the theory check changed")
        except (TheoryError, OSError) as exc:
            return _finish(
                DoppioVerdict.EXPORT_FAILED, refusal_code="binding_changed", diagnostics=str(exc)
            )
    if verdict is DoppioVerdict.ACCEPTED and actual_sha != DOPPIO_PINNED_BINARY_SHA256:
        verdict = DoppioVerdict.ACCEPTED_BY_ANOTHER
    return _finish(
        verdict,
        export_sha=export_sha,
        decl_count=decl_count,
        binary_sha=actual_sha,
        verdict_code=verdict_code,
        exit_code=exit_code,
        refusal_code=None if verdict is DoppioVerdict.ACCEPTED else verdict.value,
        diagnostics=diag,
    )


def list_doppio_receipts(
    project: NotebookProject, owner: Path, *, file: str | None = None, name: str | None = None
) -> list[dict[str, Any]]:
    """Return Doppio receipts scoped to this notebook project (optionally filtered)."""
    project_id = project.read().project_id
    store = _read_store_shared(owner, _RECEIPTS_FILE, {"receipts": []})
    return [
        rec
        for rec in store["receipts"]
        if isinstance(rec, dict)
        and rec.get("project_id") == project_id
        and (file is None or rec.get("file") == file)
        and (name is None or rec.get("name") == name)
    ]


def doppio_summary(
    project: NotebookProject, owner: Path, *, file: str, name: str
) -> dict[str, Any]:
    """Summarize latest Doppio receipt, live freshness, and binary readiness for `(file, name)`."""
    try:
        decl = locate(file, read_sources(project.root, file, [])[file], name)
        live_stmt_sha: str | None = statement_digest(decl.statement)
        live_source_digest: str | None = decl.source_digest
    except (TheoryError, OSError):
        live_stmt_sha, live_source_digest = None, None

    matching = list_doppio_receipts(project, owner, file=file, name=name)
    latest = (
        max(matching, key=lambda item: str(item.get("recorded_at") or "")) if matching else None
    )
    fresh = bool(
        latest is not None
        and live_stmt_sha is not None
        and live_source_digest is not None
        and latest.get("statement_sha256") == live_stmt_sha
        and latest.get("source_digest") == live_source_digest
    )
    if fresh and latest and latest.get("verdict") == DoppioVerdict.ACCEPTED.value:
        try:
            binding = current_binding(project, owner, decl)
            fresh = (
                latest.get("accepted") is True
                and binding == latest.get("binding")
                and latest.get("export_target") == name
                and latest.get("export_sha256") == binding["staged_export_sha256"]
                and latest.get("binary_sha256") == DOPPIO_PINNED_BINARY_SHA256
            )
        except (TheoryError, OSError):
            fresh = False
    if latest is None:
        state = "unchecked"
    elif not fresh:
        state = "stale"
    elif latest.get("verdict") == DoppioVerdict.ACCEPTED.value:
        pinned = (
            latest.get("accepted") is True and latest.get("pinned_match") is True
        )  # An older receipt may hold the yes of another program.
        state = "verified" if pinned else DoppioVerdict.ACCEPTED_BY_ANOTHER.value
    else:
        state = str(latest.get("verdict") or DoppioVerdict.ERROR.value)

    return {
        "state": state,
        "fresh": fresh,
        "verdict": latest.get("verdict") if latest else None,
        "latest_receipt": latest,
        "total_receipts": len(matching),
        "tool": doppio_status(owner),
    }


def handle_doppio(
    project: NotebookProject, owner: Path, action: str, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Dispatch Doppio configuration, readiness, verification, and receipt listing actions."""
    if action == "doppio_status":
        return doppio_status(owner)
    if action == "doppio_configure":
        return configure_doppio(owner, params)
    if action == "doppio_check":
        return run_doppio_check(project, owner, params)
    if action == "doppio_receipts":
        file = params.get("file") if isinstance(params.get("file"), str) else None
        name = params.get("name") if isinstance(params.get("name"), str) else None
        return {
            "service": "chautauqua-doppio",
            "receipts": list_doppio_receipts(project, owner, file=file, name=name),
        }
    raise TheoryError(f"unknown doppio action {action!r}")
