"""Portal v1 authoring and replay over the owner daemon connection."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

SCHEMA = "synth.portal/1"


def migrate(document, *, directed=False):
    doc = deepcopy(document)
    if doc["schema"] == SCHEMA:
        return doc
    if doc["schema"] != "synth.panel/1":
        raise ValueError("unsupported_schema")
    doc["schema"] = SCHEMA
    for index, page in enumerate(doc["pages"], 1):
        page["id"] = f"page-{index}"
        for block in page["blocks"]:
            if block["kind"] == "graph":
                block["directed"] = directed
    return doc


class Refusal(ValueError):
    pass


def request(client, **operation):
    reply = client.send("portal", request=operation)
    if not isinstance(reply, Mapping):
        raise Refusal("malformed_portal_response")
    if "error" in reply:
        raise Refusal(reply["error"])
    return reply


@dataclass(frozen=True)
class Portal:
    client: object
    name: str
    mount: str = "reader"

    def call(self, op, **fields):
        return request(self.client, op=op, name=self.name, **fields)

    def inspect(self, rev=None):
        return self.call("inspect", rev=rev)

    def frame(self, rev=None):
        return self.call("frame", mount=self.mount, rev=rev)

    def select(self, frame, page):
        return self.call(
            "select",
            mount=self.mount,
            page=page,
            base=frame["revision"],
            epoch=frame["epoch"],
        )

    def edit(self, base, change, mutation=None):
        return self.call(
            "edit", base=base, mutation=mutation or uuid4().hex, change=change
        )

    def put(self, document, base=0, mutation=None):
        return self.edit(base, {"kind": "put", "document": document}, mutation)

    def patch(self, page, base, mutation=None):
        return self.edit(base, {"kind": "patch", "page": page}, mutation)

    def fork(self, name, rev):
        return Portal(self.client, name).edit(
            0, {"kind": "fork", "source": self.name, "rev": rev}
        )

    def restore(self, rev, base):
        return self.edit(base, {"kind": "restore", "rev": rev})

    def interact(self, frame, index, input, *, simulate=False, mutation=None):
        fields = {"page": frame["ids"][frame["index"]], "index": index, "input": input}
        if simulate:
            return self.call("simulate", base=frame["revision"], **fields)
        return self.edit(frame["revision"], dict(kind="interact", **fields), mutation)

    def report(self, frame, host, width, height, clipped):
        try:
            self.call(
                "report",
                mount=self.mount,
                epoch=frame["epoch"],
                rev=frame["revision"],
                page=frame["ids"][frame["index"]],
                host=host,
                metrics={
                    "width": width,
                    "height": height,
                    "clipped": clipped,
                    "blocks": len(frame["blocks"]),
                },
            )
        except Refusal as error:
            if str(error) != "invalid_report":
                raise
