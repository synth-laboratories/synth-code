"""Journal the listener's scoped Rex interactions with replay-stable fact IDs."""

import hashlib

from synth_code_plugins._sdk.records import record, text

_SOURCE = {
    "source": "rex-interactions",
    "dialect": "rex-interactions",
    "dialect_version": 1,
}
_SCHEMA = record(
    ("event", "session", "block"),
    event=text(32),
    session=text(64),
    block=text(64),
    window=text(64),
    uri=text(512),
)
_EVENTS = {"active_window_changed", "terminal.url_clicked", "block_closed"}


def observe(client, session, block, binding, request):
    event, seq = request.get("event"), request.get("sequence")
    if (
        request.get("token") != binding["token"]
        or event not in _EVENTS
        or type(seq) is not int
        or not 1 <= seq < 2**53
    ):
        raise ValueError("Invalid Rex interaction identity")
    payload = {"event": event, "session": session, "block": block}
    if event == "active_window_changed":
        window = request.get("window")
        if (
            not isinstance(window, str)
            or not window.startswith("window:")
            or len(window) > 64
        ):
            raise ValueError("Invalid Rex interaction window")
        payload["window"] = window
    if event == "terminal.url_clicked":
        from .rex_lua import _LINK

        uri = request.get("url")
        match = _LINK.fullmatch(uri) if isinstance(uri, str) else None
        if match is None or match[1] != client.run:
            raise ValueError("Expected a trial link for this run")
        payload["uri"] = uri
    registration = client.send(
        "source.register",
        **_SOURCE,
        plugin="rex",
        schema_ref="rex-interaction",
        transport="push",
        bounds={"max_payload_bytes": 2048},
        facts={"interaction": _SCHEMA},
        streams={"status": {"mode": "latest_value", "schema": _SCHEMA}},
    )
    identity = hashlib.sha256(f"{binding['token']}/{seq}".encode()).hexdigest()
    return client.send(
        "source.fact",
        **_SOURCE,
        id="ui-" + identity,
        kind="interaction",
        cause=registration["seq"],
        payload=payload,
    )
