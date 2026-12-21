"""The F2 side-agent detail's playbook section (SYN-6432).

Shows the current ``agent.playbook`` revision, the revision list (number, author,
operation) and a unified diff of two chosen revisions. ←/→ move the newer revision of
the pair, Shift+←/→ the older; the older always stays before the newer. Rows are
``(style, text)`` and never exceed the width they were rendered for.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass

from synth_code.conversation import markdown_text
from synth_code.playbook_history import PlaybookHistory
from synth_code.view import fit_cells

KEYS_HINT = "←→ newer · Shift+←→ older"
_DIFF_CONTEXT_LINES = 3
_DIFF_STYLES = {"+": "status", "-": "error", "@": "muted"}


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    fitted = fit_cells(text, width)
    return fitted if fitted == text else fit_cells(fitted, width - 1) + "…"


@dataclass
class RevisionPair:
    """Indices into the revision list: ``older < newer``, both in range."""

    older: int
    newer: int

    @classmethod
    def latest(cls, count: int) -> RevisionPair | None:
        if count < 2:
            return None
        return cls(count - 2, count - 1)

    def move(self, step: int, *, older: bool, count: int) -> None:
        if older:
            self.older = max(0, min(self.newer - 1, self.older + step))
        else:
            self.newer = max(self.older + 1, min(count - 1, self.newer + step))


class PlaybookView:
    """One agent's playbook history plus the chosen pair of revisions."""

    def __init__(self, history: PlaybookHistory, *, expanded: bool = False) -> None:
        self.history = history
        self.pair = RevisionPair.latest(len(history.revisions))
        self.expanded = expanded

    def toggle(self) -> bool:
        self.expanded = not self.expanded
        return self.expanded

    def pick(self, step: int, *, older: bool) -> None:
        if self.pair is not None:
            self.expanded = True
            self.pair.move(step, older=older, count=len(self.history.revisions))

    def diff(self) -> list[str]:
        if self.pair is None:
            return []
        old = self.history.revisions[self.pair.older]
        new = self.history.revisions[self.pair.newer]
        return [
            line.rstrip("\n")
            for line in difflib.unified_diff(
                old.body.splitlines(),
                new.body.splitlines(),
                f"r{old.revision}",
                f"r{new.revision}",
                n=_DIFF_CONTEXT_LINES,
                lineterm="",
            )
        ]

    def summary_rows(self, width: int) -> list[tuple[str, str]]:
        """Concise collapsed playbook summary for narrow F2 side-agent detail panes."""
        current = self.history.current
        if current is None:
            return [("muted", _fit("Playbook · not seeded yet", width))]
        count = len(self.history.revisions)
        unit = "rev" if count == 1 else "revs"
        header = f"Playbook · r{current.revision} · {count} {unit} · b expand"
        detail = f"  Latest · {current.author} · {current.operation}"
        return [
            ("brand", _fit(header, width)),
            ("muted", _fit(detail, width)),
        ]

    def rows(self, width: int, wrap) -> list[tuple[str, str]]:
        current = self.history.current
        if current is None:
            return [("muted", _fit("Playbook · not seeded yet", width))]
        if not self.expanded:
            return self.summary_rows(width)
        rows = [("brand", _fit(f"Playbook · r{current.revision}", width))]
        rows.extend(("detail", row) for row in markdown_text(current.body, width).splitlines())
        rows.append(("muted", _fit("Revisions", width)))
        pair = self.pair
        for index, revision in enumerate(self.history.revisions):
            mark = "  "
            if pair is not None and index == pair.older:
                mark = "- "
            elif pair is not None and index == pair.newer:
                mark = "+ "
            label = f"{mark}r{revision.revision} · {revision.author} · {revision.operation}"
            rows.append(("status" if mark.strip() else "detail", _fit(label, width)))
        if pair is None:
            return rows
        older = self.history.revisions[pair.older].revision
        newer = self.history.revisions[pair.newer].revision
        rows.append(("muted", _fit(f"Diff r{older} → r{newer} · {KEYS_HINT}", width)))
        diff = self.diff() or ["(no change)"]
        for line in diff:
            style = "muted" if line.startswith(("---", "+++")) else _DIFF_STYLES.get(line[:1], "detail")
            rows += [(style, row) for row in wrap(line, width) or [""]]
        return rows
