"""Forward one explicitly offered evidence canvas to the operator's browser."""

import hashlib
import json
import os
import re
import select
import subprocess
import time
import webbrowser
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

from .limits import LIMITS
from .rex_protocol import OSC7577_TOKEN_ENV
from .rex_view import RexJobRefused


def _check(endpoint, path, run):
    connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=LIMITS.rex_remote_canvas_check_timeout_seconds)
    try:
        connection.request("HEAD", path)
        response = connection.getresponse()
        return (
            response.status == 200
            and response.getheader("X-Synth-Canvas")
            == hashlib.sha256(run.encode()).hexdigest()
        )
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


def _offer(screen):
    match = re.search(
        r"(?<!\S)Canvas A ([A-Za-z0-9_-]{22})\s+Canvas B ([A-Za-z0-9_-]{21})(?!\S)",
        screen,
    )
    if not match:
        raise RexJobRefused("rex_canvas_not_offered", "remote-canvas")
    path = "/" + "".join(match.groups())
    tail = screen[match.end() :].lstrip()
    if not tail.startswith("Canvas port"):
        return path, None
    port = re.match(r"Canvas port ([1-9][0-9]{0,4})(?!\S)", tail)
    if not port or int(port[1]) > 65535:
        raise RexJobRefused("rex_canvas_invalid_target", "remote-canvas")
    return path, int(port[1])


def _endpoint_line(pipe, timeout=8):
    deadline = time.monotonic() + timeout
    data = bytearray()
    while len(data) < 1024:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([pipe], [], [], remaining)[0]:
            raise RexJobRefused("rex_canvas_forward_timeout", "remote-canvas")
        chunk = os.read(pipe.fileno(), 1024 - len(data))
        if not chunk:
            break
        data.extend(chunk)
        if b"\n" in data:
            return data.split(b"\n", 1)[0].decode("ascii").strip()
    raise RexJobRefused("rex_canvas_grant_refused", "remote-canvas")


def forward(run, *, server, session, block, url_only=False):
    # Resolve the block inside the explicitly routed session. An arbitrary port or
    # URL may never replace the block selected by the operator.
    for value, kind in ((session, "session"), (block, "block")):
        prefix, _, tail = value.partition(":")
        if prefix != kind or not re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", tail
        ):
            raise RexJobRefused("rex_canvas_invalid_target", "remote-canvas")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
    }
    rex = ["rex", "--autostart=false", "-S", server]

    def read(*args):
        return subprocess.check_output([*rex, *args], env=env, timeout=LIMITS.rex_remote_block_call_timeout_seconds)

    try:
        blocks = json.loads(
            read("api", "call", "-s", session, "session.list_blocks", "{}")
        )["blocks"]
        if not any(row["block_id"] == block for row in blocks):
            raise RexJobRefused("rex_canvas_not_owned", "remote-canvas")
        # format returns the current screen. The capability is offered only after
        # the operator presses t inside this read-only evidence pane.
        formatted = json.loads(
            read(
                "block",
                "call",
                "-s",
                session,
                "-b",
                block,
                "format",
                json.dumps({"format": "text"}),
            )
        )
        screen = formatted["content"]
        path, port = _offer(screen)
        target = block if port is None else f"127.0.0.1:{port}"
        with subprocess.Popen(
            [*rex, "forward", "open", "-s", session, "--url-only", target],
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        ) as tunnel:
            try:
                endpoint = urlsplit(_endpoint_line(tunnel.stdout))
                if (
                    endpoint.scheme != "http"
                    or endpoint.hostname not in {"127.0.0.1", "::1", "localhost"}
                    or endpoint.username is not None
                    or endpoint.path not in {"", "/"}
                    or endpoint.query
                    or endpoint.fragment
                    or not endpoint.port
                    or not _check(endpoint, path, run)
                ):
                    raise RexJobRefused("rex_canvas_grant_refused", "remote-canvas")
                url = f"http://{endpoint.netloc}{path}"
                if url_only:
                    print(url, flush=True)
                elif not webbrowser.open(url):
                    raise RexJobRefused(
                        "rex_canvas_browser_unavailable", "remote-canvas"
                    )
                while tunnel.poll() is None:
                    try:
                        tunnel.wait(timeout=LIMITS.rex_remote_canvas_recheck_seconds)
                    except subprocess.TimeoutExpired:
                        if not _check(endpoint, path, run):
                            break
            finally:
                tunnel.terminate()
                try:
                    tunnel.wait(timeout=LIMITS.rex_remote_canvas_tunnel_exit_seconds)
                except subprocess.TimeoutExpired:
                    tunnel.kill()
    except RexJobRefused:
        raise
    except (
        OSError,
        ValueError,
        TypeError,
        subprocess.SubprocessError,
        KeyError,
    ) as error:
        raise RexJobRefused("rex_canvas_route_unavailable", "remote-canvas") from error
