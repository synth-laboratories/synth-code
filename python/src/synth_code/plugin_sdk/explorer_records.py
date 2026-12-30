"""Authorization is checked by the source. These adapters only narrow its response."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..local_files import decode
from .assemblies import Layout
from .references import Ref, seal

__all__ = ("Records", "comparison", "schema")

Document = dict[str, Any]
_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}")
_FIELDS = {
    "id",
    "name",
    "attempt",
    "revision",
    "seed",
    "reward",
    "series",
    "status",
    "workspace",
}


def schema() -> Document:
    return {
        "kind": "experiment.v1",
        "id": ["id", "attempt", "revision"],
        "metric": "reward",
        "units": "ratio",
        "direction": "max",
        "states": ["queued", "active", "completed", "failed", "cancelled"],
        "fields": {
            "id": "text",
            "name": "text",
            "attempt": "text",
            "status": "text",
            "seed": "optional_integer",
            "revision": "integer",
            "reward": "optional_number",
            "reason": "optional_text",
            "series": "numbers",
        },
    }


def _integer(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value < 2**32


def _number(value: Any) -> bool:
    return type(value) in (float, int) and abs(value) < 2**53 and math.isfinite(value)


def _name(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid reference segment")
    return value


def _line(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()


def _record(package: str, workspace: str, project: str, row: Document) -> Document:
    if (
        not isinstance(row, dict)
        or row.keys() - {"reason", "cost_usd"} != _FIELDS
        or row["workspace"] != workspace
        or not _integer(row["revision"], 1)
        or not _line(row["name"])
        or row["status"] not in schema()["states"]
        or (row["seed"] is not None and not _integer(row["seed"]))
    ):
        raise ValueError("Record outside the authorized schema or workspace")
    reward = row["reward"]
    series = row["series"]
    reason = row.get("reason")
    if (
        not isinstance(series, list)
        or len(series) > 128
        or not all(_number(v) for v in series)
        or (reason is not None and not _line(reason))
        or (row["status"] == "failed" and reason is None)
        or ((row["status"] == "completed") != (reward is not None))
        or (
            reward is not None
            and (not _number(reward) or not series or reward != series[-1])
        )
    ):
        raise ValueError("Invalid measurement or outcome")
    identity = _name(row["id"])
    attempt = _name(row["attempt"])
    revision = row["revision"]
    values = {key: row[key] for key in _FIELDS - {"workspace", "series"}}
    values.update(
        reason=reason,
        series=list(series),
        metric_id="reward",
        units="ratio",
        direction="max",
    )
    values["ref"] = Ref(
        workspace,
        project,
        package,
        "experiment",
        identity,
        str(revision),
        attempt,
        seal(values),
    ).encode()
    values["link"] = (
        f"synth://workspace/{workspace}/objects/{identity}?revision={revision}"
    )
    return values


@dataclass(frozen=True, slots=True)
class Records:
    rows: tuple[Document, ...]
    selection: tuple[str, ...]
    cursor: str
    revision: int
    pinned: bool

    @classmethod
    def collect(
        cls,
        package: str,
        workspace: str,
        project: str,
        rows: list[Document],
        selection: list[str],
        *,
        revision: int,
        generation: int,
        pinned: bool,
    ) -> Records:
        _name(workspace)
        _name(project)
        if (
            not isinstance(rows, list)
            or len(rows) > 512
            or not isinstance(selection, list)
            or len(selection) > 64
            or type(pinned) is not bool
            or not _integer(revision)
            or not _integer(generation, 1)
        ):
            raise ValueError("Invalid source metadata")
        records = tuple(_record(package, workspace, project, r) for r in rows)
        refs = {row["id"]: row["ref"] for row in records}
        if (
            len(refs) != len(records)
            or any(_name(name) not in refs for name in selection)
            or len(set(selection)) != len(selection)
        ):
            raise ValueError("Duplicate or invisible selection")
        targets = tuple(refs[name] for name in selection)
        cursor = seal(
            [package, workspace, project, generation, revision, pinned, targets]
        )
        return cls(records, targets, cursor, revision, pinned)

    @classmethod
    def replay(cls, layout: Layout, selected: list[str], *, after: int = 0) -> Records:
        assets = dict(layout.resources)
        initial = decode(assets["fixtures/example.json"])
        changes = assets["fixtures/progress.ndjson"].splitlines()
        if (
            set(initial) != {"workspace", "project", "rows"}
            or not _integer(after)
            or after > len(changes)
            or len(changes) > 512
            or initial["project"] != "root"
        ):
            raise ValueError("Invalid fixture or cursor")
        rows = initial["rows"]
        workspace = initial["workspace"]
        cls.collect(
            layout.package,
            workspace,
            "root",
            rows,
            [],
            revision=0,
            generation=1,
            pinned=False,
        )
        by_id = {row["id"]: row for row in rows}
        for line in changes[:after]:
            row = decode(line)
            _record(layout.package, workspace, "root", row)
            prior = by_id.get(row["id"])
            if prior and (
                prior["attempt"] != row["attempt"]
                or prior["seed"] != row["seed"]
                or row["revision"] <= prior["revision"]
            ):
                raise ValueError("Stale or retargeted replay")
            by_id[row["id"]] = row
        return cls.collect(
            layout.package,
            workspace,
            "root",
            list(by_id.values()),
            selected,
            revision=len(rows) + after,
            generation=1,
            pinned=False,
        )

    def focused(self, event: Document | None) -> str | None:
        if event is None:
            return None
        if (
            not isinstance(event, dict)
            or set(event) != {"op", "cursor", "ref"}
            or event["op"] != "focus"
            or event["cursor"] != self.cursor
            or not isinstance(event["ref"], str)
            or len(event["ref"]) > 2048
            or event["ref"] not in self.selection
        ):
            raise ValueError("Focus requires a current selected revision")
        return event["ref"]


def comparison(pair: list[Document]) -> Document:
    if len(pair) != 2 or pair[0]["ref"] == pair[1]["ref"]:
        return {"unavailable": "Select two distinct runs"}
    left, right = pair
    if any(r["status"] != "completed" or r["reward"] is None for r in pair):
        return {"unavailable": "Both runs must have scores"}
    if (
        left["seed"] is None
        or left["seed"] != right["seed"]
        or any(
            (r["metric_id"], r["direction"], r["units"]) != ("reward", "max", "ratio")
            for r in pair
        )
    ):
        return {"unavailable": "Incompatible seed or measurement"}
    a, b = Ref.decode(left["ref"]), Ref.decode(right["ref"])
    if (a.workspace, a.project, a.provider) != (b.workspace, b.project, b.provider):
        raise ValueError("Cannot join unrelated sources")
    return {
        "metric_id": "reward",
        "units": "ratio",
        "direction": "max",
        "runs": [r["id"] for r in pair],
        "values": [r["reward"] for r in pair],
        "difference": str(Decimal(str(right["reward"])) - Decimal(str(left["reward"]))),
        "links": [r["link"] for r in pair],
        "references": [r["ref"] for r in pair],
    }
