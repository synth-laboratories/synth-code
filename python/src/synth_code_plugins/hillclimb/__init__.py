"""Optimizer status, trial ledger, and target-specific evidence lenses."""

from dataclasses import replace

from synth_code.edition import HILLCLIMB_AR_PANELS, HillclimbArPanels
from synth_code.views import (
    Card,
    Metric,
    Metrics,
    Pill,
    Point,
    Scatter,
    Series,
    Table,
    TableRow,
)
from synth_code.views.primitives import render_content

from synth_code_plugins._sdk.pack import Pack, load_pack
from synth_code_plugins._sdk.research_overview import field, heading, observation, overview, series, value
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text
from synth_code_plugins._sdk.release_gate import gate_manifest, refuse_withheld_view

from . import glyph_state, layout, panels, run_sources, watchers
from .ar_run import AR_SCHEMA
from .experiments import EXPERIMENTS_SCHEMA
from .source import follow as follow_canvas

_TRIAL = record(("id", "status"), id=text(95), status=text(64), score=NUMBER)
_CLINICAL = record(
    ("policy",),
    policy=text(64),
    referral=NUMBER,
    context=NUMBER,
)
_SCHEMA = record(
    run=text(128),
    status=text(64),
    target=text(64),
    trials=sequence(_TRIAL),
    completed=COUNT,
    score=NUMBER,
    cost_usd=NUMBER,
    viewport=sequence(text(120), 9),
    clinical_points=sequence(_CLINICAL),
)


_CANVAS = record(
    heldout=NUMBER,
    reserved_usd=NUMBER,
    cap_usd=NUMBER,
    in_doubt_usd=NUMBER,
    cache_hits=COUNT,
    active_rollouts=COUNT,
    rollouts_per_second=NUMBER,
)
_SCHEMA_V2 = dict(_SCHEMA)
_SCHEMA_V2["properties"] = _SCHEMA["properties"] | {
    "campaign": _CANVAS,
    "cost_series": sequence(NUMBER, 64),
    "command_rows": sequence(
        record(("id", "state"), id=text(80), state=text(32), label=text(96)), 16
    ),
    "inventory": sequence(record(("item",), item=text(64), count=COUNT), 16),
}


_OPERATOR_VIEWS = {
    "hillclimb-frontier": (
        "pareto",
        ("Policy", "Score", "Parent"),
        ("policy", "score", "parent"),
    ),
    "hillclimb-lineage": (
        "lineage",
        ("Policy", "Parent", "Reason"),
        ("policy", "parent", "reason"),
    ),
    "hillclimb-pairs": (
        "pair",
        ("Candidate", "Baseline", "Delta", "CI low", "CI high"),
        ("candidate", "baseline", "delta", "ci_low", "ci_high"),
    ),
    "hillclimb-project": (
        "experiment",
        ("Experiment", "State", "Critic", "Consult"),
        ("id", "status", "critic", "consult"),
    ),
    "hillclimb-reports": (
        "report",
        ("Report", "Summary", "State", "Reply action"),
        ("id", "summary", "status", "reply_action"),
    ),
    "hillclimb-meters": (
        "meter",
        ("Meter", "Unit", "Used", "Source", "Reset", "Budget", "Forecast"),
        ("id", "unit", "value", "source", "reset_at", "budget", "forecast"),
    ),
    "hillclimb-providers": (
        "provider",
        ("Provider", "Role", "State"),
        ("id", "role", "status"),
    ),
}


_RECORDED_OPERATOR_VIEWS = {
    "hillclimb-project": (
        "project",
        ("Project", "State"),
        ("name", "status"),
    ),
    "hillclimb-reports": (
        "report",
        ("Project", "Summary", "State", "Reply action"),
        ("project", "summary", "status", "reply_action"),
    ),
    "hillclimb-providers": (
        "provider",
        ("Project", "Provider", "Role"),
        ("project", "id", "role"),
    ),
}


def follow(source, endpoint):
    if source.spec.id == "hillclimb-ar-watchers":
        watchers.follow(source, endpoint)
    elif source.spec.id in run_sources.SOURCES:
        run_sources.follow(source, endpoint)
    elif source.spec.id in {"hillclimb-glyph", "hillclimb-operator"}:
        glyph_state.follow(source, endpoint)
    else:
        follow_canvas(source, endpoint)


