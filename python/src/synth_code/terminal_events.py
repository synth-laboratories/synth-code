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

from .fault_words import failed_line
from .terminal_events_text import (
    delivery,
    facts,
    format_dispatch_summary,
    format_hooks_status,
    format_subscriptions,
    word,
)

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
            raise ValueError(refusal.cause) from refusal

    def servers(self) -> list[dict[str, Any]]:
        """The servers a person added. No server that ships with Synth Code announces events."""
        return [server for server in self._run({"mcp_action": "list"}).get("servers") or [] if not server.get("bundled")]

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
            lines.append(f"\n{failed_line(f'[{sid}] unavailable', str(err.get('message') or ''))}")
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
            sub_txt = facts(f"  Subscribed: {sub['id']}", word(sub["mode"]), word(sub["status"])) if sub else ""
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
        return True, format_subscriptions(host.subscriptions())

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
            facts(f"Polled {sub['id']} ({sub['server']}/{sub['name']})", *delivery(sub, len(events), client and journaled))
        ]
        if res.get("truncated"):
            lines.append("  Earlier events are missing")
        if res.get("mode_switched_to"):
            lines.append(f"  Changed to {word(res['mode_switched_to'])} · the server does not offer the first way")
        if res.get("terminated_error"):
            err = res["terminated_error"]
            lines.append("  " + failed_line("Ended", str(err.get("message") or "")))
        for ev in events:
            lines.append(facts(f"  - {ev.get('summary') or ev.get('event_id')}", ev.get("kind")))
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
            facts(f"Watched {sub['id']} ({sub['server']}/{sub['name']})", word(sub["mode"]),
                  *delivery(sub, len(events), client and journaled))
        ]
        if res.get("mode_switches"):
            lines.append(f"  Mode failover: {' -> '.join(res['mode_switches'])}")
        if res.get("reconnects"):
            lines.append(f"  Reconnects: {res['reconnects']}")
        if res.get("terminated_error"):
            err = res["terminated_error"]
            lines.append("  " + failed_line("Ended", str(err.get("message") or "")))
        for ev in events:
            lines.append(facts(f"  - {ev.get('summary') or ev.get('event_id')}", ev.get("kind")))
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
