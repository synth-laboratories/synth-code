"""Finite, credential-free projection shared by the studio and snapshot CLI."""

import json
from fractions import Fraction

from .backend.synth_econ_project import EconError, Project
from .backend.synth_econ_witness import QueueWitness, rational


def value_at(points, clock):
    left, first = map(Fraction, points[0])
    for pair in points[1:]:
        right, last = map(Fraction, pair)
        if clock <= right:
            return first + (last - first) * (clock - left) / (right - left)
        left, first = right, last
    return first


def selection(witness, index, time):
    if type(index) is not int or not 0 <= index < len(witness.edges):
        raise EconError("Unknown queue edge")
    edge = witness.edges[index]
    maximum = max(case.completion for case in witness.cases)
    if time is not None and (type(time) not in (float, int) or not 0 <= time <= float(maximum)):
        raise EconError("Clock outside witness")
    clock = maximum if time is None else min(maximum, Fraction(str(time)))
    cases = []
    for row, case in zip(witness.arrivals(), witness.cases, strict=True):
        points = witness.queue_series(case, edge)
        queued = value_at(points, clock)
        cases.append(
            {
                "arrived": float(value_at(row["points"], clock)),
                "queued": float(queued),
                "wait": float(queued / edge.capacity),
                "history": [float(value_at(points, maximum * i / 40)) for i in range(41)],
            }
        )
    return {
        "clock": float(clock),
        "edge": edge.key,
        "capacity": float(edge.capacity),
        "delay": float(edge.delay),
        "mass": float(witness.mass),
        "edges": len(witness.edges),
        "cases": cases,
    }


def snapshot(project: Project, *, index=None, time=None, revision=None) -> dict:
    state = project.read()
    if revision is not None and state["revision"] != revision:
        raise EconError("Project revision changed. Reload the reader.")
    snapshot = project.status(state)
    series = []
    if "figure" in state["artifacts"] and "witness" not in state["artifacts"]:
        from .figures import projection

        spec = json.loads(project.content(state["artifacts"]["figure"]["sha256"]))
        return snapshot | projection(spec)
    if "witness" in state["artifacts"]:
        witness = QueueWitness.parse(
            json.loads(project.content(state["artifacts"]["witness"]["sha256"]))
        )
        if index is None:
            index = next((i for i, e in enumerate(witness.edges) if e.head == witness.sink), 0)
        snapshot["cursor"] = selection(witness, index, time)
        series = [
            {
                "label": item["label"],
                "points": [
                    {"x": float(rational(x)), "y": float(rational(y))} for x, y in item["points"]
                ],
            }
            for item in witness.arrivals()
        ]
    return snapshot | {"series": series}