def _recorded_meters(data):
    rows = []
    for decision in data.get("limit_decision", ()):
        action = "Paused" if decision["action"] == "pause" else "Stopped"
        meter = decision.get("meter")
        label = f"{action} at limit · {meter or 'Meter unavailable'}"
        rows.append(TableRow((label,), decision["event_id"]))
        if meter:
            observed = decision.get("observed")
            budget = decision.get("budget")
            reading = "—" if observed is None else str(observed)
            cap = "—" if budget is None else str(budget)
            rows.append(TableRow((f"{reading} / {cap} {decision['unit']} · {decision['source']}",)))
        rows.append(TableRow((f"Receipt {decision['event_id']}",)))
        rows.append(TableRow((f"{decision['project']} · {decision['scope']}",)))
        if reset := decision.get("reset_at"):
            rows.append(TableRow((f"Reset {reset}",)))
        for report in data.get("report", ()):
            if report.get("limit_event_id") != decision["event_id"]:
                continue
            pending = report["status"] == "decision pending"
            reply = report.get("reply_action")
            state = "Review pending" if pending else "Reply recorded" if reply else "Review reported"
            rows.append(TableRow((state,), report["event_id"]))
            if summary := report.get("summary"):
                rows.append(TableRow((summary,)))
            if reply:
                rows.append(TableRow((reply,)))
            rows.append(TableRow((f"Report {report['event_id']}",)))
            for event in report.get("reply_event_ids", ()):
                rows.append(TableRow((f"Reply {event}",)))
    for meter in data.get("meter", ()):
        rows.append(TableRow((f"{meter['project']} · {meter['id']}",)))
        used, budget = (meter[key] if meter[key] is not None else "—" for key in ("value", "budget"))
        rows.append(TableRow((f"{used} / {budget} {meter['unit']} · {meter['source']}",)))
        period = meter.get("period")
        reset = meter.get("reset_at")
        if period or reset:
            scope = " · ".join(part for part in (period, f"Reset {reset}" if reset else None) if part)
            rows.append(TableRow((scope,)))
        if forecast := meter.get("forecast_text"):
            rows.append(TableRow((forecast,)))
    return Table(("Meter",), tuple(rows))



def _canvas_layout(data, ctx):
    yield heading(f"◇ Hillclimb  ·  {data.get('target', data.get('run', 'Campaign'))}")
    campaign = data.get("campaign", {})
    yield field("Dev", f"{value(data.get('score'))}   Held out  {value(data.get('heldout', campaign.get('heldout')))}")
    yield field("Spend USD", f"{value(data.get('cost_usd'))}   Cap  {value(campaign.get('cap_usd'))}")
    yield from series("Cumulative spend · USD", data.get("cost_series", ()), ctx)
    yield heading("Score    Candidate state · ID")
    for trial in data.get("trials", ()):
        yield observation(trial, f"{value(trial.get('score')):>6}   {trial['status']} · {trial['id']}", ctx.selected_key)
    for metric in present("hillclimb-canvas", data, {}, ctx.selected_key).items:
        if metric.label not in {"Dev", "Held out", "Spent", "Cap"}:
            yield field(metric.label, value(metric.value) + (f" {metric.unit}" if metric.unit else ""))



def present(view, fact, frame, selected):
    data = fact | frame
    if view == "hillclimb-temper-watchers":
        return watchers.present(data, selected)
    if view in panels.VIEWS:
        return panels.present(view, data, selected)
    if view == "hillclimb-meters" and "project" in data:
        return _recorded_meters(data)
    if view in _OPERATOR_VIEWS:
        views = _RECORDED_OPERATOR_VIEWS if "project" in data else _OPERATOR_VIEWS
        field, headers, columns = views.get(view, _OPERATOR_VIEWS[view])
        return Table(
            headers,
            tuple(
                TableRow(tuple(row.get(column) for column in columns))
                for row in data.get(field, ())
            ),
        )
    if view in {"hillclimb-pill", "hillclimb-glyph-pill"}:
        label = data.get("run", "Hillclimb")
        if "total" in data:
            target = data.get("target", "?")
            done, total = data.get("completed"), data.get("total")
            label = f"Hillclimb {target} · {done if done is not None else '?'}/{total if total is not None else '?'}"
        return Pill(label, data.get("status", "Unknown"))
    if view in {"hillclimb-canvas", "hillclimb-glyph-canvas"}:
        campaign = data.get("campaign", {})
        return Metrics(
            (
                Metric("Dev", data.get("score")),
                Metric("Held out", data.get("heldout", campaign.get("heldout"))),
                Metric("CI low", data.get("ci_low")),
                Metric("CI high", data.get("ci_high")),
                Metric("Spent", data.get("cost_usd"), "USD"),
                Metric("Reserved", campaign.get("reserved_usd"), "USD"),
                Metric("In doubt", campaign.get("in_doubt_usd"), "USD"),
                Metric("Cap", campaign.get("cap_usd"), "USD"),
                Metric("Rollouts", data.get("completed")),
                Metric("Rollouts/s", campaign.get("rollouts_per_second")),
                Metric("Active rollouts", campaign.get("active_rollouts")),
                Metric("Cache hits", campaign.get("cache_hits")),
            )
        )
    if view == "hillclimb-spend":
        return Series("Spent USD", tuple(data.get("cost_series", ())))
    if view == "hillclimb-commands":
        return Table(
            ("Operation", "Command", "State"),
            tuple(
                TableRow((row["id"], row.get("label"), row["state"]), row["id"])
                for row in data.get("command_rows", ())
            ),
        )
    if view == "hillclimb-inventory":
        return Table(
            ("Item", "Count"),
            tuple(
                TableRow((row["item"], row.get("count")), row["item"])
                for row in data.get("inventory", ())
            ),
        )
    if view == "hillclimb-craftax":
        return Card("Craftax viewport", tuple(data.get("viewport", ())))
    if view == "hillclimb-healthbench":
        return Scatter(
            "Referral × context seeking",
            tuple(
                Point(row.get("referral"), row.get("context"))
                for row in data.get("clinical_points", ())
            ),
        )
    return Table(
        ("Candidate", "State", "Score"),
        tuple(
            TableRow((trial["id"], trial["status"], trial.get("score")), trial["id"])
            for trial in data.get("trials", ())
        ),
    )


