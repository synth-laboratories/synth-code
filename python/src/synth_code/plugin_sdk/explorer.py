"""Optional evaluation client using public discovery and authorized view requests.

A layout fixes which data can be displayed. The owner of a connection decides
whether the data can be read. No renderer receives a transport or a handle.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from ..local_files import canonical, decode
from . import chart_recipe
from .assemblies import Layout, Ports, read_layout, read_snapshot
from .explorer_records import Records, comparison, schema
from .references import seal

__all__ = ("Explorer", "Session", "load", "load_snapshot", "metrics", "plot")
Document = dict[str, Any]
_PORTS = {
    "source.evaluations_v1": Ports.of(
        {}, {"rows": "experiments.v1", "selected_runs": "experiment_refs.v1"}
    ),
    "source.steps_v1": Ports.of(
        {"rows": "experiments.v1", "selected_runs": "experiment_refs.v1"},
        {"metrics": "metric_points.v1"},
    ),
    "component.records_v1": Ports.of(
        {"rows": "experiments.v1", "selected_runs": "experiment_refs.v1"},
        {"ordered": "experiment_refs.v1"},
    ),
    "component.reward_v1": Ports.of(
        {"metrics": "metric_points.v1"}, {"point": "point_selection.v1"}
    ),
    "component.detail_v1": Ports.of(
        {"rows": "experiments.v1", "selected_runs": "experiment_refs.v1"},
        {"focus": "focus.v1"},
    ),
    "action.compare_v1": Ports.of(
        {"rows": "experiments.v1", "selected_runs": "experiment_refs.v1"},
        {"result": "comparison.v1"},
    ),
    "app.columns_v1": Ports.of({}, {}),
    "panel.stack_v1": Ports.of({}, {}),
}
_CONFIG = {
    "source.evaluations_v1": {
        "binding": "evaluation.v1",
        "metric": "reward",
        "units": "ratio",
        "direction": "max",
        "project": "root",
        "fields": [
            "id",
            "name",
            "status",
            "seed",
            "attempt",
            "revision",
            "series",
            "reward",
            "reason",
        ],
    },
    "source.steps_v1": {
        "basis": "step",
        "sample": "reward",
        "units": "ratio",
        "cost": "cumulative_usd_micros",
        "join": ["run_id", "attempt_id", "revision", "step"],
    },
    "component.records_v1": {
        "columns": ["name", "status", "reward", "seed"],
        "order": "reward_desc_nulls_last",
    },
    "component.detail_v1": {
        "fields": ["status", "reason", "attempt", "seed", "reward"],
        "slot": "inspector.tabs",
        "contract": 1,
        "input": "selected.final_metrics.v1",
        "events": ["focus"],
    },
    "action.compare_v1": {
        "effect": "read",
        "count": 2,
        "metric": "reward",
        "units": "ratio",
        "direction": "max",
    },
}


class Session(Protocol):
    @property
    def review_scope(self) -> str: ...

    @property
    def workspace(self) -> str: ...

    def invoke(
        self, app: str, action: str, data: object = None, *, instance: str = "main"
    ) -> Any: ...


def _check(layout: Layout) -> None:
    assets = dict(layout.resources)
    if set(assets) != {
        "contracts/experiment.schema.json",
        "contracts/metric_point.schema.json",
        "fixtures/example.json",
        "fixtures/progress.ndjson",
        "fixtures/cost_series.json",
    }:
        raise ValueError("Missing or undeclared resource")
    if (
        decode(assets["contracts/experiment.schema.json"]) != schema()
        or decode(assets["contracts/metric_point.schema.json"])
        != chart_recipe.contract()
    ):
        raise ValueError("Incompatible record or measurement schema")
    for item in layout.definitions:
        kind = item.strategy
        if kind == "component.reward_v1":
            chart_recipe.validate(item.parameters())
        elif kind in _CONFIG and canonical(item.parameters()) != canonical(
            _CONFIG[kind]
        ):
            raise ValueError("Invalid data binding or action effect")
    for view in layout.definitions:
        if not view.id.startswith(("app.", "panel.")):
            continue
        plan = [
            layout.resolve(name, public=False).strategy
            for name, _ in layout.wires(view.id)
        ]
        if (
            not plan
            or plan[0] != "source.evaluations_v1"
            or len(set(plan)) != len(plan)
            or (view.id == layout.home and "component.records_v1" not in plan)
        ):
            raise ValueError("Invalid source or duplicate reader")


def load(root: Path) -> Layout:
    layout = read_layout(root, _PORTS)
    _check(layout)
    return layout


def load_snapshot(files: dict[str, bytes]) -> Layout:
    layout = read_snapshot(files, _PORTS)
    _check(layout)
    return layout


def metrics(layout: Layout) -> Document:
    return decode(dict(layout.resources)["fixtures/cost_series.json"])


def plot(layout: Layout, export: str, data: Document) -> Document:
    """Standalone component. The caller supplies every measurement."""
    part = layout.resolve(export)
    if (
        part.strategy != "component.reward_v1"
        or not isinstance(data, dict)
        or set(data) != {"basis", "metric", "units", "cost", "rows"}
        or data["basis"] not in ("step", "sampled")
        or data["metric"] != "reward"
        or data["units"] != "ratio"
        or data["cost"] != "cumulative_usd_micros"
    ):
        raise ValueError("Incompatible chart data")
    return chart_recipe.plot(part.parameters(), data["rows"])


def _pick(inputs: Document) -> list[Document]:
    by_ref = {row["ref"]: row for row in inputs["rows"]}
    try:
        return [by_ref[ref] for ref in inputs["selected_runs"]]
    except KeyError as error:
        raise ValueError("Unavailable selected revision") from error


def _draw(
    strategy: str, config: Document, inputs: Document, focus: str | None
) -> tuple[Document, Document]:
    if strategy == "source.steps_v1":
        return {"metrics": chart_recipe.steps(_pick(inputs))}, {
            "unit": "metric_point.v1"
        }
    if strategy == "component.records_v1":
        ordered = inputs["selected_runs"]
        rows = sorted(
            inputs["rows"],
            key=lambda row: (row["reward"] is None, -(row["reward"] or 0), row["id"]),
        )
        items = [
            {
                **{field: r[field] for field in config["columns"]},
                "id": r["id"],
                "ref": r["ref"],
                "revision": r["revision"],
                "selected": r["ref"] in ordered,
                "focused": r["ref"] == focus,
            }
            for r in rows
        ]
        return {"ordered": ordered}, {"columns": config["columns"], "rows": items}
    if strategy == "component.reward_v1":
        return {}, chart_recipe.plot(config, inputs["metrics"])
    if strategy == "action.compare_v1":
        result = comparison(_pick(inputs))
        return {"result": result}, result
    if strategy == "component.detail_v1":
        rows = [
            {
                **{field: r[field] for field in config["fields"]},
                "id": r["id"],
                "ref": r["ref"],
                "revision": r["revision"],
                "link": r["link"],
                "focused": r["ref"] == focus,
            }
            for r in _pick(inputs)
        ]
        return {}, {
            "rows": rows,
            "actions": [],
            "slot": {k: config[k] for k in ("slot", "input", "contract", "events")},
        }
    raise ValueError("Unknown component")


@dataclass(frozen=True, slots=True)
class Explorer:
    layout: Layout
    location: str = ""
    provider: str | None = None
    installation: str | None = None

    def __post_init__(self) -> None:
        _check(self.layout)
        self.layout.wires(self.location)

    def _render(
        self, records: Records, focus: Document | None, scope: str = "fixture"
    ) -> Document:
        route, inside = self.layout.route(self.location)
        records = replace(
            records, cursor=seal([self.layout.digest, route, scope, records.cursor])
        )
        focused = records.focused(focus)
        ports: Document = {}
        mounted: Document = {}
        for identity, bindings in self.layout.wires(route):
            entry = self.layout.resolve(identity, public=False)
            if entry.strategy == "source.evaluations_v1":
                values = {
                    "rows": records.rows,
                    "selected_runs": list(records.selection),
                }
                view = {"total": len(records.rows)}
            else:
                args = {name: ports[source] for name, source in bindings.items()}
                values, view = _draw(entry.strategy, entry.parameters(), args, focused)
            for name, value in values.items():
                ports[f"{identity}/{name}"] = value
            mounted[identity] = view
        return {
            "package": self.layout.package,
            "digest": self.layout.digest,
            "view": route,
            "inside": inside,
            "selection": list(records.selection),
            "focus": focused,
            "cursor": records.cursor,
            "revision": records.revision,
            "pinned": records.pinned,
            "mounted": mounted,
        }

    def replay(
        self, selected: list[str], *, after: int = 0, focus: Document | None = None
    ) -> Document:
        return self._render(Records.replay(self.layout, selected, after=after), focus)

    def review(self, client: Session, *, instance: str = "main") -> Document:
        from .lineage import identifier

        source = identifier(
            self.layout.package if self.provider is None else self.provider
        )
        meta = client.invoke(source, "discover", instance=instance)
        exports = meta["exports"]
        if (
            meta["id"] != source
            or exports["namespace"] != source
            or type(meta["generation"]) is not int
            or meta["generation"] < 1
            or not {"source.runs", "source.metrics"}.issubset(exports["ids"])
        ):
            raise ValueError("Missing public evaluation sources")
        plan = {
            "scope": client.review_scope,
            "provider_id": source,
            "installation": self.installation,
            "package": self.layout.package,
            "layout": self.layout.digest,
            "view": self.layout.route(self.location)[0],
            "workspace": client.workspace,
            "project": "root",
            "instance": instance,
            "provider": meta["digest"],
            "generation": meta["generation"],
            "read": ["evaluation.v1", "selection", "series"],
            "write": [],
        }
        return {**plan, "approval": seal(plan)}

    def read(
        self,
        client: Session,
        *,
        approval: str,
        instance: str = "main",
        focus: Document | None = None,
    ) -> Document:
        plan = self.review(client, instance=instance)
        if approval != plan["approval"]:
            raise ValueError("Source binding changed")

        def collect() -> Document:
            value = client.invoke(plan["provider_id"], "view", instance=instance)
            if (
                value["workspace"] != plan["workspace"]
                or value["id"] != plan["provider_id"]
                or value["digest"] != plan["provider"]
                or value["generation"] != plan["generation"]
                or value["app"]["source"] != "evaluation.v1"
                or "unavailable" in value
            ):
                raise ValueError("Authorized projection unavailable")
            return value

        view = collect()
        records = Records.collect(
            plan["provider_id"],
            plan["workspace"],
            plan["project"],
            view["rows"],
            view["selection"],
            revision=view["revision"],
            generation=plan["generation"],
            pinned=view["pinned"],
        )
        result = self._render(records, focus, approval)
        if view != collect() or client.review_scope != plan["scope"]:
            raise ValueError("Projection changed while rendering")
        return {**result, "binding": plan}
