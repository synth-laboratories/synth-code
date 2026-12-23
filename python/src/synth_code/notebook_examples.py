"""Explicit, passive copies of the bounded theory and retained Craftax examples."""

from __future__ import annotations

import os
from pathlib import Path

from .notebook_outline import OutlineEditor
from .notebook_project import NotebookProject

__all__ = ("EXAMPLE_FILES", "create")

EXAMPLE_FILES = {
    "notebook_studio": (
        "craftax-r1.json",
        "parameters.json",
        "analysis.py",
        "roam.json",
        "sections/theory.tex",
        "sections/experiment.tex",
        "main.tex",
        "references.bib",
    ),
    "notebook_theory": ("TwoType.lean",),
    "notebook_experiment": ("false-gain.json", "failed.json", "matched.json"),
}


def create(destination: Path, examples: Path) -> NotebookProject:
    # Read the bundled inputs before selecting a new destination. Never copy
    # arbitrary files placed alongside the reviewed examples.
    sources = {}
    for folder, names in EXAMPLE_FILES.items():
        for name in names:
            source = examples / folder / name
            if not source.resolve(strict=True).is_relative_to(examples.resolve(strict=True)):
                raise ValueError("unexpected_example_path")
            sources[name] = source.read_bytes()
    project = NotebookProject.create(destination, "Research examples", new_directory=True)
    for name, content in sources.items():
        target = destination / name
        target.parent.mkdir(mode=0o700, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    editor = OutlineEditor(project)
    today = editor.today()
    editor.append_block(
        today.id, "Where does each claim stop being supported?", author="Research notebook"
    )
    editor.append_block(
        today.id, "Theory · [[Two reports]] and the limits of a deterministic bound."
    )
    editor.append_block(today.id, "Experiment · [[Craftax R1]] and the one world that lost ground.")
    theory = editor.create_page("Two reports")
    claim = editor.append_block(
        theory.id, "Can a lottery outperform every deterministic menu on two equiprobable reports?"
    )
    editor.promote_question(
        theory.id,
        claim.id,
        assumptions=[
            "Two equiprobable reports (1,1) and (0,3).",
            "Individual rationality and incentive compatibility on support.",
        ],
        subquestions=["Does the deterministic bound survive a change in the prior?"],
        author="Research notebook",
    )
    editor.append_block(
        theory.id,
        "Two-report case · The lottery earns 9/4 against a deterministic maximum of 2. Source: TwoType.lean.",
    )
    editor.append_block(
        theory.id, "The general question is open. This case does not prove off-support payment monotonicity."
    )
    empirical = editor.create_page("Craftax R1")
    question = editor.append_block(
        empirical.id, "Does the selected policy improve the held-out score on matched worlds?"
    )
    editor.promote_question(
        empirical.id,
        question.id,
        assumptions=["One fixed seed across 29 paired final-test worlds."],
        contrary_evidence=["One loss and five ties at score precision."],
        change_conditions=["Different seeds or a different selection protocol."],
        author="Research notebook",
    )
    editor.append_block(
        empirical.id, "R1 · Mean paired change +0.05455. Twenty-three gains, one loss, five ties."
    )
    editor.append_block(
        empirical.id,
        "The retained data are in craftax-r1.json. The false-gain and failed files are constructed controls.",
    )
    return project
