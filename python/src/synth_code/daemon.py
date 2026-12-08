"""Resolve the verified packaged executable and its matching adapter interpreter.

``synth-code-daemon [--source-runtime PATH] STATE TARGET``. A checkout without a
wheel names its runtime explicitly with ``--source-runtime``; otherwise only the
manifest-verified ``synth_code/native/synth-code-runtime`` is executed.
"""

import os
import sys
from pathlib import Path

from .native import (
    NativeRuntime,
    NativeRuntimeRefused,
    installed_runtime,
    source_runtime,
)
from .panel_request import STATE_ENV

SOURCE_RUNTIME_FLAG = "--source-runtime"


def select_runtime(arguments: list[str]) -> tuple[NativeRuntime, list[str]]:
    if arguments[:1] == [SOURCE_RUNTIME_FLAG]:
        if len(arguments) < 2:
            raise NativeRuntimeRefused("native_runtime_missing", Path(SOURCE_RUNTIME_FLAG))
        return source_runtime(Path(arguments[1])), arguments[2:]
    return installed_runtime(), arguments


def main():
    try:
        runtime, arguments = select_runtime(sys.argv[1:])
    except NativeRuntimeRefused as refusal:
        raise SystemExit(str(refusal)) from refusal
    if len(arguments) == 2:
        os.environ[STATE_ENV] = str(Path(arguments[0]).resolve(strict=True))
    os.environ["SYNTH_CODE_PROVIDER_PYTHON"] = sys.executable
    os.execv(runtime.path, [str(runtime.path), *arguments])
