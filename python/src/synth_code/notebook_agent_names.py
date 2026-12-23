"""What a person calls an agent. Stores keep an agent's ID; a page shows this name beside it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TypeAlias

from . import notebook_threads as threads
from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_project import NotebookProject
from .notebook_workspace import CodeFolder

Project: TypeAlias = NotebookProject | CodeFolder
_TITLES = """CREATE TABLE IF NOT EXISTS run_title (
 workspace TEXT NOT NULL, run TEXT NOT NULL, title TEXT NOT NULL, PRIMARY KEY(workspace, run)
)"""

__all__ = ("agent_names", "name_run", "run_agent_id", "run_label", "with_agent_name")


def run_agent_id(workspace: str, run: str) -> str:
    """A coding run's name in the access store. It changes with the workspace as well as the run."""
    encoded = json.dumps([workspace, run], ensure_ascii=False).encode()
    return "run-" + hashlib.sha256(encoded).hexdigest()


def run_label(workspace: str, title: str = "") -> str:
    """The title of the run's session, or its folder while the session has none."""
    return "Coding agent · " + (title or Path(workspace).name or workspace)


def name_run(project: Project, owner: Path, workspace: str, run: str, title: str) -> None:
    """Keeps the title of a run's session, as the owner sees it in the app. It names the run and gives it nothing."""
    line = cut_text(" ".join(title.split()), LIMITS.notebook_connection_name_chars)
    if not line:
        return
    with threads._database(owner, project) as db:
        db.execute(_TITLES)
        db.execute("INSERT OR REPLACE INTO run_title VALUES(?,?,?)", (workspace, run, line))


def agent_names(project: Project, owner: Path) -> dict[str, str]:
    """Agent ID to name, for every run this notebook was ever connected to. Any other agent is called by its ID.

    Runs without a title have the label of their folder, and two runs can have one title. Each of them also has the time it first connected.
    """
    with threads._database(owner, project) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_connection'").fetchone() is None:
            return {}
        rows = db.execute(
            "SELECT workspace,run,MIN(created) AS first FROM run_connection WHERE project=? GROUP BY workspace,run",
            (project.read().project_id,),
        ).fetchall()
        db.execute(_TITLES)
        titles = {(row["workspace"], row["run"]): row["title"] for row in db.execute("SELECT * FROM run_title")}
    alike: dict[str, dict[str, datetime]] = {}
    for row in rows:
        first = datetime.fromtimestamp(row["first"]).astimezone()
        label = run_label(row["workspace"], titles.get((row["workspace"], row["run"]), ""))
        alike.setdefault(label, {})[run_agent_id(row["workspace"], row["run"])] = first
    return {agent: name for label, runs in alike.items() for agent, name in _told_apart(label, runs).items()}


def _told_apart(label: str, runs: dict[str, datetime]) -> dict[str, str]:
    if len(runs) == 1:
        return dict.fromkeys(runs, label)
    day = "" if len({at.date() for at in runs.values()}) == 1 else "%d %b "
    minutes = {agent: at.strftime(day + "%H:%M") for agent, at in runs.items()}
    if len(set(minutes.values())) < len(runs):
        minutes = {agent: at.strftime(day + "%H:%M:%S") for agent, at in runs.items()}
    return {agent: f"{label} · {at}" for agent, at in minutes.items()}


def with_agent_name(project: Project, owner: Path, rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Proposals, reviews or grants with ``agent_name`` beside the ID. What the owner made has none."""
    names = agent_names(project, owner)
    return [
        {**row, "agent_name": None if row["agent_id"] is None else names.get(row["agent_id"], row["agent_id"])}
        for row in rows
    ]
