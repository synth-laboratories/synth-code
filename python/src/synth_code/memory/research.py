"""The research-logs store: investigation logs and experiment records (SYN-6247 §3.2).

    research/<investigation>/log.md     the investigation's log, one dated section per record
    research/experiments/<id>.md        one experiment: hypothesis, conditions, evaluator, run, outcome

Both are ordinary entries of the `research` store, so they carry the same commit, redaction,
ownership and compare-and-swap guarantees.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from .entry import Entry, EntryId
from .paths import MemoryHome, Scope
from .store import ExpectAbsent, WriteReceipt, open_store

__all__ = ["EXPERIMENTS_FOLDER", "RESEARCH_STORE", "Experiment", "append_log", "record_experiment"]

RESEARCH_STORE = "research"
EXPERIMENTS_FOLDER = "experiments"
_LOG_ID = EntryId("log")
_LOG_KIND = "investigation-log"
_EXPERIMENT_KIND = "experiment"


@dataclass(frozen=True, slots=True)
class Experiment:
    id: EntryId
    hypothesis: str
    outcome: str
    conditions: str = ""
    evaluator: str = ""
    run: str = ""
    artifacts: tuple[str, ...] = ()
    investigation: str = ""

    def entry(self) -> Entry:
        sections = [("Hypothesis", self.hypothesis), ("Conditions", self.conditions),
                    ("Evaluator", self.evaluator), ("Run", self.run),
                    ("Artifact revisions", "\n".join(f"- {a}" for a in self.artifacts)),
                    ("Investigation", self.investigation), ("Outcome", self.outcome)]
        body = "\n\n".join(f"## {name}\n\n{text.strip()}" for name, text in sections if text.strip())
        return Entry(self.id, _EXPERIMENT_KIND, self.hypothesis.strip().splitlines()[0], body)


def append_log(
    home: MemoryHome, investigation: str, text: str, *,
    now: datetime | None = None, scope: Scope = Scope.USER,
) -> WriteReceipt:
    """Append one dated section to `research/<investigation>/log.md` (CAS on the read commit)."""
    store = open_store(home, RESEARCH_STORE, owner=RESEARCH_STORE, folder=investigation)
    stamp = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    section = f"## {stamp}\n\n{text.strip()}"
    current = store.get(_LOG_ID, scope=scope)
    if current is None:
        return store.write(Entry(_LOG_ID, _LOG_KIND, f"Investigation {investigation}", section), ExpectAbsent(), scope=scope)
    revised = Entry(_LOG_ID, _LOG_KIND, current.entry.title, f"{current.entry.body}\n\n{section}")
    return store.write(revised, current.expect(), scope=scope)


def record_experiment(home: MemoryHome, experiment: Experiment) -> WriteReceipt:
    store = open_store(home, RESEARCH_STORE, owner=RESEARCH_STORE, folder=EXPERIMENTS_FOLDER)
    return store.write(experiment.entry(), ExpectAbsent())
