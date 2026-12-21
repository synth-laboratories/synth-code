"""Serve a capability-scoped math reader on an ephemeral loopback address."""

from __future__ import annotations

import json
import secrets
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import urlsplit

from .backend.synth_econ_project import EconError, Project, encode
from .backend.synth_econ_witness import QueueWitness

__all__ = ["serve"]

_ASSETS = {
    "": ("index.html", "text/html"),
    "app.js": ("app.js", "text/javascript"),
    "app.css": ("app.css", "text/css"),
    "katex.min.js": ("katex.min.js", "text/javascript"),
}
_READER_ARTIFACTS = (
    "explanation",
    "manuscript",
    "model",
    "target",
    "solution",
    "source",
    "argument",
)


def _reader_state(project: Project | None, catalog: list[dict]) -> dict:
    if project is None:
        return {"public": catalog, "project": None}
    state = project.read()
    artifacts = {
        role: project.content(state["artifacts"][role]["sha256"]).decode("utf-8")
        for role in _READER_ARTIFACTS
        if role in state["artifacts"]
    }
    witness = None
    if "witness" in state["artifacts"]:
        raw = json.loads(project.content(state["artifacts"]["witness"]["sha256"]))
        parsed = QueueWitness.parse(raw)
        witness = {
            "data": raw,
            "arrivals": parsed.arrivals(),
            "queues": [
                [parsed.queue_series(case, edge) for edge in parsed.edges] for case in parsed.cases
            ],
        }
    return {
        "public": catalog,
        "project": project.status(state),
        "question": state["question"],
        "artifacts": artifacts,
        "lessons": state["lessons"],
        "objections": state["objections"],
        "checkpoint": state["checkpoints"][-1] if state["checkpoints"] else None,
        "reviews": {gate: project.current(state, gate) for gate in project.status(state)["checks"]},
        "witness": witness,
    }


class Reader(BaseHTTPRequestHandler):
    def __init__(self, *args, project, catalog, capability, **kwargs):
        self.project: Project | None = project
        self.catalog = catalog
        self.capability = capability
        super().__init__(*args, **kwargs)

    def log_message(self, _format, *_args):
        # Reader paths carry a local bearer capability.
        return None

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server.server_port}"

    def _path(self) -> str | None:
        prefix = f"/{self.capability}/"
        target = urlsplit(self.path)
        if self.headers.get("Host") != self.host or not target.path.startswith(prefix):
            return None
        return target.path.removeprefix(prefix)

    def _reply(self, status: HTTPStatus, mime: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{mime}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, obj: dict) -> None:
        self._reply(status, "application/json", encode(obj))

    def do_GET(self):
        route = self._path()
        if route in _ASSETS:
            path, mime = _ASSETS[route]
            content = files("synth_code_plugins.econ").joinpath(f"reader/{path}").read_bytes()
            self._reply(HTTPStatus.OK, mime, content)
            return
        if route == "state":
            try:
                self._json(
                    HTTPStatus.OK,
                    _reader_state(self.project, self.catalog)
                    | {"studio": self.server.publish is not None},
                )
            except (ValueError, OSError, KeyError) as error:
                self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(error)})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "Reader route unavailable"})

    def do_POST(self):
        route = self._path()
        if self.headers.get("Origin") != f"http://{self.host}" or route not in {
            "lesson",
            "objection",
            "cursor",
        }:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Reader route unavailable"})
            return
        if self.project is None or self.headers.get_content_type() != "application/json":
            self._json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                {"error": "Private lesson JSON required"},
            )
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise EconError("Invalid lesson request length")
            obj = json.loads(self.rfile.read(length))
            if type(obj) is not dict or type(obj.get("revision")) is not int or obj["revision"] < 0:
                raise EconError("Lesson request requires a project revision")
            if route == "cursor":
                if not self.server.publish or set(obj) != {"revision", "edge", "clock"}:
                    raise EconError("Unavailable studio cursor")
                self.server.publish(index=obj["edge"], time=obj["clock"], revision=obj["revision"])
                self._json(HTTPStatus.OK, {"revision": obj["revision"]})
                return
            if route == "objection":
                if set(obj) == {"actor", "revision", "affected", "body"}:
                    self.project.objection(
                        obj["actor"],
                        obj["body"],
                        obj["affected"],
                        expected=obj["revision"],
                    )
                elif (
                    set(obj) == {"actor", "revision", "number", "body"}
                    and type(obj["number"]) is int
                ):
                    self.project.resolve_objection(
                        obj["number"],
                        obj["actor"],
                        obj["body"],
                        expected=obj["revision"],
                    )
                else:
                    raise EconError("Invalid objection request fields")
                self._json(HTTPStatus.OK, {"revision": self.project.read()["revision"]})
                return
            if set(obj) == {"actor", "revision"}:
                result = self.project.lesson(
                    obj["actor"], expected=obj["revision"], independent=True
                )
            elif set(obj) == {"lesson", "actor", "action", "body", "revision"}:
                self.project.lesson_turn(
                    obj["lesson"],
                    obj["actor"],
                    obj["action"],
                    obj["body"],
                    expected=obj["revision"],
                )
                result = obj["lesson"]
            else:
                raise EconError("Invalid lesson request fields")
            self._json(HTTPStatus.OK, {"lesson": result})
        except (ValueError, TypeError, KeyError) as error:
            self._json(HTTPStatus.CONFLICT, {"error": str(error)})


def serve(
    project: Project | None,
    catalog: list[dict],
    *,
    port: int,
    publish=None,
    open_browser=False,
    feed=None,
) -> None:
    capability = secrets.token_urlsafe(32)
    handler = partial(Reader, project=project, catalog=catalog, capability=capability)
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        server.publish = publish
        url = f"http://127.0.0.1:{server.server_port}/{capability}/"
        if publish:
            url += "#proof"
        print(url, flush=True)
        if open_browser:
            import webbrowser

            webbrowser.open(url)
        if not publish:
            server.serve_forever()
            return
        revision = project.read()["revision"]
        server.timeout = 0.4
        while feed.poll() is None:
            server.handle_request()
            current = project.read()["revision"]
            if current != revision:
                publish()
                revision = current
        raise EconError("Studio source feed disconnected")
