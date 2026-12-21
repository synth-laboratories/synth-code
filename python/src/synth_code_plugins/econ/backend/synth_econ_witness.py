"""Exact finite-batch queue witness and portable visualization projections."""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction as Q

from .synth_econ_project import EconError

__all__ = ["QueueWitness", "rational"]

_RATIONAL = re.compile(r"-?[0-9]{1,12}(?:/[1-9][0-9]{0,11})?")
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_'-]{0,23}")


def rational(value: str) -> Q:
    if type(value) is not str or not _RATIONAL.fullmatch(value):
        raise EconError("Expected an exact rational string")
    return Q(value)


def _record(value: object, keys: set[str]) -> dict:
    if type(value) is not dict or value.keys() != keys:
        raise EconError(f"Expected exact keys {sorted(keys)}")
    return value


def _sequence(value: object, maximum: int) -> list:
    if type(value) is not list or not 0 < len(value) <= maximum:
        raise EconError(f"Expected a list with up to {maximum} entries")
    return value


def _id(value: str) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise EconError("Invalid witness identifier")
    return value


@dataclass(frozen=True, slots=True)
class Edge:
    key: str
    tail: str
    head: str
    capacity: Q
    delay: Q


@dataclass(frozen=True, slots=True)
class Batch:
    ends: dict[str, Q]
    routing: tuple[tuple[Q, tuple[str, ...]], ...]


@dataclass(frozen=True, slots=True)
class Case:
    rate: Q
    completion: Q
    batches: tuple[Batch, ...]


@dataclass(frozen=True, slots=True)
class QueueWitness:
    nodes: tuple[str, ...]
    source: str
    sink: str
    edges: tuple[Edge, ...]
    mass: Q
    cases: tuple[Case, ...]

    @classmethod
    def parse(cls, obj: object) -> QueueWitness:
        item = _record(obj, {"schema", "nodes", "source", "sink", "edges", "mass", "cases"})
        if item["schema"] != "synth.econ.queue-witness.v1":
            raise EconError("Unsupported queue witness schema")
        nodes = tuple(map(_id, _sequence(item["nodes"], 20)))
        if len(nodes) != len(set(nodes)):
            raise EconError("Duplicate witness nodes")
        edges = []
        for raw in _sequence(item["edges"], 32):
            edge = _record(raw, {"id", "tail", "head", "capacity", "delay"})
            edges.append(
                Edge(
                    _id(edge["id"]),
                    _id(edge["tail"]),
                    _id(edge["head"]),
                    rational(edge["capacity"]),
                    rational(edge["delay"]),
                )
            )
        source, sink = _id(item["source"]), _id(item["sink"])
        if source == sink or source not in nodes or sink not in nodes:
            raise EconError("Invalid source and sink")
        if len({edge.key for edge in edges}) != len(edges) or any(
            edge.tail not in nodes or edge.head not in nodes or edge.capacity <= 0 or edge.delay < 0
            for edge in edges
        ):
            raise EconError("Invalid or duplicate edges")
        cases = []
        for raw in _sequence(item["cases"], 4):
            case = _record(raw, {"rate", "completion", "batches"})
            batches = []
            for entry in _sequence(case["batches"], 32):
                batch = _record(entry, {"ends", "routes"})
                endpoints = _record(batch["ends"], set(nodes))
                routes = []
                for route in _sequence(batch["routes"], 32):
                    route = _record(route, {"mass", "path"})
                    routes.append(
                        (rational(route["mass"]), tuple(map(_id, _sequence(route["path"], 32))))
                    )
                batches.append(Batch({v: rational(endpoints[v]) for v in nodes}, tuple(routes)))
            cases.append(Case(rational(case["rate"]), rational(case["completion"]), tuple(batches)))
        witness = cls(nodes, source, sink, tuple(edges), rational(item["mass"]), tuple(cases))
        witness.validate()
        return witness

    def validate(self) -> None:
        if self.mass <= 0 or len({case.rate for case in self.cases}) != len(self.cases):
            raise EconError("Nonpositive mass or duplicate case rate")
        edges = {edge.key: edge for edge in self.edges}
        for case in self.cases:
            if case.rate <= 0:
                raise EconError("Nonpositive injection rate")
            low = dict.fromkeys(self.nodes, Q(0))
            total = Q(0)
            for batch in case.batches:
                high = batch.ends
                if any(high[node] <= low[node] for node in self.nodes):
                    raise EconError("Batch clocks must increase at each vertex")
                loads = dict.fromkeys(edges, Q(0))
                amount = Q(0)
                for mass, path in batch.routing:
                    last, visited = self.source, {self.source}
                    for key in path:
                        edge = edges.get(key)
                        if edge is None or edge.tail != last or edge.head in visited:
                            raise EconError("Invalid simple path")
                        last = edge.head
                        visited.add(last)
                        loads[key] += mass
                    if last != self.sink or mass <= 0:
                        raise EconError("A route must ship positive mass to the sink")
                    amount += mass
                if (high[self.source] - low[self.source]) * case.rate != amount:
                    raise EconError("Batch violates the constant source rate")
                for key, edge in edges.items():
                    a = low[edge.head] - low[edge.tail] - edge.delay
                    b = high[edge.head] - high[edge.tail] - edge.delay
                    load = loads[key]
                    service = edge.capacity * (high[edge.head] - low[edge.head])
                    if max(a, b) <= 0 and min(a, b) < 0:
                        valid = load == 0
                    elif min(a, b) >= 0 and max(a, b) > 0:
                        valid = load == service
                    else:
                        valid = a == b == 0 and load <= service
                    if not valid:
                        raise EconError(f"Queue condition fails on {key} at rate {case.rate}")
                total += amount
                low = high
            if total != self.mass or low[self.sink] != case.completion:
                raise EconError("Case mass or completion disagrees with the schedule")

    def arrivals(self) -> list[dict]:
        series = []
        for case in self.cases:
            mass = Q(0)
            points = [["0", "0"]]
            for batch in case.batches:
                mass += sum(weight for weight, _path in batch.routing)
                points.append([str(batch.ends[self.sink]), str(mass)])
            series.append({"label": f"Rate {case.rate}", "points": points})
        return series

    def queue_series(self, case: Case, edge: Edge) -> list[list[str]]:
        chunks = []
        low = dict.fromkeys(self.nodes, Q(0))
        for batch in case.batches:
            high = batch.ends
            mass = sum(weight for weight, path in batch.routing if edge.key in path)
            if mass:
                chunks.append(
                    (
                        low[edge.tail],
                        high[edge.tail],
                        low[edge.head] - edge.delay,
                        high[edge.head] - edge.delay,
                        mass,
                    )
                )
            low = high
        times = {
            time
            for start, end, done_start, done_end, _mass in chunks
            for time in (start, end, done_start, done_end)
        }
        return [
            [
                str(time),
                str(
                    sum(
                        mass * (_ramp(start, end, time) - _ramp(done_start, done_end, time))
                        for start, end, done_start, done_end, mass in chunks
                    )
                ),
            ]
            for time in sorted({Q(0), case.completion, *times})
        ]


def _ramp(start: Q, end: Q, time: Q) -> Q:
    return max(Q(0), min(Q(1), (time - start) / (end - start)))
