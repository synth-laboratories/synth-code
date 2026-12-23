"""Owner readback of digest-bound native compute plans."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping

from .limits import LIMITS

__all__ = ["ResourcePlanError", "read_plan", "render_plan"]

_ACTIONS = {
    "hillclimb_launch": ("hillclimb", "launch"),
    "workspace_evaluate": ("workspace", "evaluate"),
}
_MAX_EFFECT_TRANSITIONS = LIMITS.resource_plan_history_transitions_max
_STALE_REFUSALS = frozenset({"hillclimb_request_changed", "glyph_request_changed"})
_CAP = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,6})?")
_HEX = re.compile(r"[0-9a-f]{64}")


class ResourcePlanError(ValueError):
    """An effect is outside the compute-plan contract or its receipts disagree."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(detail)


def _launch_cap(content: str) -> str | None:
    """Read the maximum exposure already written into the native approval body."""
    try:
        body = json.loads(content)
    except json.JSONDecodeError:
        return None
    args = body.get("arguments") if isinstance(body, dict) else None
    cap = args.get("cost_usd_max") if isinstance(args, dict) else None
    return cap if isinstance(cap, str) and _CAP.fullmatch(cap) else None


def _effect_events(client, effect: str, cursor: int):
    for _ in range(_MAX_EFFECT_TRANSITIONS):
        event = client.event(cursor)
        body = event["payload"]
        if body.get("effect") != effect or not event["kind"].startswith("effect."):
            raise ResourcePlanError(
                "resource_plan_receipt_conflict", "Effect cursor crossed its identity"
            )
        yield event
        if event["kind"] == "effect.proposed":
            return
        previous = body.get("previous_effect_seq")
        if type(previous) is not int or not 0 < previous < cursor:
            raise ResourcePlanError(
                "resource_plan_receipt_conflict", "Effect history does not advance"
            )
        cursor = previous
    raise ResourcePlanError(
        "resource_plan_history_limit", "Effect history exceeds its read limit"
    )


