"""Serve a pinned, read-only HTML view for the lifetime of its source pane."""

import hashlib
import html
import json
import math
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from .rex_evidence import revision_lines


def trial_scores(fact) -> list[float | int]:
    """Finite numeric trial scores; anything else is not plotted."""
    trials = fact.get("trials", []) if isinstance(fact, dict) else []
    scores = []
    for row in trials if isinstance(trials, list) else ():
        if isinstance(row, dict):
            value = row.get("reward", row.get("score"))
            if type(value) in (float, int) and math.isfinite(value):
                scores.append(value)
    return scores


def score_canvas(scores: list[float | int], nonce: str) -> str:
    """The trial-score canvas (SYN-6297), shared by the live Rex canvas and pinned panels.

    Only admitted numbers (``trial_scores``) are embedded in executable code.
    """
    if not scores:
        return ""
    return (
        f'<canvas width="900" height="240" aria-label="Trial scores"></canvas>'
        f'<script nonce="{nonce}">const a={json.dumps(scores, allow_nan=False)},'
        'c=document.querySelector("canvas").getContext("2d"),lo=Math.min(...a),hi=Math.max(...a);'
        'c.fillStyle="#29589c";a.forEach((v,i)=>{const x=10+i*880/Math.max(1,a.length-1),'
        "y=225-210*(v-lo)/(hi-lo||1);c.beginPath();c.arc(x,y,3,0,2*Math.PI);c.fill()});</script>"
    )


def open_canvas(client, source, view, revision, trial=None):
    """The endpoint rechecks the source/view grant on every successful read."""
    path = "/" + secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # URLs contain an ephemeral viewer capability.

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not secrets.compare_digest(self.path.encode(), path.encode()):
                self.send_error(404)
                return
            try:
                heading, *lines = revision_lines(client, source, view, revision, trial)
            except (OSError, ValueError, ConnectionError):
                self.send_error(403)
                return
            try:
                fact = json.loads("\n".join(lines))
            except ValueError:
                self.send_error(502, "Evidence revision is not valid JSON")
                return
            scores = trial_scores(fact)
            title = html.escape(heading)
            body = (
                f"<!doctype html><meta charset=utf-8><title>{title}</title><h1>{title}</h1>"
                + score_canvas(scores, nonce)
                + "<pre>"
                + html.escape("\n".join(lines))
                + "</pre>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Synth-Canvas", hashlib.sha256(client.run.encode()).hexdigest())
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; script-src 'nonce-{nonce}'; frame-ancestors 'none'",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}{path}"
