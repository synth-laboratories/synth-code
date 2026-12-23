"""One owner-enabled Portal. Two captures can accompany their original tool results."""

import base64
import hashlib
import json
import os
import socket
from pathlib import Path

HOSTS = ("rex", "swift", "web")
MAX_REPLY = 3 * 1024 * 1024
MOUNT = "agent-vision"


def endpoint(state, run, name):
    key = hashlib.sha256(f"{run}\0{name}".encode()).hexdigest()[:24]
    return Path(state) / ("pv-" + key)


def ticket(items):
    """Only a matching, completed, immediately preceding frame can ask for pixels."""
    if len(items) < 2:
        return None
    call, result = items[-2:]
    if (
        call.get("type") != "function_call"
        or call.get("name") != "portal"
        or result.get("type") != "function_call_output"
        or not call.get("call_id")
        or result.get("call_id") != call["call_id"]
    ):
        return None
    try:
        op = json.loads(json.loads(call["arguments"])["request_json"])
        if (
            op.get("op") != "frame"
            or op.get("mount") != MOUNT
            or not op["name"].startswith("agent-")
        ):
            return None
        output = json.loads(result["output"])
        if output.get("status") != "complete":
            return None
        f = output["output"]
        return {
            "name": op["name"],
            "revision": f["revision"],
            "digest": f["digest"],
            "page": f["ids"][f["index"]],
        }
    except (
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        ValueError,
        RecursionError,
    ):
        return None


def fetch(path, request):
    from ..panel_screenshot import validate_png_bytes

    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(25)
        sock.connect(str(path))
        sock.sendall(json.dumps(request).encode() + b"\n")
        with sock.makefile("rb") as stream:
            raw = stream.readline(MAX_REPLY + 1)
    if len(raw) > MAX_REPLY:
        raise ValueError("vision_reply_limit")
    reply = json.loads(raw)
    if reply.get("ticket") != request:
        raise ValueError("vision_mismatch")
    content = []
    for host in HOSTS:
        image = reply["images"][host]
        data = base64.b64decode(image, validate=True)
        width, height = validate_png_bytes(data)
        if not (1 <= width <= 4096 and 1 <= height <= 4096):
            raise ValueError("vision_dimensions")
        label = host
        if host == "rex":
            label = {
                "native": "Native Rex pane screenshot",
                "html": "Rex terminal HTML capture",
            }[reply["rex"]]
        content.extend(
            [
                {"type": "input_text", "text": f"{label} · {width} × {height}"},
                {"type": "input_image", "image_url": "data:image/png;base64," + image},
            ]
        )
    return content


def attach(step, body):
    if step.get("role") != "core":
        return
    from ..panel_request import STATE_ENV

    state = os.environ.get(STATE_ENV)
    if not state:
        return
    identity = step["identity"].rsplit("/", 2)
    if len(identity) not in (2, 3):
        return
    for tool in body.get("tools", []):
        if tool.get("name") == "portal":
            tool["description"] += (
                ' For owner-enabled visual review use {"op":"frame","name":"agent-demo","mount":"agent-vision"}'
                " with your own draft name. Inspect the attached Rex cell capture, Swift and Web images,"
                " patch at the observed revision and request another frame to verify. "
                "If images are unavailable, report that. Never infer appearance from frame JSON."
            )
    items = body["input"]
    remaining = 2
    for i in range(len(items) - 1, 0, -1):
        request = ticket(items[i - 1 : i + 1])
        if not request:
            continue
        request.update(
            turn=identity[-1], call=items[i]["call_id"], fresh=i == len(items) - 1
        )
        path = endpoint(state, identity[-2], request["name"])
        result = items[i]
        try:
            images = fetch(path, request)
        except (
            OSError,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            RecursionError,
        ):
            if request["fresh"]:
                result["output"] = json.dumps(
                    {"frame": result["output"], "vision": "unavailable"}
                )
        else:
            result["output"] = [
                {"type": "input_text", "text": result["output"]},
                *images,
            ]
        remaining -= 1
        if not remaining:
            break