def _read_effect(client, effect: str) -> dict:
    preview = client.send("preview", effect=effect)
    action = preview.get("action")
    if preview.get("effect") != effect or action not in _ACTIONS:
        raise ResourcePlanError(
            "resource_plan_unsupported", "Effect is outside the supported compute plans"
        )
    body = json.loads(preview["content"])
    if (body.get("pack"), body.get("verb")) != _ACTIONS[action]:
        raise ResourcePlanError(
            "resource_plan_receipt_conflict", "Effect payload disagrees with its action"
        )
    args = body["arguments"]
    digest = preview["digest"]
    cursor = preview.get("cursor")
    if (
        not isinstance(digest, str)
        or not _HEX.fullmatch(digest)
        or type(cursor) is not int
    ):
        raise ResourcePlanError(
            "resource_plan_receipt_conflict", "Effect lacks its digest or cursor"
        )

    history = tuple(_effect_events(client, effect, cursor))
    latest, proposed = history[0], history[-1]
    if (
        proposed["payload"].get("digest") != digest
        or proposed["payload"].get("action") != action
    ):
        raise ResourcePlanError(
            "resource_plan_receipt_conflict", "Proposal does not match the preview"
        )
    decision = next(
        (
            event
            for event in history
            if event["kind"] in ("effect.approved", "effect.denied", "effect.deferred", "effect.superseded")
        ),
        None,
    )
    if decision is not None and decision["payload"].get("digest") not in (None, digest):
        raise ResourcePlanError(
            "resource_plan_receipt_conflict",
            "Decision digest does not match the proposal",
        )
    delivery = latest["payload"]
    refusal = delivery.get("refusal")
    code = refusal.get("code") if isinstance(refusal, Mapping) else None
    phase = preview["phase"]
    cancelled = bool(decision and decision["payload"].get("cancelled_by"))
    status = {
        "proposed": "approval_required",
        "approved": "approved",
        "claimed": "awaiting_dispatch",
        "dispatching": "dispatching",
        "succeeded": "delivered",
        "in_doubt": "delivery_in_doubt",
        "refused": "stale_plan" if code in _STALE_REFUSALS else "delivery_refused",
        "denied": "cancelled" if cancelled else "denied",
        "superseded": "replaced",
    }.get(phase)
    if status is None:
        raise ResourcePlanError(
            "resource_plan_phase_unavailable", "Unknown compute effect phase"
        )
    decision_payload = decision["payload"] if decision else {}
    if action == "hillclimb_launch":
        cap = _launch_cap(preview["content"])
        target = args.get("request")
        revision = args.get("request_sha256")
        shape = args.get("algorithm")
        side_effects = [
            "Launch the approved Hillclimb request",
            "Provider spend up to the approved maximum",
        ]
    else:
        summary = body.get("summary") or {}
        cap = "0" if summary.get("spend") == {"kind": "none"} else None
        target = summary.get("policy")
        revision = args.get("policy_sha256")
        shape = summary.get("sandbox")
        side_effects = ["Evaluate the pinned workspace policy on the training split"]

    return {
        "run": client.run,
        "action": action,
        "scope": body.get("scope"),
        "effect": effect,
        "status": status,
        "delivery_phase": phase,
        "proposal_event": proposed["seq"],
        "latest_effect_event": latest["seq"],
        "decision_event": decision["seq"] if decision else None,
        "decision_actor": decision_payload.get("actor"),
        "decision_at": decision_payload.get("at"),
        "cancelled": cancelled,
        "effect_digest": digest,
        "plan_revision_sha256": revision,
        "target": target,
        "resource_shape": shape,
        "account": None,
        "route": None,
        "material_side_effects": side_effects,
        "maximum_exposure_usd": cap,
        "expires_at": None,
        "delivery_refusal_code": code,
        "approval_meaning": "Approve delivery of this exact digest",
        "denial_meaning": "Refuse delivery of this exact digest",
        "launch_run": _launched_run(effect, action, phase, preview.get("output")),
    }


def _launched_run(effect: str, action: str, phase: str, output: object) -> str | None:
    if action != "hillclimb_launch" or phase != "succeeded":
        return None
    if isinstance(output, dict) and output.get("effect") == effect:
        run = output.get("run_id")
        return run if isinstance(run, str) else None
    return None


def _join_observation(client, plan: dict, mount_seq: int) -> dict | None:
    mount = client.event(mount_seq)
    payload = mount["payload"]
    if (
        mount["kind"] != "view.mounted"
        or payload.get("plugin") != "glyph"
        or payload.get("request_sha256") != plan["plan_revision_sha256"]
        or mount_seq >= plan["proposal_event"]
        or not plan["launch_run"]
        or payload.get("producer_run") != plan["launch_run"]
    ):
        raise ResourcePlanError(
            "resource_plan_scope_conflict", "Mount does not bind this approved launch"
        )
    source = payload["source"]
    snapshot = client.send("source.snapshot", source=source, view_id="glyph-resources")
    registration = snapshot["registration"]
    raw = snapshot.get("facts", {}).get("state", {}).get("fact", {}).get("payload", {})
    resource = raw.get("resource_view")
    if registration.get("plugin") != "glyph" or registration.get("source") != source:
        raise ResourcePlanError(
            "resource_plan_scope_conflict", "Source registration differs from the mount"
        )
    if resource is None:
        return None

    from .resource_snapshot import ResourceViewSnapshot

    observed = ResourceViewSnapshot.from_dict(resource)
    if observed.run_id != plan["launch_run"] or observed.job_id != plan["launch_run"]:
        raise ResourcePlanError(
            "resource_plan_scope_conflict", "Source receipt belongs to another launch"
        )
    return {
        "source": source,
        "mount_event": mount_seq,
        "receipt": observed.receipt_id,
        "receipt_source": observed.receipt_source,
        "confirmed_usd_micros": observed.confirmed_usd_micros,
        "outstanding_usd_micros": observed.outstanding_usd_micros,
        "authoritative_provider_settlement": None,
    }


