"""Bounded local storage for owner settings. The runtime owns run facts."""
from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from ..owner_file import discard_abandoned, discard_unnamed, exclusive, pending, replace, sync
from ..plain_file import canonical, decode, read

if TYPE_CHECKING:
    from ..automation_session import TemperSessionController
    from .kept_lists import KeptLists


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def key(data) -> str:
    return digest(canonical(data))


@dataclass(frozen=True, slots=True)
class AtRest:
    """A session's saved state, read by the owner while no session is attached."""

    state: Path
    run: str
    viewer: None = None


class Local:
    """One per project. An alternate state directory cannot join different projects."""

    def __init__(self, client, workspace: Path):
        self.client = client
        self.workspace = workspace.resolve(strict=True)
        self.project = digest(os.fsencode(self.workspace))
        self.root = client.state / "companion" / self.project
        from .desktop_attachments import DesktopAttachments  # release:side_agents_mcp

        self.binding_name = "pair-" + key(client.run)
        self.desktop_attachments = DesktopAttachments()  # release:side_agents_mcp
        # The session's automations reader, made on first use (automation_rpc.controller_for_local).
        self.temper_controller: TemperSessionController | None = None
        # The model lists of the last frame (kept_lists.kept_lists).
        self.model_lists: KeptLists | None = None

    @property
    def boundary(self) -> str:
        info = self.workspace.stat()
        return key([self.project, info.st_dev, info.st_ino])

    @cached_property
    def runtime_sha256(self) -> str:
        """Pin the installed bytes once per client process, including reconnects."""
        from ..session import expected_runtime_sha256

        return expected_runtime_sha256(self.client.state)

    def overwrite(self, name: str, values: dict) -> None:
        """Keep only VALUES under NAME. What was there is not read, so a damaged file goes too."""
        if not name.replace("-", "").isalnum() or self.root.parent.is_symlink():
            raise ValueError("invalid_local_namespace")
        with exclusive(self.root, name):
            path = self.root / (name + ".json")
            discard_abandoned(path)
            discard_unnamed(self.root)
            with pending(path, canonical(values | {"schema": 1, "project": self.project}), 0o600) as finished:
                os.replace(finished, path)
            sync(self.root)

    def get(self, name: str) -> dict:
        if not name.replace("-", "").isalnum() or self.root.is_symlink() or self.root.parent.is_symlink():
            raise ValueError("invalid_local_namespace")
        raw = read(self.root / (name + ".json"))
        if raw is None:
            return {}
        data = decode(raw)
        if data.get("schema") != 1 or data.get("project") != self.project:
            raise ValueError("incompatible_local_state")
        return data

    @contextmanager
    def edit(self, name: str):
        if not name.replace("-", "").isalnum() or self.root.parent.is_symlink():
            raise ValueError("invalid_local_namespace")
        with exclusive(self.root, name):
            path = self.root / (name + ".json")
            discard_abandoned(path)
            before = read(path)
            data = self.get(name)
            data.update(schema=1, project=self.project)
            yield data
            if data and (data.get("schema") != 1 or data.get("project") != self.project):
                raise ValueError("local_namespace_changed")
            replace(path, before, canonical(data) if data else None)