_canvas_overview = overview("hillclimb-canvas", present, _canvas_layout)


def responsive(view, fact, frame, context):
    """Lay the v0.0.3 tables out per width tier and render the native canvas overview."""
    if view == "hillclimb-canvas":
        return tuple(_canvas_overview(view, fact, frame, context))
    widget = present(view, fact, frame, context.selected_key)
    if view in layout.COLUMNS and isinstance(widget, Table):
        return layout.fitted_table(view, widget, context)
    if view in panels.VIEWS and isinstance(widget, Card):
        return layout.wrapped_card(widget, context)
    return render_content(widget, context)


_SCHEMAS = {
    "trial-key": text(95),
    "hillclimb-state": _SCHEMA,
    "hillclimb-state-v2": _SCHEMA_V2,
    "hillclimb-glyph-state": glyph_state.STATE_SCHEMA,
    "hillclimb-operator-state": glyph_state.OPERATOR_SCHEMA,
    "hillclimb-experiments-state": run_sources.with_cursor(EXPERIMENTS_SCHEMA),
    "hillclimb-ar-state": run_sources.with_cursor(AR_SCHEMA),
    "hillclimb-ar-watchers-state": watchers.WATCHERS_SCHEMA,
}

_RUN = record(("run_id",), run_id=text(36))
_ACTION_INPUTS = {
    "launch": record(
        ("algorithm", "request", "request_sha256", "cost_usd_max"),
        algorithm={"enum": ["gepa", "ar-single", "ar-swarm"]},
        request=text(512),
        request_sha256=text(64),
        cost_usd_max=text(16),
    ),
    "follow": _RUN,
    "results": _RUN,
    "pause": _RUN,
    "resume": _RUN,
    "cancel": _RUN,
    "reply": record(("run_id", "text"), run_id=text(36), text=text(4096)),
}


def build_pack(ar_panels: HillclimbArPanels = HILLCLIMB_AR_PANELS) -> Pack:
    """The Hillclimb pack. With ``ar_panels`` off (v0.0.3) the AR panel, its views, its
    sources and their schemas are withheld, and presenting one of its views is refused."""
    pack = load_pack(
        __name__,
        _SCHEMAS,
        present,
        follow,
        tiling="hillclimb-dashboard",
        launch_receipts=True,
        responsive=responsive,
    )
    surface = gate_manifest(pack.manifest, ar_panels)
    withheld = surface.withheld_views

    def gated_present(view, fact, frame, selected):
        if view in withheld:
            raise refuse_withheld_view(pack.manifest.id, view)
        return present(view, fact, frame, selected)

    def gated_responsive(view, fact, frame, context):
        if view in withheld:
            raise refuse_withheld_view(pack.manifest.id, view)
        return responsive(view, fact, frame, context)

    return replace(
        pack,
        manifest=surface.manifest,
        present=gated_present if withheld else present,
        responsive=gated_responsive if withheld else responsive,
        schemas={
            ref: schema
            for ref, schema in pack.schemas.items()
            if ref not in surface.withheld_schema_refs
        }
        | {
            f"hillclimb-{verb}-{direction}": schema
            for verb, inputs in _ACTION_INPUTS.items()
            for direction, schema in (("input", inputs), ("output", {"type": "object"}))
        },
    )


PACK = build_pack()
