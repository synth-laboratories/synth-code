"""Cursor transport, observer grants, and bounded diagnostic export."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path

from .limits import LIMITS
from .terminal_output import print_text


def say_no_runtime() -> None:
    """`follow` waits without an end, so a person is told what for; a pipe gets events only."""
    if sys.stderr.isatty():
        print_text("No Synth Code runtime is running · waiting for one", file=sys.stderr)


def _cli_value_error(code: str, detail: str) -> ValueError:
    """Raise a typed CliInputError (exit 2) that remains a ValueError for library callers."""
    main_cls = getattr(sys.modules.get("__main__"), "CliInputError", None)
    if isinstance(main_cls, type) and hasattr(main_cls, "payload"):
        cli_error_cls = main_cls
    else:
        from .cli_refusal import CliInputError

        cli_error_cls = CliInputError

    class _StreamCliError(cli_error_cls, ValueError):  # type: ignore[misc,valid-type]
        pass

    return _StreamCliError(code, detail)


def follow(client, after=0, until=None, *, waiting=lambda: None):
    """The events after AFTER. WAITING is told once for each time that no runtime answers."""
    if after < 0 or until is not None and until < after:
        raise _cli_value_error("invalid_cursor_range", "Invalid cursor range")
    if after == until:
        return
    lost = False
    with client.subscribe(after) as subscription:
        for frame in subscription:
            kind = frame["type"]
            if kind == "refused":
                raise frame["error"]
            if kind == "disconnected":
                if not lost:
                    waiting()
                lost = True
                continue
            lost = False
            if kind == "caught_up" and frame.get("terminal"):
                return
            if kind != "event":
                continue
            row = frame["event"]
            if row.get("event_id") != f"{client.run}/{row['seq']}":
                raise ValueError("Discontinuous event stream")
            after = row["seq"]
            yield row
            if after == until:
                return


def viewer(client, identity, path, revoke=False):
    # Retain the secret before the grant RPC so retries use the same operation.
    path = Path(path)
    if not path.exists() and not revoke:
        key = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(key + "\n")
            out.flush()
            os.fsync(out.fileno())
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("A private viewer credential file is required")
    secret = path.read_text().strip()
    if len(secret) != 64 or not all(c in "0123456789abcdef" for c in secret):
        raise ValueError("Invalid viewer credential")
    return client.send(
        "viewer",
        id=identity,
        digest=hashlib.sha256(secret.encode()).hexdigest(),
        revoke=revoke,
    )


def _usage_counters(usage) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    counters: dict[str, int] = {}
    for src, dst in (
        ("inputTokens", "inputTokens"),
        ("input_tokens", "inputTokens"),
        ("outputTokens", "outputTokens"),
        ("output_tokens", "outputTokens"),
        ("cachedInputTokens", "cachedInputTokens"),
        ("cached_input_tokens", "cachedInputTokens"),
        ("totalTokens", "totalTokens"),
        ("total_tokens", "totalTokens"),
    ):
        val = usage.get(src)
        if type(val) is int and dst not in counters:
            counters[dst] = val
    details = usage.get("input_tokens_details")
    if isinstance(details, dict) and "cachedInputTokens" not in counters:
        cached = details.get("cached_tokens")
        if type(cached) is int:
            counters["cachedInputTokens"] = cached
    return counters


def diagnostic(client, destination, after, ttl):
    if not 1 <= ttl <= 86400 or after < 0:
        raise _cli_value_error("invalid_diagnostic_bounds", "Invalid diagnostic bounds")
    folder = Path(destination)
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise _cli_value_error(
            "invalid_diagnostic_directory",
            f"Diagnostic directory unavailable: {error.strerror or error}",
        ) from error
    if folder.is_symlink() or folder.stat().st_mode & 0o077:
        raise _cli_value_error("invalid_diagnostic_directory", "Private diagnostic directory required")
    now = int(time.time())
    purge(folder, now)
    head = client.send("snapshot")["cursor"]
    rows = []
    while after < head and len(rows) < LIMITS.diagnostic_events_max:
        batch = client.send("events", after=after, limit=min(LIMITS.diagnostic_events_page, LIMITS.diagnostic_events_max - len(rows)))
        for event in batch["events"]:
            if event["seq"] > head:
                break
            data = event["payload"]
            result = data.get("result")
            # Use a fixed field allowlist. Operator text and raw adapter errors are excluded.
            raw_usage = data.get("usage")
            usage = (
                raw_usage
                if isinstance(raw_usage, dict)
                else (result.get("usage") if isinstance(result, dict) else None)
            )
            counters = _usage_counters(usage)
            rows.append(
                {k: event[k] for k in ("seq", "cause", "kind", "at")}
                | {"usage": counters}
            )
            after = event["seq"]
        if not batch["events"]:
            break
    name = f"synth-diag-{now + ttl}-{secrets.token_hex(8)}.json"
    with (folder / name).open("x") as out:
        json.dump(
            {
                "version": 1,
                "expires": now + ttl,
                "through": after,
                "head": head,
                "events": rows,
            },
            out,
        )
    return {"path": str(folder / name), "through": after, "expires": now + ttl}


def purge(directory, now=None):
    import re

    now = int(time.time()) if now is None else now
    removed = 0
    for p in Path(directory).glob("synth-diag-*.json"):
        m = re.fullmatch(r"synth-diag-(\d+)-[0-9a-f]{16}\.json", p.name)
        if m and int(m[1]) <= now and p.is_file() and not p.is_symlink():
            p.unlink()
            removed += 1
    return removed
