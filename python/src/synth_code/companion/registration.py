"""One project-level Codex MCP entry, removable without rewriting the rest of the file."""
from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

from .pairing import lifecycle, named_run
from .storage import Local, digest, exclusive, key, read, replace

SERVER = "synth_advisor"
VERSION = 1


def executable() -> Path:
    path = Path(sys.executable).parent / "synth-code"
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("installed_client_required")
    return path


def _target(local: Local):
    path = local.workspace / ".codex" / "config.toml"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("managed_config_symlink")
    return path


def _parse(raw):
    data = tomllib.loads((raw or b"").decode())
    servers = data.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("invalid_mcp_table")  # noqa: TRY004 - malformed document field
    return servers.get(SERVER)


def _block(local: Local, launcher: Path) -> bytes:
    if not launcher.is_absolute():
        raise ValueError("absolute_launcher_required")
    args = ["--offline", "--workspace", str(local.workspace), "--state", str(local.client.state.resolve()),
            "--run", local.client.run, "side-angel", "serve"]
    quote = lambda obj: json.dumps(obj, ensure_ascii=False)
    return (
        f"\n# synth-code advisor v{VERSION} {key([local.project, local.client.run])[:16]}\n"
        f"[mcp_servers.{SERVER}]\ncommand = {quote(str(launcher))}\n"
        f"args = {quote(args)}\ncwd = {quote(str(local.workspace))}\n"
        "# end synth-code advisor\n"
    ).encode()


def registration(local: Local) -> dict:
    """Check presence and ownership before serving, including after concurrent edits."""
    named_run(local.client)
    current = local.get("codex")
    if current.get("run") != local.client.run:
        raise ValueError("registration_missing")
    data = read(_target(local))
    block = current["block"].encode()
    if not data or data.count(block) != 1 or _parse(data) != _parse(block):
        raise ValueError("registration_changed")
    return current


def preview(local: Local, launcher: Path | None = None) -> dict:
    named_run(local.client)
    if local.get(local.binding_name).get("host") == "manager":
        raise ValueError("codex_session_required")
    target = _target(local)
    before = read(target)
    block = _block(local, launcher or executable())
    existing = local.get("codex")
    installed = False
    if _parse(before) is not None:
        current = registration(local)
        if current["block"].encode() != block:
            raise ValueError("registration_conflict")
        installed = True
    elif existing and (existing.get("block") != block.decode() or existing.get("run") != local.client.run):
        raise ValueError("registration_conflict")
    if not installed and _parse((before or b"") + block) != _parse(block):
        raise ValueError("invalid_registration")
    change = {"path": str(target), "before": digest(before) if before is not None else None,
              "block": block.decode(), "installed": installed}
    return change | {"confirmation": key(change)}


def install(local: Local, confirmation: str, launcher: Path | None = None) -> dict:
    with exclusive(local.root, "config"):
        change = preview(local, launcher)
        memo = local.get("codex")
        if change["installed"]:
            if confirmation not in (change["confirmation"], memo["confirmation"]):
                raise ValueError("config_preview_changed")
            return {"status": "installed", "changed": False}
        if change["confirmation"] != confirmation:
            raise ValueError("config_preview_changed")
        target = _target(local)
        before = read(target)
        if (digest(before) if before is not None else None) != change["before"]:
            raise ValueError("concurrent_edit")
        # Save intent first. A crash on either side of the config replace can be retried.
        with local.edit("codex") as state:
            state.update(run=local.client.run, block=change["block"], confirmation=confirmation,
                         created=before is None, created_directory=not target.parent.exists())
        replace(target, before, (before or b"") + change["block"].encode())
        registration(local)
        return {"status": "installed", "changed": True}


def uninstall(local: Local) -> dict:
    with exclusive(local.root, "config"):
        memo = local.get("codex")
        if memo and memo.get("run") != local.client.run:
            raise ValueError("registration_conflict")
        pairing = local.get(local.binding_name)
        removal = {}
        if pairing and (memo or pairing.get("revoked")):
            receipt = lifecycle(local, "disconnect")
            removal = {"revoked": receipt["status"] == "revoked", "runtime": receipt}
        if not memo:
            return {"status": "absent", **removal}
        target = _target(local)
        before = read(target)
        block = memo["block"].encode()
        if _parse(before) is not None:
            registration(local)
            after = before.replace(block, b"", 1)
            if _parse(after) is not None:
                raise ValueError("registration_conflict")
            replace(target, before, None if not after and memo["created"] else after)
        if _parse(read(target)) is not None:
            raise ValueError("registration_remains")
        if memo.get("created_directory") and target.parent.exists():
            try:
                target.parent.rmdir()
            except OSError:
                pass  # Another entry owns the directory.
        with local.edit("codex") as state:
            state.clear()
        return {"status": "removed", "revoked": False, **removal}
