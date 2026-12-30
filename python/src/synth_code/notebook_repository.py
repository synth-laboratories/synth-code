"""Offline half of the optional repository transfer.

The Swift client is the only network boundary. This process validates one
owner-selected archive with the normal handoff importer. Private receipts
stay beside retained packages, outside the workspace and agent access.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .limits import LIMITS
from .notebook_handoff import _derive, _inspect, _load
from .notebook_handoff_archive import publish_bytes, read_selected
from .share_check import Audience, Piece, ShareKind, Sharing, look, require

__all__ = ("local",)

_MAX = LIMITS.notebook_repository_max
_HASH = r"[0-9a-f]{64}"
_KEYS = {
    "repository_id": r"repo_[0-9a-f]{32}",
    "release_id": r"rev_[0-9a-f]{32}",
    "package_revision": _HASH,
    "manifest_sha256": _HASH,
    "archive_sha256": _HASH,
}
_LICENSES = {
    "CC0-1.0",
    "CC-BY-4.0",
    "CC-BY-SA-4.0",
    "MIT",
    "Apache-2.0",
    "CC-BY-ND-4.0",
}


def _value(value: object, pattern: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("invalid_repository_identity")
    return value


def _same(left: dict, right: dict, fields: dict) -> None:
    if any(left[k] != right[k] for k in fields):
        raise ValueError("repository_selection_changed")


def _record(owner: Path, name: str, value: dict) -> None:
    content = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    if len(content) > 8192:
        raise ValueError("oversized_repository_record")
    target = owner / f"repository-{name}.json"
    if target.exists():
        if read_selected(target, 8192) != content:
            raise ValueError("repository_record_changed")
        return
    publish_bytes(target, content)


def _pin(value: dict) -> dict:
    return {k: _value(value[k], pattern) for k, pattern in _KEYS.items()}


def _archive(owner: Path, pin: dict) -> Path:
    return owner / f"repository-archive-{pin['archive_sha256']}.zip"


def _remember_transport(owner: Path, pin: dict, content: bytes) -> None:
    # The v0.0.7 importer reserializes ZIPs. Two bytestrings with the same
    # canonical package revision can differ in encoding or manifest layout.
    canonical = owner / f"revision-{pin['package_revision']}.zip"
    if (
        canonical.stat().st_size == len(content)
        and read_selected(canonical, _MAX) == content
    ):
        return
    original = _archive(owner, pin)
    if original.exists():
        if read_selected(original, _MAX) != content:
            raise ValueError("repository_archive_changed")
        return
    publish_bytes(original, content)


def _sharing(project: Path, selected: Path, content: bytes, files: dict[str, bytes]) -> Sharing:
    """The package as its files, so that a refusal names one. The first piece binds the archive itself, whose name is
    where it lies; its packed bytes say nothing about secrets, and the files in it do."""
    if not project.is_absolute():
        raise ValueError("invalid_repository_project")
    digest = hashlib.sha256(content).hexdigest()
    pieces = (Piece(selected.name, f"SHA-256 {digest}\n".encode(), selected),
              *(Piece(name, data) for name, data in sorted(files.items())))
    return Sharing(ShareKind.REPOSITORY, project, Audience.PUBLIC, selected.name, pieces)


def _source(owner: Path, selected: Path, received: bool, params: dict) -> dict:
    # Hold a single bounded read across validation and selection. The original
    # path is never reopened to obtain the bytes after checking them.
    content = read_selected(selected, _MAX)
    with tempfile.TemporaryDirectory(
        prefix="repository-check-", dir=owner
    ) as directory:
        archive = Path(directory) / "revision.zip"
        archive.write_bytes(content)
        manifest, files = _load(owner, archive)
        selection = {
            "archive_sha256": hashlib.sha256(content).hexdigest(),
            "manifest_sha256": hashlib.sha256(files["manifest.json"]).hexdigest(),
            "package_revision": manifest["revision"],
            "total": len(content),
        }
        if manifest["rights"] not in _LICENSES:
            raise ValueError("public_redistribution_not_established")
        if received:
            pin = _pin(params["pin"])
            _same(selection, pin, {k: v for k, v in selection.items() if k != "total"})
            destination = Path(params["destination"])
            if (
                not destination.is_absolute()
                or destination.parent.resolve() != destination.parent
                or not destination.parent.is_dir()
                or destination.is_relative_to(owner)
                or destination.suffix.lower() != ".zip"
            ):
                raise ValueError("invalid_package_destination")
            if destination.exists() or destination.is_symlink():
                raise ValueError("destination_exists")
            release = pin["release_id"]
            info = _inspect(
                owner, archive, retain=True, expected_revision=pin["package_revision"]
            )
            _remember_transport(owner, pin, content)
            _record(owner, f"snapshot-{release}", pin)
            publish_bytes(destination, content)
            return {"pin": pin, "snapshot": info}
        sharing = _sharing(Path(params["project"]), selected, content, files)
        if params.get("expected") is not None:
            _same(selection, params["expected"], selection)
            # The bytes leave this process only for the card that the person said yes to.
            require(sharing, lambda _: _value(params["agreed"], _HASH))
            return {"bytes": base64.b64encode(content).decode("ascii")}
        parent = manifest["parent_revision"]
        upstream = ""
        if parent and params.get("project_id"):
            project = _value(params["project_id"], r"[a-zA-Z0-9_-]{1,128}")
            path = owner / f"repository-parent-{project}.json"
            if path.exists():
                pin = _pin(json.loads(read_selected(path, 8192)))
                if pin["package_revision"] != parent:
                    raise ValueError("repository_parent_changed")
                upstream = pin["release_id"]
        card = look(sharing)
        return {
            "selection": selection,
            "card": {"title": card.title, "text": card.text, "shown": card.shown},
            "parent": parent,
            "upstream": upstream,
            "authors": manifest["authors"],
            "license": manifest["rights"],
        }


def _snapshot(owner: Path, pin: dict, params: dict) -> dict:
    release = pin["release_id"]
    stored = read_selected(owner / f"repository-snapshot-{release}.json", 8192)
    _same(pin, _pin(json.loads(stored)), _KEYS)
    revision = pin["package_revision"]
    original = _archive(owner, pin)
    archive = original if original.exists() else owner / f"revision-{revision}.zip"
    content = read_selected(archive, _MAX)
    if hashlib.sha256(content).hexdigest() != pin["archive_sha256"]:
        raise ValueError("repository_archive_changed")
    with tempfile.TemporaryDirectory(prefix="repository-open-", dir=owner) as directory:
        checked = Path(directory) / "revision.zip"
        checked.write_bytes(content)
        data = _inspect(owner, checked, retain=True, expected_revision=revision)
    digest = next(f["sha256"] for f in data["files"] if f["path"] == "manifest.json")
    if digest != pin["manifest_sha256"]:
        raise ValueError("repository_manifest_changed")
    if "destination" not in params:
        return {"pin": pin, "snapshot": {**data, "retained": True}}
    if data["manifest"]["rights"] == "CC-BY-ND-4.0":
        raise ValueError("derivative_restricted")
    options = {"revision": revision, "destination": params["destination"]}
    if "title" in params:
        options["title"] = params["title"]
    made = _derive(owner, options)
    project = _value(made["project_id"], r"[a-zA-Z0-9_-]{1,128}")
    _record(owner, f"parent-{project}", pin)
    return {**made, "parent": pin}


def _receipt(receipt: dict) -> dict:
    pin = _pin(receipt)
    record = {
        **pin,
        "publisher_id": _value(receipt["publisher_id"], r"pub_[0-9a-f]{32}"),
        "approval": _value(receipt["approval"], _HASH),
        "published_at": _value(receipt["published_at"], r"[0-9TZ:.+-]{16,40}"),
        "link": f"/repository/r/{pin['repository_id']}/v/{pin['release_id']}",
    }
    if record["link"] != receipt["link"]:
        raise ValueError("repository_receipt_changed")
    return record


def local(owner: Path, request: dict) -> dict:
    """Perform one local operation. The desktop selects paths and public IDs."""
    mode = owner.stat()
    if (
        not owner.is_absolute()
        or owner.resolve() != owner
        or not stat.S_ISDIR(mode.st_mode)
        or mode.st_uid != os.getuid()
        or mode.st_mode & 0o077
    ):
        raise ValueError("unsafe_repository_state")
    action = request["action"]
    if action == "selection":
        return _source(owner, Path(request["source"]), False, request)
    if action == "receive":
        temp = _value(request["temporary"], r"repository-[a-zA-Z0-9-]{36}\.zip")
        return _source(owner, owner / temp, True, request)
    if action == "snapshot":
        return _snapshot(owner, _pin(request["pin"]), request)
    if action == "receipt":
        release = _value(request["release_id"], _KEYS["release_id"])
        revision = _value(request["package_revision"], _HASH)
        path = owner / f"repository-receipt-{revision}-{release}.json"
        record = _receipt(json.loads(read_selected(path, 8192)))
        if record["release_id"] != release or record["package_revision"] != revision:
            raise ValueError("repository_receipt_changed")
        return {"receipt": record}
    if action == "record":
        record = _receipt(request["receipt"])
        _record(
            owner,
            f"receipt-{record['package_revision']}-{record['release_id']}",
            record,
        )
        return {"receipt": record}
    raise ValueError("unsupported_repository_action")
