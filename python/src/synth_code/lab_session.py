"""One model request of a session that was made from a package: it may hold the package's text and the session's own work,
and nothing else (SUB-1534).

Actor: the agent on the lab's model. Operation: one request, the first or a later one. Resource: the project. Authority:
the person's yes to exactly this package, which the runtime names in :data:`FIELD`. The yes sets aside the project's own
label for this package and this model alone, so `model_request.admit_package` looks at the package again each time.

The runtime says which project and package a session has. What this file checks is the form: the instructions of a lab
session with the task, the tools of the box, results of calls to those tools, and words. A result of another tool, a
picture, a note or text of another project is refused, not taken out. `outgoing.hold_to` then keeps what is added after
this check, by the adapter or a plugin, from leaving. Whether a result of a box tool came from the box is the runtime's
word (`src/agent_box/tools.rs`), and the person can type or paste anything: known shapes of keys are refused there.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Final

from . import lab_package_approvals, model_access, outgoing
from .lab_package import Package, PackageCode, PackageRefused
from .lab_package_check import clean
from .model_access import Route
from .model_request import RequestRefused, admit_package
from .project_rules import Label
from .share_check import Piece

__all__ = ("FIELD", "NOT_OF_THE_PACKAGE", "admit", "before_sending", "instructions")

FIELD: Final = "lab_package"
NOT_OF_THE_PACKAGE: Final = "not_of_the_package"
_TEXT_PARTS: Final = frozenset({"input_text", "output_text"})
_SPOKEN: Final = frozenset({"user", "assistant"})
_PLAIN: Final = frozenset({"type", "role", "content", "id", "call_id", "name", "arguments", "output", "status"})


@cache
def _form() -> Mapping[str, Any]:
    return json.loads(files("synth_code").joinpath("schema/lab_session.json").read_text("utf-8"))


def instructions(package: Package) -> str:
    """What the lab's agent reads first. The runtime writes the same text."""
    protected = [file.path for file in package.files if file.protected]
    kept = f"\n\nProtected files: {', '.join(protected)}" if protected else ""
    return f"{_form()['instructions']}{kept}\n\nThe task:\n{package.task}"


def _refuse(cause: str) -> RequestRefused:
    return RequestRefused(NOT_OF_THE_PACKAGE, f"{cause}, which is not in the package. Nothing was sent")


def _texts(content: object) -> list[str]:
    """The texts of one message or result. A picture or a file is none."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list) or not all(
            isinstance(part, dict) and part.get("type") in _TEXT_PARTS and set(part) <= {"type", "text"} and isinstance(part.get("text"), str)
            for part in content):
        raise _refuse("The request holds something that is not text")
    return [part["text"] for part in content]


def _spoken(items: Iterable[object], tools: frozenset[str]) -> list[str]:
    """What the person wrote, after each item of the conversation was found to be one that a lab session can have."""
    said, calls = [], set()
    for item in items:
        if not isinstance(item, dict) or not set(item) <= _PLAIN:
            raise _refuse("The conversation holds an item of an unknown form")
        match item.get("type"):
            case "message" if item.get("role") in _SPOKEN:
                texts = _texts(item.get("content"))
                said += texts if item["role"] == "user" else []
            case "function_call" if item.get("name") in tools and isinstance(item.get("arguments"), str):
                calls.add(item.get("call_id"))
            case "function_call" | "function_call_output" if item.get("call_id") not in calls:
                raise _refuse("The conversation holds a tool that is not one of the box")
            case "function_call_output":
                _texts(item.get("output"))
            case _:
                raise _refuse("The conversation holds an item of an unknown form")
    return said


def before_sending(project: Path, owner: Mapping[str, Any], routes: tuple[Route, ...]) -> None:
    """Refuse a message that would be lost, before a client sends it. The project's rule decides, or in a session that was
    made from a package the person's yes to that package. `admit` decides again at the request."""
    if (digest := (owner.get("agent_box") or {}).get("approved")) is None:
        model_access.require(project, routes)
        return
    package = lab_package_approvals.require(project, digest)
    if other := [route for route in routes if route != package.lab]:
        raise PackageRefused(PackageCode.LAB, "package_request", f"The package is for {package.lab.label}, not for {other[0].label}")


def admit(project: Path, route: Route, request: Mapping[str, Any]) -> None:
    """Let REQUEST go to ROUTE for the package that it names, and note it. Raises RequestRefused."""
    def allowed(package: Package) -> None:
        tools, offered = frozenset(_form()["tools"]), request.get("tools") or []
        if request.get("role") != "core" or not all(isinstance(tool, dict) and tool.get("name") in tools for tool in offered):
            raise _refuse("The request offers a tool or an agent")
        if request.get("read_projects"):
            raise _refuse("The conversation holds text of another project")
        if Label[str(request.get("session_label", "public")).upper()] > package.label:
            raise _refuse("The session read a file with a stricter label")
        if request.get("instructions") != instructions(package):
            raise _refuse("The request has other instructions")
        said = _spoken(request.get("input") or (), tools)
        try:
            clean(package.project, tuple(Piece("Your message", text.encode()) for text in said))
        except PackageRefused as refused:
            raise RequestRefused(refused.code.value, refused.cause) from refused

    try:
        admit_package(project, route, str(request[FIELD]), allowed)
    except KeyError as error:
        raise _refuse("The label of this session is not known") from error
    outgoing.hold_to((request.get("instructions"), request.get("input"), request.get("tools")))