def read_plan(
    client, effect: str, *, previous: str | None = None, mount_event: int | None = None
) -> dict:
    if client.viewer is not None:
        raise ResourcePlanError(
            "viewer_read_only", "Compute plan readback requires owner scope"
        )
    plan = _read_effect(client, effect)
    if previous is not None:
        prior = _read_effect(client, previous)
        if (
            prior["status"] not in ("denied", "stale_plan")
            or prior["proposal_event"] >= plan["proposal_event"]
            or prior["action"] != plan["action"]
            or not plan["scope"]
            or prior["scope"] != plan["scope"]
        ):
            raise ResourcePlanError(
                "resource_plan_reconsideration_conflict",
                "Expected an earlier denied or stale plan for this target",
            )
        plan["reconsideration"] = {
            "prior_effect": previous,
            "prior_effect_digest": prior["effect_digest"],
            "prior_decision_event": prior["decision_event"],
            "link": "owner_comparison",
        }
    if mount_event is not None:
        if mount_event < 1:
            raise ResourcePlanError(
                "resource_plan_scope_conflict", "Mount event must be a positive cursor"
            )
        plan["observation"] = _join_observation(client, plan, mount_event)
    return plan


def _usd_from_micros(micros: int | None) -> str | None:
    """Dollars for a spend amount stored in millionths of a dollar; ``None`` stays unavailable.

    Whole cents show two decimals; smaller amounts keep their sub-cent digits.
    """
    if micros is None:
        return None
    if micros % 10_000 == 0:
        return f"${micros / 1_000_000:,.2f}"
    return f"${micros / 1_000_000:,.6f}".rstrip("0")


def render_plan(plan: Mapping, width: int) -> str:
    """Read-only inspector for the same native receipts used by the approval interaction."""
    from .cells import wrap_cells

    if not 48 <= width <= 240:
        raise ResourcePlanError(
            "resource_plan_width_invalid", "Width must be from 48 to 240"
        )
    if (cap := plan["maximum_exposure_usd"]) is None:
        cap = "Unavailable"
    fields = [
        ("State", plan["status"].replace("_", " ")),
        ("Maximum USD", cap),
        ("Target", plan["target"]),
        ("Resource", plan["resource_shape"]),
        ("Account", plan["account"]),
        ("Route", plan["route"]),
        ("Expires", plan["expires_at"]),
        ("Effect", plan["effect"]),
        ("Digest", plan["effect_digest"]),
        ("Plan revision", plan["plan_revision_sha256"]),
        ("Proposal event", plan["proposal_event"]),
        ("Decision event", plan["decision_event"]),
        ("Effect event", plan["latest_effect_event"]),
        ("Refusal", plan["delivery_refusal_code"]),
        ("Approve", plan["approval_meaning"]),
        ("Deny", plan["denial_meaning"]),
    ]
    fields.extend(("Effect of launch", item) for item in plan["material_side_effects"])
    if previous := plan.get("reconsideration"):
        fields.extend(
            (
                ("Compared prior effect", previous["prior_effect"]),
                ("Prior decision event", previous["prior_decision_event"]),
            )
        )
    if observed := plan.get("observation"):
        fields.extend(
            (
                ("Source receipt", observed["receipt"]),
                ("Confirmed spend", _usd_from_micros(observed["confirmed_usd_micros"])),
                ("Outstanding spend", _usd_from_micros(observed["outstanding_usd_micros"])),
                ("Billing settlement", observed["authoritative_provider_settlement"]),
            )
        )
    return "\n".join(
        line
        for label, value in fields
        for line in wrap_cells(
            f"{label} · {value if value is not None else 'Unavailable'}", width
        )
    )
