"""The words of `/events`: subscriptions, hook status and one dispatch pass, from the payloads of the host.

``terminal_events`` runs the command. Nothing here asks a server or writes a file.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .fault_words import failed_line, why
from .labels import code_label, known_refusal
from .limits import LIMITS

__all__ = ["delivery", "facts", "format_dispatch_summary", "format_hooks_status", "format_subscriptions", "word"]


def word(code: object) -> str:
    return code_label(code) if isinstance(code, str) and code else ""


def facts(*known: object) -> str:
    """One row of what is known; a fact that is missing leaves no mark."""
    return " · ".join(str(fact) for fact in known if fact)


def delivery(sub: Mapping[str, Any], delivered: int, journaled: object) -> tuple[object, ...]:
    return (word(sub["status"]), f"{delivered} delivered", f"{journaled} recorded" if journaled else None)


def format_subscriptions(subs: list[dict[str, Any]]) -> str:
    if not subs:
        return "No event subscriptions"
    lines = [f"Event subscriptions · {len(subs)}"]
    for sub in subs:
        args_str = json.dumps(sub.get("arguments") or {}, sort_keys=True)
        lines.append(facts(
            f"  {sub['id']}", word(sub["status"]), f"{sub['server']}/{sub['name']}", word(sub["mode"]),
            f"from {sub['cursor']}" if sub.get("cursor") else None if sub.get("supports_replay", True) else "no replay",
            f"{sub.get('events_received', 0)} events",
            f"{sub['truncated_count']} cut" if sub.get("truncated_count") else None,
            args_str if args_str != "{}" else None,
        ))
        err = sub.get("last_error")
        if isinstance(err, dict) and err:
            lines.append("    " + failed_line("Last fault", str(err.get("message") or "")))
    return "\n".join(lines)


def format_hooks_status(
    hooks_payload: Mapping[str, Any],
    dispatcher_payload: Mapping[str, Any],
) -> str:
    """Format strictly redacted Rex event hooks & `McpEventsRexDispatcher` status for `/events hooks`."""
    from .mcp_events_rex import redact_rex_text

    summary = hooks_payload.get("summary") or {}
    hooks = hooks_payload.get("hooks") or ()
    disabled_flag = "disabled" if hooks_payload.get("disabled") else "enabled"

    metrics = dispatcher_payload.get("metrics") or {}
    degraded_reason = metrics.get("degraded_reason")
    hub_health = dispatcher_payload.get("hub_health") or {}
    stream_status = hub_health.get("overall_status") or "idle"
    state_label = f"degraded ({degraded_reason})" if degraded_reason else stream_status
    live_flag = "live" if dispatcher_payload.get("live_dispatcher") else "persisted"

    lines = [
        "MCP Events x Rex Hooks Status (redacted)",
        (
            f"Rex Hooks: {disabled_flag} · active={summary.get('active', 0)} · "
            f"paused={summary.get('paused', 0)} · revoked={summary.get('revoked', 0)} · "
            f"traces={summary.get('traces', 0)} · refusals={summary.get('policy_refusals', 0)}"
        ),
    ]

    registered_live = list(dispatcher_payload.get("registered_hooks") or ())
    if registered_live:
        lines.append(f"  registered (live): {', '.join(str(item) for item in registered_live)}")

    if hooks:
        for hook in hooks:
            if not isinstance(hook, Mapping):
                continue
            reason = hook.get("revoked_reason")
            suffix = failed_line("", str(reason)) if reason else ""
            lines.append(
                facts(f"  - {hook.get('hook_id')}", word(hook.get("status")),
                      f"profile {hook.get('profile_id', 'default')}", f"event #{hook.get('committed_seq', -1)}",
                      f"{hook.get('total_runs', 0)} runs", suffix)
            )
    elif not registered_live:
        lines.append(f"  (no configured Rex event hooks in {hooks_payload.get('store_path', '')})")

    lines.append(
        f"Dispatcher ({live_flag}): status={state_label} · "
        f"received={metrics.get('events_received', 0)} · "
        f"dispatched={metrics.get('events_dispatched', 0)} · "
        f"coalesced={metrics.get('events_coalesced', 0)} · "
        f"deduped={metrics.get('events_deduped', 0)} · "
        f"acked={metrics.get('events_acked', 0)} · "
        f"hook_failures={metrics.get('hook_failures', 0)} · "
        f"hook_refusals={metrics.get('hook_refusals', 0)} · "
        f"panel_updates={metrics.get('panel_updates', 0)}"
    )

    total_subs = hub_health.get("total_subscriptions", 0)
    active_subs = hub_health.get("active_subscriptions", 0)
    lines.append(
        f"SEP-3415 Store: {dispatcher_payload.get('subscriptions_store', '')} "
        f"(active={active_subs}/{total_subs}, health={stream_status})"
    )

    panel = dispatcher_payload.get("panel")
    if isinstance(panel, Mapping):
        lines.append(
            facts(f"Floating Panel: {panel.get('label') or ''}", word(panel.get("state")),
                  f"revision {panel.get('revision', 0)}", panel.get("block_id"), word(panel.get("fallback_mode")))
        )
    else:
        lines.append("Floating Panel: none")

    cursors = metrics.get("last_cursor_by_server") or {}
    if isinstance(cursors, Mapping) and cursors:
        pairs = ", ".join(f"{srv}={cur or 'none'}" for srv, cur in sorted(cursors.items()))
        lines.append(f"Cursors: {pairs}")

    recent = dispatcher_payload.get("recent_events") or ()
    if recent:
        lines.append("Recent Dispatched Events:")
        for entry in recent[-LIMITS.event_summary_rows:]:
            lines.append(f"  * {entry}")

    return redact_rex_text("\n".join(lines))[0]


def format_dispatch_summary(result: Mapping[str, Any]) -> str:
    """Format strictly redacted `/events dispatch [--dry-run]` output."""
    from .mcp_events_rex import redact_rex_text

    dry_run = bool(result.get("dry_run"))
    counts = result.get("counts") or {}
    considered = int(result.get("subscriptions_considered", 0))
    targeted = list(result.get("subscriptions_targeted") or ())
    skipped = list(result.get("skipped_subscriptions") or ())
    events = list(result.get("events") or ())
    hook_decisions = list(result.get("hook_decisions") or ())
    panel_updates = list(result.get("panel_updates") or ())
    gaps = list(result.get("gaps") or ())
    terminated = result.get("terminated") or {}
    mode_switches = result.get("mode_switches") or {}
    degraded_reason = result.get("degraded_reason")

    header = (
        "MCP Events -> Rex Dispatch Preview (dry-run, zero mutations)"
        if dry_run
        else "MCP Events -> Rex Dispatch"
    )
    lines = [
        header,
        (
            f"Subscriptions: targeted={len(targeted)}/{considered} · "
            f"dispatched={counts.get('dispatched', 0)} · "
            f"coalesced={counts.get('coalesced', 0)} · "
            f"deduped={counts.get('deduped', 0)} · "
            f"acked={counts.get('acked', 0)} · "
            f"failed={counts.get('failed', 0)}"
        ),
    ]

    if dry_run:
        lines.append(
            f"Rex Hooks (planned): matched={counts.get('hook_dry_run', 0)} · "
            f"refused={counts.get('hook_refused', 0)} · "
            f"failed={counts.get('hook_failed', 0)}"
        )
    else:
        lines.append(
            f"Rex Hooks: executed={counts.get('hook_executed', 0)} · "
            f"refused={counts.get('hook_refused', 0)} · "
            f"failed={counts.get('hook_failed', 0)}"
        )

    if panel_updates:
        verb = "Planned Floating Panels" if dry_run else "Floating Panel Updates"
        lines.append(f"{verb} ({len(panel_updates)}):")
        for panel in panel_updates:
            if not isinstance(panel, Mapping):
                continue
            lines.append(facts(
                f"  - {panel.get('panel_label') or ''}", word(panel.get("action")), f"{panel.get('event_count', 0)} events",
                panel.get("block_id"), word(panel.get("fallback_mode")),
            ))
    else:
        lines.append("Floating Panels: none")

    if degraded_reason:
        lines.append(f"Degraded: {degraded_reason}")

    if gaps:
        lines.append(f"Gap Resync Required: {len(gaps)} subscription(s)")

    if isinstance(mode_switches, Mapping) and mode_switches:
        for sid, switches in sorted(mode_switches.items()):
            lines.append(f"Mode Failover ({sid}): {' -> '.join(str(s) for s in switches)}")

    if isinstance(terminated, Mapping) and terminated:
        for sid, err in sorted(terminated.items()):
            msg = err.get("message") if isinstance(err, Mapping) else str(err)
            lines.append(f"Terminated ({sid}): {msg}")

    if skipped:
        lines.append(f"Skipped Subscriptions ({len(skipped)}):")
        for item in skipped:
            if isinstance(item, Mapping):
                lines.append(facts(
                    f"  - {item.get('subscription_id')}", word(item.get("status")), why(str(item.get("reason") or "")),
                ))

    if hook_decisions:
        lines.append("Hook Decisions:")
        for dec in hook_decisions[:LIMITS.event_decision_rows]:
            if not isinstance(dec, Mapping):
                continue
            lines.append(facts(
                f"  - {dec.get('hook_id')}", word(dec.get("outcome")), word(dec.get("action_kind")),
                dec.get("explanation") or known_refusal(str(dec.get("reason_code"))),
            ))

    if events:
        lines.append("Events:")
        for ev in events[:LIMITS.event_detail_rows]:
            if not isinstance(ev, Mapping):
                continue
            lines.append(facts(
                f"  - {ev.get('summary') or ev.get('event_id')}", word(ev.get("status")),
                "acked" if ev.get("acked") else "unacked", ev.get("kind"), why(str(ev.get("error") or "")),
            ))
    elif not targeted:
        lines.append("No active MCP event subscriptions to dispatch.")

    return redact_rex_text("\n".join(lines))[0]
