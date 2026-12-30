"""Verify an installed public wheel in an isolated interpreter."""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path

expected_runtime, gated, absent = sys.argv[1], json.loads(sys.argv[2]), json.loads(sys.argv[3])
base_commands = json.loads(sys.argv[4])
expected_version = sys.argv[5]
expected_packs = set(json.loads(sys.argv[6]))
producer_python = sys.argv[7]
expected_channel = sys.argv[8] if len(sys.argv) > 8 else "stable"
cli = str(Path(sys.executable).parent / "synth-code")
checks = []

def record(name, passed, detail):
    checks.append({"name": name, "passed": bool(passed), "detail": str(detail)[-400:]})

def run(*args):
    return subprocess.run([cli, *args], capture_output=True, text=True, timeout=60, check=False)

def crashed(stderr):
    return any(word in stderr for word in ("Traceback", "ImportError", "ModuleNotFoundError"))

def typed_refusal(stderr):
    lines = stderr.strip().splitlines()
    try:
        return isinstance(json.loads(lines[-1])["error"]["code"], str)
    except (IndexError, ValueError, KeyError, TypeError):
        return False

done = run("--version")
record("version", done.returncode == 0 and done.stdout.strip() == f"Synth Code {expected_version} · {expected_channel}",
       f"exit={done.returncode} {done.stdout.strip()}")
done = run("--help")
record("help", done.returncode == 0 and "Traceback" not in done.stderr, f"exit={done.returncode}")
for command, arguments in gated:
    done = run(command, *arguments)
    ok = done.returncode == 2 and "edition_unavailable" in done.stderr and "Traceback" not in done.stderr
    record("gated:" + command, ok, f"exit={done.returncode} stderr={done.stderr.strip()}")
for module in absent:
    name = "synth_code." + module
    spec = importlib.util.find_spec(name)
    record("absent:" + name, spec is None, "absent" if spec is None else f"found {spec.origin}")
signin_failures = []
for name in ("synth_ai", "mcp", "synth_code.account", "synth_code.oauth", "synth_code.shoal"):
    try:
        importlib.import_module(name)
    except Exception as error:  # noqa: BLE001 - report every import failure to the producer
        signin_failures.append(f"{name}: {type(error).__name__}: {error}")
record("base:signin_modules_import", not signin_failures, "; ".join(signin_failures) or "all imported")
import importlib
import pkgutil

import synth_code


def check_base_imports(module_names, requirements):
    failures = []
    optional_boundary = False
    for name in module_names:
        try:
            importlib.import_module("synth_code." + name)
        except Exception as error:  # noqa: BLE001 - report every import failure to the producer
            if name == "dspy_callback" and isinstance(error, ModuleNotFoundError) and error.name == "dspy":
                optional_boundary = True
            elif (name == "release_verifier" and isinstance(error, ModuleNotFoundError)
                  and error.name == "pypi_attestations"):
                continue  # release_check runs it as a script, in an environment of its own
            else:
                failures.append(f"{name}: {type(error).__name__}: {error}")
    declared_in_base = any(
        re.match(r"(?i)^\s*dspy(?=\s|[<>=~!;\[@]|$)", requirement)
        and not re.fullmatch(r"\s*extra\s*==\s*['\"][\w.-]+['\"]\s*", requirement.partition(";")[2])
        for requirement in requirements
    )
    available = importlib.util.find_spec("dspy") is not None
    return failures, (optional_boundary, declared_in_base, available)

failures, (optional_boundary, dspy_declared_in_base, dspy_available) = check_base_imports(
    (item.name for item in pkgutil.iter_modules(synth_code.__path__)),
    distribution("synth-code").requires or (),
)
record("base:import_all_modules", not failures, "; ".join(failures) or "all base modules imported")
record("base:dspy_optional", optional_boundary and not dspy_declared_in_base and not dspy_available,
       f"callback refused only missing DSPy={optional_boundary}; declared in base={dspy_declared_in_base}; installed={dspy_available}")
producer = subprocess.run(
    [producer_python, "-I", "-c", """
import os
from tempfile import TemporaryDirectory
from dspy.utils.callback import BaseCallback
from synth_code.dspy_callback import CompilationTrace

with TemporaryDirectory(dir=os.environ["HOME"]) as path:
    with CompilationTrace(path, program="public wheel smoke") as trace:
        assert isinstance(trace, BaseCallback)
"""],
    capture_output=True, text=True, timeout=60,
    check=False,
)
record("producer:dspy_callback", producer.returncode == 0,
       f"exit={producer.returncode} {producer.stderr.strip()}")
from synth_code_plugins._sdk.discovery import bundled_entries

try:
    packs = {entry.name: entry.load().manifest.id
             for entry in bundled_entries("synth_code.bundled_packs")}
except (ImportError, LookupError, ValueError) as error:
    record("base:bundled_packs", False, f"{type(error).__name__}: {error}")
else:
    record("base:bundled_packs", packs == {pack: pack for pack in expected_packs}, packs)
