"""Owner-side renderer. Executables and output paths never come from tool arguments."""

import base64
import hashlib
import json
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..panel_screenshot import PanelScreenshotError, validate_png_bytes
from . import web
from .hosts import glyph
from .native_rex import pane
from .vision import HOSTS, endpoint


def run(*args, data=None, timeout=5):
    return subprocess.run(
        args,
        input=data,
        capture_output=True,
        check=True,
        timeout=timeout,
    ).stdout


def terminal(rex, root, frame):
    # Only the terminal's isolated active screen is eligible, never another pane.
    source = root / "display"
    source.write_text(json.dumps(frame))
    session = json.loads(
        run(
            rex,
            "session",
            "new",
            "--cwd",
            root,
            "--json",
            "--shell=none",
            "--",
            sys.executable,
            "-I",
            "-m",
            "synth_code.portals.capture",
            source,
        )
    )
    sid = session["session_id"]
    try:
        block = session["initial_windows"][0]["block_ids"][0]
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            html = run(
                rex, "capture", "-s", sid, "-b", block, "--format", "html", "--trim"
            ).decode()
            if frame["digest"][:12] in html:
                return (
                    "<meta charset=utf-8><style>body{background:#151619;color:#eee;font-size:17px;padding:14px}</style>"
                    + html
                )
            time.sleep(0.05)
        raise TimeoutError("rex_frame")
    finally:
        run(rex, "session", "kill", sid)


def capture(frame, root, swift, rex, chrome, node, native=None):
    encoded = (json.dumps(frame, ensure_ascii=False) + "\n").encode()
    run(swift, "--snapshot", root / "swift.png", data=encoded, timeout=8)
    if native:
        native(frame, root / "rex.png")
    else:
        (root / "rex.html").write_text(terminal(rex, root, frame))
    (root / "web.html").write_text(web.STYLE + "<main>" + web.render(frame) + "</main>")
    run(node, Path(__file__).with_suffix(".cjs"), chrome, root, timeout=15)
    images = {}
    for host in HOSTS:
        data = (root / (host + ".png")).read_bytes()
        validate_png_bytes(data)
        images[host] = base64.b64encode(data).decode()
    return images


def current(portal, request):
    if request["name"] != portal.name:
        raise ValueError("wrong_portal")
    frame = portal.frame()
    if (frame["revision"], frame["digest"]) != (request["revision"], request["digest"]):
        raise ValueError("stale_frame")
    index = frame["ids"].index(request["page"])
    if index != frame["index"]:
        projected = portal.call(
            "project", rev=frame["revision"], pages=[request["page"]]
        )
        frame.update(index=index, blocks=projected["pages"][0]["blocks"])
    return frame


class History:
    """Cache exact receipts for comparison. Never generate an older observation on replay."""

    def __init__(self, limit):
        self.remaining = limit
        self.images = {}

    def resolve(self, request, render):
        key = json.dumps(
            {k: v for k, v in request.items() if k != "fresh"}, sort_keys=True
        )
        if key in self.images:
            return self.images[key], False
        if request["fresh"] is not True or not self.remaining:
            raise ValueError("capture_not_authorized")
        self.remaining -= 1
        images = render()
        if len(self.images) == 2:
            self.images.pop(next(iter(self.images)))
        self.images[key] = images
        return images, True


def stop(_signum, _frame):
    raise KeyboardInterrupt


def serve(portal, swift, rex, chrome, node, limit, native_rex=None, evidence=None):
    state = portal.client.state.resolve()
    path = endpoint(state, portal.client.run, portal.name)
    if not portal.name.startswith("agent-") or not 1 <= limit <= 32:
        raise ValueError("invalid_vision_scope")
    history = History(limit)

    def render(request):
        frame = current(portal, request)
        with tempfile.TemporaryDirectory(dir=state) as temp:
            images = capture(frame, Path(temp), swift, rex, chrome, node, native)
        current(portal, request)
        return images

    with (
        pane(state, rex, native_rex) as native,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        listener.bind(str(path))
        previous = signal.signal(signal.SIGTERM, stop)
        try:
            path.chmod(0o600)
            listener.listen(1)
            print("ready", flush=True)
            listener.settimeout(300)
            for _ in range(limit * 12):
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    try:
                        with conn.makefile("rb") as stream:
                            request = json.loads(stream.readline(1024))
                        images, new = history.resolve(
                            request, lambda request=request: render(request)
                        )
                        hashes = {
                            h: hashlib.sha256(base64.b64decode(v)).hexdigest()
                            for h, v in images.items()
                        }
                        mode = "native" if native else "html"
                        if new and evidence:
                            for host, value in images.items():
                                with (evidence / (hashes[host] + ".png")).open(
                                    "wb"
                                ) as file:
                                    file.write(base64.b64decode(value))
                        conn.sendall(
                            json.dumps(
                                {"ticket": request, "images": images, "rex": mode}
                            ).encode()
                            + b"\n"
                        )
                        print(
                            json.dumps(
                                {
                                    "ticket": request,
                                    "sha256": hashes,
                                    "new": new,
                                    "rex": mode,
                                }
                            ),
                            flush=True,
                        )
                    except (
                        OSError,
                        TypeError,
                        KeyError,
                        ValueError,
                        subprocess.SubprocessError,
                        PanelScreenshotError,
                        RecursionError,
                    ) as error:
                        print(
                            "capture refused",
                            type(error).__name__,
                            getattr(error, "returncode", None),
                            flush=True,
                        )
        except (KeyboardInterrupt, TimeoutError):
            return
        finally:
            signal.signal(signal.SIGTERM, previous)
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    import shutil

    from synth_code.terminal_output import visible_text

    frame = json.loads(Path(sys.argv[1]).read_text())
    width, height = shutil.get_terminal_size()
    lines = glyph(frame, width - 1).splitlines()[: height - 2]
    print("\033[2J\033[H" + visible_text("\n".join(lines) + "\n" + frame["digest"][:12]), flush=True)
    time.sleep(10)
