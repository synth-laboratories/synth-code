"""Serve exactly one immutable panel over an explicit, short-lived Rex forward."""

from __future__ import annotations

import hashlib
import json
import secrets
import select
import subprocess
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .artifacts import public_panel
from .limits import LIMITS


def serve(client, cursor, session, ttl):
    if session and not session.startswith("session:"):
        raise ValueError("An explicit Rex session ID is required")
    if not 1 <= ttl <= 3600:
        raise ValueError("Invalid panel lifetime")
    serve_body(public_panel(client, cursor).encode(), cursor, session, ttl)


def open_rex_forward(session: str, url: str) -> tuple[subprocess.Popen, str]:
    """Start `rex forward` for `url`; the caller owns stopping the returned process."""
    proc = subprocess.Popen(
        ["rex", "forward", "open", "--url-only", "-s", session, url],
        stdout=subprocess.PIPE,
        text=True,
    )
    ready = False
    try:
        if not select.select([proc.stdout], [], [], LIMITS.panel_forward_ready_seconds)[0]:
            raise TimeoutError("Rex forward readiness")
        link = proc.stdout.readline().strip()
        if not link:
            raise RuntimeError("Rex forward exited without a URL")
        ready = True
    finally:
        if not ready:
            _stop(proc)
    return proc, link


def _stop(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=LIMITS.panel_forward_exit_seconds)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        if proc.stdout is not None:
            proc.stdout.close()


def _listener(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", 0), handler)


def serve_body(
    body: bytes,
    cursor,
    session,
    ttl,
    *,
    forward: Callable[[str, str], tuple[subprocess.Popen, str]] = open_rex_forward,
    listener: Callable[[type[BaseHTTPRequestHandler]], ThreadingHTTPServer] = _listener,
) -> None:
    """Serve `body` until the TTL or the forward ends; the listener closes on every path."""
    sha = hashlib.sha256(body).hexdigest()
    route = "/panel/" + secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != route:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'",
            )
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("ETag", f'"{sha}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            return

    server = listener(Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    started = False
    try:
        thread.start()
        started = True
    finally:
        if not started:
            server.server_close()
    proc = None
    try:
        url = f"http://127.0.0.1:{server.server_port}{route}"
        if session:
            proc, link = forward(session, url)
        else:
            link = url
        print(
            json.dumps(
                {
                    "url": link,
                    "source_cursor": cursor,
                    "revision_sha256": sha,
                    "ttl": ttl,
                }
            ),
            flush=True,
        )
        if proc:
            try:
                code = proc.wait(timeout=ttl)
            except subprocess.TimeoutExpired:
                return
            if code:
                raise RuntimeError(f"Rex forward exited {code}")
        else:
            threading.Event().wait(ttl)
    finally:
        try:
            if proc is not None:
                _stop(proc)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