allowed_codex_modules = frozenset(['codex_agent', 'codex_sub', 'codex_talk', 'codex_turn_notes'])
codex_found = [p.name for p in Path(sys.executable).parent.iterdir() if "codex" in p.name.lower()]
codex_found += ["synth_code." + item.name for item in pkgutil.iter_modules(synth_code.__path__)
                if ("codex" in item.name and item.name not in allowed_codex_modules)
                or item.name == "chatgpt_login"]
codex_found += [f"{ep.group}:{ep.name}={ep.value}" for ep in distribution("synth-code").entry_points
                if "codex" in (ep.name + ep.value).lower()]
done = run("--help")
codex_found += ["help:codex"] if "codex" in done.stdout.lower() else []
record("absent:codex", not codex_found, f"found={codex_found}" if codex_found else "absent")
scratch = Path(os.environ["HOME"]) / "base-install"
(scratch / "state").mkdir(mode=0o700, parents=True, exist_ok=True)
(scratch / "state").chmod(0o700)
(scratch / "workspace").mkdir(parents=True, exist_ok=True)
for name, arguments in base_commands:
    try:
        done = run("--state", str(scratch / "state"), "--workspace", str(scratch / "workspace"), *arguments)
    except subprocess.TimeoutExpired:
        record("base:" + name, False, "timeout")
        continue
    # login --help must work outright: sign-in ships in the base install, so no refusal.
    refused_ok = name != "login-help" and typed_refusal(done.stderr)
    ok = not crashed(done.stderr) and (done.returncode == 0 or refused_ok)
    record("base:" + name, ok, f"exit={done.returncode} stderr={done.stderr.strip()}")
(scratch / "norun").mkdir(mode=0o700, parents=True, exist_ok=True)
done = run("--state", str(scratch / "norun"), "--workspace", str(scratch / "workspace"), "describe")
try:
    norun_code = json.loads(done.stderr.strip().splitlines()[-1])["error"]["code"]
except (IndexError, ValueError, KeyError, TypeError):
    norun_code = None
record("base:describe_no_runtime",
       done.returncode == 2 and not crashed(done.stderr) and norun_code == "runtime_not_running",
       f"exit={done.returncode} stderr={done.stderr.strip()}")
import time

runtime = Path(importlib.util.find_spec("synth_code").origin).parent / "native" / "synth-code-runtime"
home = Path(os.environ["HOME"])
with (scratch / "daemon.log").open("wb") as sink:
    daemon = subprocess.Popen(
        [str(runtime), str(scratch / "state"), str(scratch / "workspace")],
        cwd=scratch / "workspace", stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
        env={"HOME": str(home), "PATH": str(home), "CODEX_HOME": str(home / ".codex")},
    )
deadline = time.monotonic() + 6
while time.monotonic() < deadline and daemon.poll() is None and not (scratch / "state" / "agent.sock").is_socket():
    time.sleep(0.05)
bound = (scratch / "state" / "agent.sock").is_socket()
record("base:daemon_start", bound, "socket bound" if bound else (scratch / "daemon.log").read_text()[-400:])
if bound:
    done = run("--state", str(scratch / "state"), "--workspace", str(scratch / "workspace"), "describe")
    ok = not crashed(done.stderr) and (done.returncode == 0 or typed_refusal(done.stderr))
    record("base:describe", ok, f"exit={done.returncode} stderr={done.stderr.strip()}")
    from synth_code.client import Client, Rejected
    try:
        with Client(scratch / "state", "public-ui-smoke") as client:
            client.send("start")
            before = client.send("snapshot")["agent_ui"]
            revision = before["revision"]
            replies = []
            for expected in (revision + 1, revision):
                try:
                    client.send("agent_ui_owner", action="accept", expected_revision=expected)
                except Rejected as error:
                    replies.append((error.refusal or {}).get("code"))
                else:
                    replies.append("accepted")
            after = client.send("snapshot")["agent_ui"]
            expected = ["ui_revision_conflict", "ui_confirmation_missing"]
            record("base:native_agent_ui", before == after and replies == expected
                   and {"agent_ui", "agent_ui_views"} <= set(client.capabilities),
                   {"revision": revision, "replies": replies, "unchanged": before == after})
    except (ConnectionError, KeyError, Rejected) as error:
        record("base:native_agent_ui", False, f"{type(error).__name__}: {error}")
else:
    record("base:describe", False, "daemon not started")
    record("base:native_agent_ui", False, "daemon not started")
daemon.terminate()
try:
    daemon.wait(timeout=5)
    record("base:daemon_stop", True, f"exit={daemon.returncode}")
except subprocess.TimeoutExpired:
    daemon.kill()
    daemon.wait(timeout=5)
    record("base:daemon_stop", False, "terminate timed out; killed")
from synth_code.edition import BUILD_EDITION, Edition

record("build_edition_public", BUILD_EDITION is Edition.PUBLIC, BUILD_EDITION.value)
native = Path(importlib.util.find_spec("synth_code").origin).parent / "native"
manifest = json.loads((native / "manifest.json").read_text())
installed = hashlib.sha256((native / "synth-code-runtime").read_bytes()).hexdigest()
record("native_manifest_sha", manifest.get("sha256") == installed == expected_runtime,
       f"manifest={manifest.get('sha256')} installed={installed} expected={expected_runtime}")
print(json.dumps({"checks": checks}))
