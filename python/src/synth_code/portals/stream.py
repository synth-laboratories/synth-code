"""Project durable journal changes onto one mount. Only the newest snapshot matters."""

import select
import socket
from contextlib import suppress

from ..client import Client


def updates(portal, fd):
    """Yield a push envelope, or None when the host has input."""
    if hasattr(portal, "source_updates"):
        yield from portal.source_updates(fd)
        return
    from ..companion.bridge_stream import encode_push_frame
    with Client(portal.client.state, portal.client.run) as subscriber:
        reader, writer = socket.socketpair()

        def wake():
            with suppress(BlockingIOError):
                writer.send(b".")

        with reader, writer:
            writer.setblocking(False)
            frame = portal.frame()
            cursor = frame["through"]
            with subscriber.subscribe(after=cursor, wake=wake) as sub:
                yield encode_push_frame(
                    "resync",
                    attachment=portal.name,
                    after=0,
                    through=cursor,
                    changes=[frame],
                )
                while True:
                    ready = select.select([reader, fd], [], [])[0]
                    if reader in ready:
                        reader.recv(65536)
                        refresh = False
                        for msg in sub.drain():
                            if msg["type"] == "refused":
                                raise msg["error"]
                            event = msg.get("event", {})
                            if msg["type"] == "caught_up" and msg["seq"] > cursor:
                                refresh = True
                            if (
                                event.get("kind") == "portal.changed"
                                and event["seq"] > cursor
                                and event["payload"]["name"] == portal.name
                            ):
                                refresh = True
                        if refresh:
                            new = portal.frame()
                            through = new["through"]
                            if through < cursor:
                                raise ConnectionError("Journal cursor regressed")
                            if (new["revision"], new["epoch"]) != (
                                frame["revision"],
                                frame["epoch"],
                            ):
                                yield encode_push_frame(
                                    "changes",
                                    attachment=portal.name,
                                    after=cursor,
                                    through=through,
                                    changes=[new],
                                )
                                cursor = through
                                frame = new
                    if fd in ready:
                        yield None
