"""`/events` in the owner terminal: SEP-3415 MCP event discovery, subscriptions, polling, wake journaling, and Rex dispatch.

Supports the full SEP-3415 terminal command family:
- `/events`                                    — inspect active, reconnecting, completed, and revoked subscriptions
- `/events list [server]`                      — list advertised events and delivery modes (`push` / `poll` / `webhook`)
- `/events select [server]`                    — show selectable event catalog with subscription status & commands
- `/events subscribe <server> <event> [k=v|JSON] [--push|--poll]` — subscribe or switch delivery mode
- `/events poll <id>`                          — force an immediate poll and journal delivered events into this run
- `/events watch <id> [seconds]`               — watch push/poll stream and journal delivered events into this run
- `/events unsubscribe <id|all>`               — stop and remove one or all subscriptions
- `/events hooks`                              — inspect redacted Rex event hooks & `McpEventsRexDispatcher` status/metrics
- `/events dispatch [--dry-run] [...]`         — run one safe bounded `McpEventsRexDispatcher` pass or dry-run preview
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .mcp_events_rex import McpEventsRexDispatcher
    from .mcp_host.registry import Home

__all__ = [
    "USAGE",
    "EventsHost",
    "ModuleEventsHost",
    "format_dispatch_summary",
    "format_hooks_status",
    "parse_dispatch_arguments",
    "parse_event_arguments",
    "run",
]

from .limits import LIMITS

USAGE = (
    "Usage: /events [list [SERVER] | select [SERVER] | "
    "subscribe SERVER EVENT [k=v...|JSON] [--push|--poll] | "
    "poll ID | watch ID [SECONDS] | unsubscribe ID|all | "
    "hooks | dispatch [--dry-run] [--server SERVER] [--duration SECONDS] [--max-events N] [ID]]"
)


class EventsHost(Protocol):
    """Host operations `/events` needs (abstracted so tests can inject a stub without network)."""

    def servers(self) -> list[dict[str, Any]]: ...
    def subscriptions(self, server_id: str | None = None) -> list[dict[str, Any]]: ...
    def list_events(self, server_id: str) -> dict[str, Any]: ...
    def subscribe(
        self,
        server_id: str,
        event_name: str,
        *,
        arguments: dict[str, Any],
        mode: str | None,
    ) -> dict[str, Any]: ...
    def poll(self, subscription_id: str, *, defer_commit: bool = False) -> dict[str, Any]: ...
    def watch(
        self,
        subscription_id: str,
        *,
        duration_seconds: float,
        defer_commit: bool = False,
    ) -> dict[str, Any]: ...
    def ack(self, subscription_id: str, *, event_ids: list[str] | None = None) -> dict[str, Any]: ...
    def unsubscribe(self, subscription_id: str) -> dict[str, Any]: ...


class ModuleEventsHost:
    """In-process bridge to `synth_code.mcp_host.cli.dispatch`."""

    def __init__(
        self,
        home: Home | None = None,
        *,
        hooks_store_path: Path | None = None,
        dispatcher_state_dir: Path | None = None,
        dispatcher: McpEventsRexDispatcher | None = None,
    ) -> None:
        self._home = home
        self.hooks_store_path = hooks_store_path
        self.dispatcher_state_dir = dispatcher_state_dir
        self.dispatcher = dispatcher

    def resolve_home(self) -> Home:
        if self._home is not None:
            return self._home
        from .mcp_host.registry import Home

        return Home()

    def _cli(self):
        try:
            from .mcp_host import cli
        except ModuleNotFoundError as error:
            raise ValueError(f"MCP host is not installed: {error.name}") from error
        return cli

    def _run(self, payload: dict[str, Any]) -> dict[str, Any]:
        cli = self._cli()
        from .mcp_host.refusal import McpRefusal

        try:
            return cli.dispatch(payload, home=self.resolve_home())
        except McpRefusal as refusal:
            raise ValueError(f"{refusal.code} ({refusal.stage}): {refusal.cause}") from refusal

    def servers(self) -> list[dict[str, Any]]:
        return list(self._run({"mcp_action": "list"}).get("servers") or [])

    def subscriptions(self, server_id: str | None = None) -> list[dict[str, Any]]:
        return list(
            self._run({"mcp_action": "events-subs", "filter_server": server_id}).get("subscriptions") or []
        )

    def list_events(self, server_id: str) -> dict[str, Any]:
        return self._run({"mcp_action": "events-list", "server_id": server_id})

    def subscribe(
        self,
        server_id: str,
        event_name: str,
        *,
        arguments: dict[str, Any],
        mode: str | None,
    ) -> dict[str, Any]:
        return self._run(
            {
                "mcp_action": "events-subscribe",
                "server_id": server_id,
                "event_name": event_name,
                "event_args": json.dumps(arguments, ensure_ascii=True),
                "push": mode == "push",
                "poll": mode == "poll",
            }
        )

    def poll(self, subscription_id: str, *, defer_commit: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"mcp_action": "events-poll", "subscription_id": subscription_id}
        if defer_commit:
            payload["defer_commit"] = True
        return self._run(payload)

    def watch(
        self,
        subscription_id: str,
        *,
        duration_seconds: float,
        defer_commit: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mcp_action": "events-watch",
            "subscription_id": subscription_id,
            "duration": duration_seconds,
        }
        if defer_commit:
            payload["defer_commit"] = True
        return self._run(payload)

    def ack(self, subscription_id: str, *, event_ids: list[str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"mcp_action": "events-ack", "subscription_id": subscription_id}
        if event_ids is not None:
            payload["event_ids"] = list(event_ids)
        return self._run(payload)

    def unsubscribe(self, subscription_id: str) -> dict[str, Any]:
        return self._run({"mcp_action": "events-unsubscribe", "subscription_id": subscription_id})


def _coerce_scalar(raw: str) -> Any:
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def parse_event_arguments(tokens: list[str]) -> tuple[dict[str, Any], str | None]:
    """Parse `--push` / `--poll` and either a JSON object or `key=value` pairs."""
    mode: str | None = None
    args: dict[str, Any] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--push":
            if mode is not None and mode != "push":
                raise ValueError("Specify at most one of --push or --poll")
            mode = "push"
        elif tok == "--poll":
            if mode is not None and mode != "poll":
                raise ValueError("Specify at most one of --push or --poll")
            mode = "poll"
        elif tok.startswith("{"):
            try:
                parsed = json.loads(tok)
            except ValueError as error:
                raise ValueError(f"Invalid JSON arguments: {error}") from None
            if not isinstance(parsed, dict):
                raise ValueError("JSON arguments must decode to an object")
            args.update(parsed)
        elif "=" in tok:
            k, v = tok.split("=", 1)
            key = k.strip()
            if not key:
                raise ValueError(f"Invalid argument token {tok!r}")
            args[key] = _coerce_scalar(v)
        else:
            raise ValueError(f"Unexpected argument {tok!r}; pass key=value, JSON object, --push, or --poll")
        i += 1
    return args, mode


def parse_dispatch_arguments(tokens: list[str]) -> dict[str, Any]:
    """Parse `/events dispatch` options (`--dry-run`, `--server`, `--duration`, `--max-events`, `[ID]`)."""
    dry_run = False
    server_id: str | None = None
    subscription_id: str | None = None
    duration_seconds = 2.0
    max_events: int | None = 25

    usage = (
        "Usage: /events dispatch [--dry-run] [--server SERVER] "
        "[--duration SECONDS] [--max-events N] [SUBSCRIPTION_ID]"
    )
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--dry-run":
            dry_run = True
        elif tok == "--server":
            if i + 1 >= len(tokens):
                raise ValueError(usage)
            server_id = tokens[i + 1]
            i += 1
        elif tok.startswith("--server="):
            server_id = tok.split("=", 1)[1]
        elif tok == "--duration":
            if i + 1 >= len(tokens):
                raise ValueError(usage)
            raw_dur = tokens[i + 1]
            i += 1
            try:
                duration_seconds = float(raw_dur)
            except ValueError:
                raise ValueError("Dispatch duration must be a number of seconds") from None
        elif tok.startswith("--duration="):
            try:
                duration_seconds = float(tok.split("=", 1)[1])
            except ValueError:
                raise ValueError("Dispatch duration must be a number of seconds") from None
        elif tok == "--max-events":
            if i + 1 >= len(tokens):
                raise ValueError(usage)
            raw_max = tokens[i + 1]
            i += 1
            try:
                max_events = int(raw_max)
            except ValueError:
                raise ValueError("Dispatch --max-events must be a positive integer") from None
        elif tok.startswith("--max-events="):
            try:
                max_events = int(tok.split("=", 1)[1])
            except ValueError:
                raise ValueError("Dispatch --max-events must be a positive integer") from None
        elif tok.startswith("-"):
            raise ValueError(usage)
        elif subscription_id is None:
            subscription_id = tok
        else:
            raise ValueError(usage)
        i += 1

    if duration_seconds < 0.0 or duration_seconds > 30.0:
        raise ValueError("Dispatch duration must be between 0 and 30 seconds")
    if max_events is not None and (max_events < 1 or max_events > 200):
        raise ValueError("Dispatch --max-events must be between 1 and 200")
    if server_id is not None and not server_id.strip():
        raise ValueError("Dispatch --server must be non-empty")

    return {
        "dry_run": dry_run,
        "server_id": server_id.strip() if isinstance(server_id, str) else None,
        "subscription_id": subscription_id,
        "duration_seconds": duration_seconds,
        "max_events_per_subscription": max_events,
    }


def _resolve_host_home(host: EventsHost, dispatcher: McpEventsRexDispatcher | None) -> Home:
    from .mcp_host.registry import Home

    if hasattr(host, "resolve_home") and callable(host.resolve_home):
        resolved = host.resolve_home()
        if isinstance(resolved, Home):
            return resolved
    host_home = getattr(host, "home", None)
    if isinstance(host_home, Home):
        return host_home
    if dispatcher is not None and dispatcher.home is not None:
        return dispatcher.home
    return Home()


def _resolve_hooks_store_path(
    host: EventsHost,
    dispatcher: McpEventsRexDispatcher | None,
    hooks_store_path: Path | None,
) -> Path:
    from .rex_lua import default_hooks_store_path

    if hooks_store_path is not None:
        return Path(hooks_store_path)
    host_hooks = getattr(host, "hooks_store_path", None)
    if host_hooks is not None:
        return Path(host_hooks)
    if dispatcher is not None and dispatcher.hook_engine.state_path is not None:
        return Path(dispatcher.hook_engine.state_path)
    return default_hooks_store_path()


def _resolve_dispatcher_state_dir(
    host: EventsHost,
    dispatcher: McpEventsRexDispatcher | None,
    dispatcher_state_dir: Path | None,
    home: Home,
) -> Path:
    from .mcp_events_rex import default_dispatcher_state_dir

    if dispatcher_state_dir is not None:
        return Path(dispatcher_state_dir)
    host_state = getattr(host, "dispatcher_state_dir", None)
    if host_state is not None:
        return Path(host_state)
    if dispatcher is not None and dispatcher.state_dir is not None:
        return Path(dispatcher.state_dir)
    return default_dispatcher_state_dir(home)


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
            suffix = f" reason={reason}" if reason else ""
            lines.append(
                f"  - {hook.get('hook_id', '?')} [{hook.get('status', '?')}] "
                f"profile={hook.get('profile_id', 'default')} "
                f"seq={hook.get('committed_seq', -1)} "
                f"runs={hook.get('total_runs', 0)}{suffix}"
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
            f"Floating Panel: {panel.get('label') or '?'} "
            f"[state={panel.get('state') or '?'} rev={panel.get('revision', 0)}"
            + (f" block={panel['block_id']}" if panel.get("block_id") else "")
            + (f" mode={panel['fallback_mode']}" if panel.get("fallback_mode") else "")
            + "]"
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
            detail = (
                f"  - [{panel.get('action', '?')}] {panel.get('panel_label', '?')} "
                f"(events={panel.get('event_count', 0)}"
                + (f", block={panel['block_id']}" if panel.get("block_id") else "")
                + (f", mode={panel['fallback_mode']}" if panel.get("fallback_mode") else "")
                + ")"
            )
            lines.append(detail)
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
                lines.append(
                    f"  - {item.get('subscription_id', '?')} [{item.get('status', '?')}]: "
                    f"{item.get('reason', '')}"
                )

    if hook_decisions:
        lines.append("Hook Decisions:")
        for dec in hook_decisions[:LIMITS.event_decision_rows]:
            if not isinstance(dec, Mapping):
                continue
            action_part = f" action={dec['action_kind']}" if dec.get("action_kind") else ""
            lines.append(
                f"  - {dec.get('hook_id', '?')} [{dec.get('outcome', '?')}] "
                f"({dec.get('reason_code', '?')}){action_part}: {dec.get('explanation', '')}"
            )

    if events:
        lines.append("Events:")
        for ev in events[:LIMITS.event_detail_rows]:
            if not isinstance(ev, Mapping):
                continue
            ack_txt = "acked" if ev.get("acked") else "unacked"
            err_txt = f" error={ev['error']}" if ev.get("error") else ""
            lines.append(
                f"  - [{ev.get('status', '?')}|{ack_txt}] [{ev.get('kind', '?')}] "
                f"{ev.get('summary') or ev.get('event_id')}{err_txt}"
            )
    elif not targeted:
        lines.append("No active MCP event subscriptions to dispatch.")

    return redact_rex_text("\n".join(lines))[0]


def _record_into_run(client: Any | None, events: list[dict[str, Any]]) -> int:
    if client is None or not hasattr(client, "record_mcp_event"):
        return 0
    recorded = 0
    for ev in events:
        if not isinstance(ev, dict):
            continue
        receipt = client.record_mcp_event(
            server=str(ev["server"]),
            event_id=str(ev["event_id"]),
            method=str(ev["method"]),
            kind=ev.get("kind"),
            event_name=ev.get("event_name"),
            subscription_id=ev.get("subscription_id"),
            cursor=ev.get("cursor"),
            truncated=ev.get("truncated"),
            resource_uri=ev.get("resource_uri"),
            level=ev.get("level"),
            summary=ev.get("summary"),
            payload=ev.get("payload"),
            observed_at=ev.get("observed_at"),
        )
        if isinstance(receipt, dict) and receipt.get("recorded"):
            recorded += 1
    return recorded


def _format_subscriptions(subs: list[dict[str, Any]]) -> str:
    if not subs:
        return "No active MCP event subscriptions.\nUse `/events list` to discover server events or `/events subscribe <server> <event>`."
    lines = [f"MCP Event Subscriptions ({len(subs)})"]
    for sub in subs:
        args_str = json.dumps(sub.get("arguments") or {}, sort_keys=True)
        cursor = sub.get("cursor") or ("none" if sub.get("supports_replay", True) else "no-replay")
        row = (
            f"  {sub['id']}  [{sub['status']}]  {sub['server']}/{sub['name']}"
            f"  mode={sub['mode']}  cursor={cursor}  events={sub.get('events_received', 0)}"
        )
        if sub.get("truncated_count"):
            row += f"  truncated={sub['truncated_count']}"
        if args_str != "{}":
            row += f"  args={args_str}"
        lines.append(row)
        err = sub.get("last_error")
        if isinstance(err, dict) and err:
            lines.append(f"    last_error: {err.get('code', '')} {err.get('message', '')}".rstrip())
    return "\n".join(lines)


def _format_event_catalog(
    host: EventsHost,
    server_ids: list[str],
    *,
    show_select_hints: bool = False,
) -> str:
    if not server_ids:
        return "No MCP servers configured. Add one with `synth-code mcp add --url <URL> [--no-auth]`."
    existing = {(s["server"], s["name"]): s for s in host.subscriptions()}
    lines: list[str] = ["MCP Advertised Events (SEP-3415)"]
    for sid in server_ids:
        res = host.list_events(sid)
        if not res.get("ok"):
            err = res.get("error") or {}
            lines.append(f"\n[{sid}] unavailable ({err.get('code', '?')} {err.get('message', 'unsupported')})")
            continue
        events = res.get("events") or []
        lines.append(f"\n[{sid}] ({len(events)} event type{'s' if len(events) != 1 else ''})")
        if not events:
            lines.append("  (none advertised)")
            continue
        for idx, ev in enumerate(events, 1):
            modes = ", ".join(ev.get("delivery") or []) or "none"
            req = (ev.get("inputSchema") or {}).get("required") or []
            req_txt = f"  required={','.join(req)}" if req else ""
            sub = existing.get((sid, ev["name"]))
            sub_txt = f"  [subscribed: {sub['id']} {sub['mode']} {sub['status']}]" if sub else ""
            lines.append(f"  {idx}. {ev['name']}  delivery=[{modes}]{req_txt}{sub_txt}")
            if ev.get("description"):
                lines.append(f"     {ev['description']}")
            if show_select_hints:
                if sub:
                    lines.append(f"     -> /events unsubscribe {sub['id']}  |  /events poll {sub['id']}")
                elif "push" in (ev.get("delivery") or []) or "poll" in (ev.get("delivery") or []):
                    sample_args = " ".join(f"{k}=<val>" for k in req)
                    suffix = f" {sample_args}" if sample_args else ""
                    lines.append(f"     -> /events subscribe {sid} {ev['name']}{suffix}")
                else:
                    lines.append("     -> webhook-only (not subscribable via push/poll)")
    return "\n".join(lines)


def run(
    rest: str,
    host: EventsHost,
    *,
    client: Any | None = None,
    dispatcher: McpEventsRexDispatcher | None = None,
    hooks_store_path: Path | None = None,
    dispatcher_state_dir: Path | None = None,
) -> tuple[bool, str]:
    """Dispatch `/events ...` and return `(is_overlay, text)`."""
    tokens = shlex.split(rest.strip()) if rest.strip() else []
    if not tokens:
        return True, _format_subscriptions(host.subscriptions())

    verb = tokens[0].lower()
    if verb == "hooks":
        if len(tokens) != 1:
            raise ValueError("Usage: /events hooks")
        from .mcp_events_rex import inspect_dispatcher_state
        from .rex_lua import inspect_event_hooks

        active_dispatcher = dispatcher if dispatcher is not None else getattr(host, "dispatcher", None)
        resolved_home = _resolve_host_home(host, active_dispatcher)
        resolved_hooks_path = _resolve_hooks_store_path(host, active_dispatcher, hooks_store_path)
        resolved_state_dir = _resolve_dispatcher_state_dir(
            host, active_dispatcher, dispatcher_state_dir, resolved_home
        )
        hooks_payload = inspect_event_hooks(resolved_hooks_path)
        dispatcher_payload = inspect_dispatcher_state(
            state_dir=resolved_state_dir,
            home=resolved_home,
            dispatcher=active_dispatcher,
        )
        return True, format_hooks_status(hooks_payload, dispatcher_payload)

    if verb == "dispatch":
        from .mcp_events_rex import McpRexDispatchError, run_bounded_dispatch

        opts = parse_dispatch_arguments(tokens[1:])
        active_dispatcher = dispatcher if dispatcher is not None else getattr(host, "dispatcher", None)
        resolved_home = _resolve_host_home(host, active_dispatcher)
        resolved_hooks_path = _resolve_hooks_store_path(host, active_dispatcher, hooks_store_path)
        resolved_state_dir = _resolve_dispatcher_state_dir(
            host, active_dispatcher, dispatcher_state_dir, resolved_home
        )
        try:
            result = run_bounded_dispatch(
                home=resolved_home,
                dispatcher=active_dispatcher,
                hooks_store_path=resolved_hooks_path,
                state_dir=resolved_state_dir,
                dry_run=opts["dry_run"],
                duration_seconds=opts["duration_seconds"],
                max_events_per_subscription=opts["max_events_per_subscription"],
                server_id=opts["server_id"],
                subscription_id=opts["subscription_id"],
                raise_on_failure=False,
            )
        except McpRexDispatchError as error:
            raise ValueError(str(error)) from error
        return True, format_dispatch_summary(result)

    if verb in {"list", "select"}:
        if len(tokens) > 2:
            raise ValueError(f"Usage: /events {verb} [SERVER]")
        server_ids = [tokens[1]] if len(tokens) == 2 else [s["id"] for s in host.servers()]
        return True, _format_event_catalog(host, server_ids, show_select_hints=(verb == "select"))

    if verb == "subscribe":
        if len(tokens) < 3:
            raise ValueError("Usage: /events subscribe SERVER EVENT [k=v...|JSON] [--push|--poll]")
        server_id, event_name = tokens[1], tokens[2]
        arguments, mode = parse_event_arguments(tokens[3:])
        res = host.subscribe(server_id, event_name, arguments=arguments, mode=mode)
        sub = res["subscription"]
        return (
            False,
            f"Subscribed {sub['id']}: {sub['server']}/{sub['name']} (mode={sub['mode']}, cursor={sub.get('cursor') or 'none'})",
        )

    if verb == "poll":
        if len(tokens) != 2:
            raise ValueError("Usage: /events poll SUBSCRIPTION_ID")
        sub_id = tokens[1]
        use_deferred = client is not None and hasattr(client, "record_mcp_event") and hasattr(host, "ack")
        res = host.poll(sub_id, defer_commit=True) if use_deferred else host.poll(sub_id)
        events = list(res.get("events") or [])
        journaled = _record_into_run(client, events)
        sub = res["subscription"]
        if use_deferred and res.get("pending_commit"):
            ack_ids = [str(ev["event_id"]) for ev in events if isinstance(ev, dict) and ev.get("event_id")]
            ack_res = host.ack(sub_id, event_ids=ack_ids)
            if isinstance(ack_res, dict) and isinstance(ack_res.get("subscription"), dict):
                sub = ack_res["subscription"]
        lines = [
            f"Polled {sub['id']} ({sub['server']}/{sub['name']}) · status={sub['status']} · cursor={sub.get('cursor') or 'none'} · delivered={len(events)}"
            + (f" · journaled={journaled}" if client is not None else "")
        ]
        if res.get("truncated"):
            lines.append("  WARNING: truncated=true (events were skipped before this cursor)")
        if res.get("mode_switched_to"):
            lines.append(f"  Mode switched to {res['mode_switched_to']} after -32026 Unsupported")
        if res.get("terminated_error"):
            err = res["terminated_error"]
            lines.append(f"  TERMINATED: {err.get('code')} {err.get('message')}")
        for ev in events:
            lines.append(f"  - [{ev.get('kind')}] {ev.get('summary') or ev.get('event_id')}")
        return True, "\n".join(lines)

    if verb == "watch":
        if len(tokens) not in {2, 3}:
            raise ValueError("Usage: /events watch SUBSCRIPTION_ID [SECONDS]")
        duration = 10.0
        if len(tokens) == 3:
            try:
                duration = float(tokens[2])
            except ValueError:
                raise ValueError("Watch duration must be a number of seconds") from None
            if duration < 0:
                raise ValueError("Watch duration must be non-negative")
        sub_id = tokens[1]
        use_deferred = client is not None and hasattr(client, "record_mcp_event") and hasattr(host, "ack")
        res = (
            host.watch(sub_id, duration_seconds=duration, defer_commit=True)
            if use_deferred
            else host.watch(sub_id, duration_seconds=duration)
        )
        events = list(res.get("events") or [])
        journaled = _record_into_run(client, events)
        sub = res["subscription"]
        if use_deferred and res.get("pending_commit"):
            ack_ids = [str(ev["event_id"]) for ev in events if isinstance(ev, dict) and ev.get("event_id")]
            ack_res = host.ack(sub_id, event_ids=ack_ids)
            if isinstance(ack_res, dict) and isinstance(ack_res.get("subscription"), dict):
                sub = ack_res["subscription"]
        lines = [
            f"Watched {sub['id']} ({sub['server']}/{sub['name']}) · status={sub['status']} · mode={sub['mode']} · cursor={sub.get('cursor') or 'none'} · delivered={len(events)}"
            + (f" · journaled={journaled}" if client is not None else "")
        ]
        if res.get("mode_switches"):
            lines.append(f"  Mode failover: {' -> '.join(res['mode_switches'])}")
        if res.get("reconnects"):
            lines.append(f"  Reconnects: {res['reconnects']}")
        if res.get("terminated_error"):
            err = res["terminated_error"]
            lines.append(f"  TERMINATED: {err.get('code')} {err.get('message')}")
        for ev in events:
            lines.append(f"  - [{ev.get('kind')}] {ev.get('summary') or ev.get('event_id')}")
        return True, "\n".join(lines)

    if verb == "unsubscribe":
        if len(tokens) != 2:
            raise ValueError("Usage: /events unsubscribe SUBSCRIPTION_ID|all")
        res = host.unsubscribe(tokens[1])
        if res.get("all"):
            return False, f"Unsubscribed all MCP event subscriptions ({res.get('removed', 0)} removed)"
        if res.get("removed"):
            return False, f"Unsubscribed {tokens[1]}"
        return False, f"No subscription {tokens[1]!r} found"

    raise ValueError(USAGE)
