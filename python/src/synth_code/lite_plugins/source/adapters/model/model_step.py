"""One tool-free Synth Code provider step. No SDK or credentials here."""

from __future__ import annotations

from enum import StrEnum
import json
import os
from pathlib import Path
import subprocess
from typing import Any
import uuid

__all__ = [
    "EFFORTS", "PROVIDERS", "STAND_IN", "STAND_IN_SETTINGS", "ProviderCode", "exchange", "parse",
    "provider_python", "request", "step",
]

PROVIDERS = {"synth": "inkling-2-mini", "codex": "chatgpt-subscription"}
EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
STEP_SECONDS_MAX = 120
# A trial marked with this name was answered by a server on this machine, not by its model.
STAND_IN = "stand_in"
# Synth Code reads these two and then calls a server on this machine in place of Synth.
STAND_IN_SETTINGS = ("SYNTH_QUALIFY_TWIN", "SYNTH_QUALIFY_SHOAL_ORIGIN")
FAULT_CODE_CHARS_MAX = 64
ANSWER_DIRECTLY = "Answer the user directly. Return only your answer."
INSTALLED_PYTHON = ".local/share/synth-code/install/current/tools/synth-code/bin/python"


class ProviderCode(StrEnum):
    """Why a provider step returned no usable answer."""

    UNAVAILABLE = "provider_unavailable"
    REFUSED = "provider_refused"
    TIMED_OUT = "provider_timed_out"
    EXITED = "provider_exit"
    UNEXPECTED_RECEIPT = "unexpected_receipt"
    INCOMPLETE_RECEIPT = "incomplete_receipt"
    MISSING_ANSWER = "missing_answer"
    NOT_INSTALLED = "synth_code_unavailable"
    STAND_IN_RECEIPT = "stand_in_receipt"
    PROVIDER_RECEIPT = "provider_receipt_in_stand_in_trial"


def request(
    spec: dict[str, Any], prompt: str, *, instructions: str = ANSWER_DIRECTLY
) -> dict[str, Any]:
    frame = {
        "version": 3,
        "kind": "step",
        "provider": PROVIDERS[spec["provider"]],
        "role": "core",
        "identity": f"research/{uuid.uuid4().hex}",
        "step": 0,
        "model": spec["model"],
        "instructions": instructions,
        "input": [{"type": "message", "role": "user", "content": prompt}],
        "tools": [],
        # v0.0.4 requires auto for Core. The empty tool list grants no tools.
        "tool_choice": "auto",
        "parallel_tool_calls": False,
    }
    if "effort" in spec:
        frame["effort"] = spec["effort"]
    return frame


def is_final(message: Any) -> bool:
    return (
        isinstance(message, dict)
        and message.get("stream_final") is True
        and isinstance(message.get("text"), str)
    )


def token_counts(usage: Any) -> dict[str, int] | None:
    """Return the reported counts, or None when the provider reported none."""
    if not isinstance(usage, dict):
        return None
    names = ("input_tokens", "output_tokens", "total_tokens")
    counts = {name: usage[name] for name in names if type(usage.get(name)) is int}
    return {name: count for name, count in counts.items() if count >= 0} or None


def refusal(result: dict[str, Any]) -> str:
    fault = result.get("fault")
    code = fault.get("code") if isinstance(fault, dict) else None
    if isinstance(code, str) and code.isidentifier() and len(code) <= FAULT_CODE_CHARS_MAX:
        return "provider_" + code
    return ProviderCode.REFUSED


def parse(
    frame: dict[str, Any], stdout: str | bytes, *, stand_in: bool = False
) -> tuple[str, dict[str, int] | None]:
    lines = stdout.splitlines()
    if not lines:
        raise ValueError(ProviderCode.UNAVAILABLE)
    result = json.loads(lines[-1])
    if not isinstance(result, dict):
        raise ValueError(ProviderCode.REFUSED)
    if result.get("kind") != "step.receipt":
        raise ValueError(refusal(result))
    messages = result.get("messages")
    if (
        result.get("provider") != frame["provider"]
        or result.get("model") != frame["model"]
        or result.get("function_calls") != []
        or not isinstance(messages, list)
    ):
        raise ValueError(ProviderCode.UNEXPECTED_RECEIPT)
    if bool(result.get("fixture")) is not stand_in:
        raise ValueError(
            ProviderCode.PROVIDER_RECEIPT if stand_in else ProviderCode.STAND_IN_RECEIPT
        )
    if not all(is_final(message) for message in messages):
        raise ValueError(ProviderCode.INCOMPLETE_RECEIPT)
    text = "\n".join(m["text"] for m in messages if m.get("phase") == "final")
    if not text.strip():
        raise ValueError(ProviderCode.MISSING_ANSWER)
    return text, token_counts(result.get("usage"))


def exchange(command: list[str], frame: dict[str, Any]) -> bytes:
    # Shoal watches for hangup. Retain a writer through the final receipt.
    with subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        if process.stdin is None:
            raise ValueError(ProviderCode.UNAVAILABLE)
        with os.fdopen(os.dup(process.stdin.fileno()), "wb"):
            try:
                body = json.dumps(frame).encode() + b"\n"
                stdout, _ = process.communicate(body, timeout=STEP_SECONDS_MAX)
            except subprocess.TimeoutExpired as error:
                process.kill()
                process.wait()
                raise ValueError(ProviderCode.TIMED_OUT) from error
            except BaseException:
                process.kill()
                process.wait()
                raise
        if process.returncode:
            raise ValueError(ProviderCode.EXITED)
        return stdout


def provider_python() -> Path:
    return Path(os.environ.get("SYNTH_CODE_PYTHON", Path.home() / INSTALLED_PYTHON))


def step(
    spec: dict[str, Any],
    prompt: str,
    *,
    instructions: str = ANSWER_DIRECTLY,
    stand_in: bool = False,
) -> tuple[str, dict[str, int] | None]:
    """Ask the installed Synth Code provider once and return its text and token counts."""
    python = provider_python()
    if not python.is_absolute() or not python.is_file():
        raise ValueError(ProviderCode.NOT_INSTALLED)
    frame = request(spec, prompt, instructions=instructions)
    stdout = exchange([str(python), "-I", "-B", "-m", "synth_code.provider"], frame)
    return parse(frame, stdout, stand_in=stand_in)
