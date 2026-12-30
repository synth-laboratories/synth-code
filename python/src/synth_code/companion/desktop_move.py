"""Move settled Core dialogue through the owner's local pipe, with independent journals.

The preview names the two runs, the destination directory and the exact snapshot. Only the
confirmation can start a runtime. No tool gets this action or a path to a transcript file.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .. import installer, run_reach, session
from ..client import Client, Rejected, bound_workspace
from ..limits import LIMITS
from ..off_limits import OffLimits
from ..project_rules import Label
from .recorded_threads import CONVERSATION_RUN, conversations_root
from .storage import Local, canonical, digest, key


def _directory(folder: Path) -> tuple[int, int]:
    if (not folder.is_absolute() or folder == Path("/") or not folder.is_dir()
            or folder.resolve(strict=True) != folder):
        raise ValueError("move_project_required")
    info = folder.stat()
    return info.st_dev, info.st_ino


def _endpoints(local: Local, target: Path) -> dict:
    private = conversations_root().resolve()
    source, client = local.workspace, local.client
    here, there = _directory(source), _directory(target)
    if (client.viewer is not None or bound_workspace(client) != source or client.state != session.state_for(source)
            or here == there or target.is_relative_to(private) or session.state_for(target) == client.state
            or (source.is_relative_to(private) and not (source == private / client.run and CONVERSATION_RUN.fullmatch(client.run)))):
        raise ValueError("move_project_required")
    closed = OffLimits.here(target)
    if closed.holding(target) or closed.holding(source):
        raise ValueError("move_project_closed")
    return {"from": here, "to": there}


def _snapshot(local: Local) -> dict:
    client = local.client
    data = client.send("project_history")
    if data["source"] != client.run or data["workspace"] != str(local.workspace) or data["version"] != 1:
        raise ValueError("move_history_changed")
    held = run_reach.projects_read(run_reach.state_folder(), local.workspace, client.run)
    return {**data, "projects": sorted(held.union(data["projects"]))}


def _stage(child: Client, content: bytes) -> list[str]:
    """Upload lossless pages. Each request contains a complete UTF-8 string, with no inserted separators."""
    pages = []
    start = 0
    while start < len(content):
        end = min(start + LIMITS.paste_blob_bytes_max, len(content))
        while end < len(content) and content[end] & 0xC0 == 0x80:
            end -= 1
        if end <= start:
            raise ValueError("move_upload_failed")
        page = content[start:end]
        blob = child.send("put_input_blob", text=page.decode())
        if blob.get("type") != "blob" or blob.get("bytes") != len(page) or blob.get("sha256") != digest(page):
            raise ValueError("move_upload_failed")
        pages.append(blob["sha256"])
        start = end
    return pages


def _verify(child: Client, target: Path, data: dict, checksum: str, receipt: dict) -> None:
    expected = {
        "source": data["source"], "through": data["through"], "run": child.run,
        "transfer": {"workspace": data["workspace"], "sha256": checksum},
        "exchanges": len(data["lines"]) // 2, "unfinished": 0,
    }
    if receipt != expected or bound_workspace(child) != target:
        raise ValueError("move_receipt_changed")
    copy = child.send("project_history")
    held = frozenset([data["workspace"], *data["projects"]])
    if (copy["source"] != child.run or copy["workspace"] != str(target) or not held.issubset(copy["projects"])
            or Label[copy["label"].upper()] < Label[data["label"].upper()]
            or any(copy[field] != data[field] for field in ("version", "lines", "goal", "provider", "model", "effort"))):
        raise ValueError("move_receipt_changed")
    run_reach.receive(run_reach.state_folder(), target, child.run, held)


def _copy(local: Local, target: Path, pins: dict, into: str, data: dict, content: bytes) -> bool:
    checksum = digest(content)
    with installer.command_guard(), Client(session.state_for(target), into) as child:
        session.connect_runtime(child, target)
        if bound_workspace(child) != target or _endpoints(local, target) != pins:
            raise ValueError("move_history_changed")
        child.send("start")
        # A retry after a lost response reads the previous receipt. Never upload into a configured run.
        pages = [] if child.send("snapshot")["profile"] is not None else _stage(child, content)
        if _endpoints(local, target) != pins or _snapshot(local) != data:
            raise ValueError("move_history_changed")
        receipt = child.send("project_continue", sha256=checksum, pages=pages)
        _verify(child, target, data, checksum, receipt)
    try:
        return _endpoints(local, target) == pins and _snapshot(local) == data
    except (OSError, Rejected, ValueError):
        return False  # The destination was verified. Leave both visible.


def move(local: Local, args: Mapping[str, object], *, preview: bool) -> dict:
    """The caller has verified the owner's epoch and unbound session. A preview exposes counts only."""
    expected = {"epoch", "into", "target"}
    if not preview:
        expected.add("confirmation")
    into, path = args.get("into"), args.get("target")
    if (set(args) != expected or not isinstance(into, str) or not CONVERSATION_RUN.fullmatch(into)
            or into == local.client.run or not isinstance(path, str) or str(Path(path)) != path):
        raise ValueError("invalid_arguments")
    target = Path(path)
    pins = _endpoints(local, target)
    data = _snapshot(local)
    content = canonical(data)
    info = {"source": local.client.run, "into": into, "target": path, "exchanges": len(data["lines"]) // 2}
    token = key({**info, **pins, "epoch": args["epoch"], "sha256": digest(content)})
    if preview:
        return {**info, "confirmation": token}
    if args["confirmation"] != token:
        raise ValueError("move_history_changed")
    unchanged = _copy(local, target, pins, into, data, content)
    return {**info, "archive_source": unchanged}
