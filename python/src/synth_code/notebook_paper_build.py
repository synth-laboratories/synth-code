"""Explicit confined TeX builds and revision-bound SyncTeX navigation."""

from __future__ import annotations

import base64
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time
import unicodedata
from collections.abc import Iterable
from pathlib import Path

from .limits import LIMITS
from .notebook_limited import cut_text
from .notebook_paper import (
    PaperError,
    _private_json,
    _read_json,
    canonical,
    digest,
    directory,
    inspect,
    manuscript_checks,
    relative,
    require_id,
    scan,
)
from .notebook_paper_approval import unapproved
from .notebook_paper_log import (
    TRANSCRIPT_ENVIRONMENT,
    missing_inputs,
    read_transcript,
    recorded_source,
    source_names,
)
from .notebook_project import NotebookProject

__all__ = ["ALLOWED_ENGINES", "detect_engines", "dispatch", "select_engine", "tool_version", "validate_tex_path"]

ALLOWED_ENGINES = ("pdflatex", "xelatex", "lualatex")
_SANDBOX = Path("/usr/bin/sandbox-exec")
_JOB = "notebook-paper"
# Latexmk must not read the person's settings, and SyncTeX has no flag for its version.
_VERSION_ARGUMENTS = {"latexmk": ["-norc", "-version"], "synctex": ["help"]}
_LIMIT = LIMITS.notebook_paper_build_limit
_FILE_LIMIT = LIMITS.notebook_paper_build_file_limit
_PROFILE = """
(version 1)
(deny default)
(allow process-exec (literal (param "exe")))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read*
  (subpath "/System") (subpath "/usr/lib")
  (subpath (param "toolchain")) (subpath (param "stage"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write* (subpath (param "stage")) (literal "/dev/null"))
"""

# The trusted supervisor enforces the process and disk budget even if its
# invoking request process disappears. Project TeX never starts this supervisor.
_GUARDIAN = r"""
import os, resource, signal, stat, subprocess, sys, time
parent = int(sys.argv[1])
deadline = time.monotonic() + float(sys.argv[2])
stage = sys.argv[3]
resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[4]),) * 2)
resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
child = subprocess.Popen(sys.argv[5:], close_fds=True)
def oversized():
    count = total = 0
    for root, directories, files in os.walk(stage, followlinks=False):
        count += len(directories) + len(files)
        if count > 2048:
            return True
        for name in files:
            try:
                info = os.lstat(os.path.join(root, name))
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
            if total > 128 * 1024 * 1024:
                return True
    return False
while child.poll() is None:
    if os.getppid() != parent or time.monotonic() >= deadline or oversized():
        os.killpg(os.getpgrp(), signal.SIGKILL)
    time.sleep(0.05)
sys.exit(child.returncode if child.returncode >= 0 else 128 - child.returncode)
"""


def select_engine(params: dict) -> str:
    """Validate explicit TeX engine choice against closed allowlist; never honor TeX comments."""
    raw = params.get("engine")
    if raw is None:
        return "pdflatex"
    if not isinstance(raw, str) or raw not in ALLOWED_ENGINES:
        raise PaperError(f"unsupported TeX engine: {raw!r}")
    return raw


def _probe_binary_version(path: Path, bin_directory: Path, args: list[str]) -> str | None:
    try:
        proc = subprocess.run(
            [str(path), *args],
            cwd="/",
            env={"PATH": str(bin_directory)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=LIMITS.notebook_tool_version_seconds,
            close_fds=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return cut_text(text.splitlines()[0], LIMITS.notebook_tool_version_chars) if text else None


def detect_engines(*, probe: bool = True) -> dict:
    """Detect locally installed allowlisted TeX engines without executing user code."""
    root = os.environ.get("SYNTH_NOTEBOOK_TEX_ROOT")
    binary = os.environ.get("SYNTH_NOTEBOOK_TEX_BIN")
    engines: dict[str, dict] = {
        name: {"available": False, "path": None, "version": None} for name in ALLOWED_ENGINES
    }
    latexmk_info: dict[str, object] = {"available": False, "path": None, "version": None}
    if not root or not binary:
        return {
            "available": False,
            "default_engine": "pdflatex",
            "allowed_engines": list(ALLOWED_ENGINES),
            "toolchain": None,
            "engines": engines,
            "latexmk": latexmk_info,
        }
    installation = Path(root)
    bin_directory = Path(binary)
    if not installation.is_absolute() or not bin_directory.is_absolute():
        return {
            "available": False,
            "default_engine": "pdflatex",
            "allowed_engines": list(ALLOWED_ENGINES),
            "toolchain": None,
            "engines": engines,
            "latexmk": latexmk_info,
        }
    try:
        installation = installation.resolve(strict=True)
        bin_directory = bin_directory.resolve(strict=True)
    except OSError:
        return {
            "available": False,
            "default_engine": "pdflatex",
            "allowed_engines": list(ALLOWED_ENGINES),
            "toolchain": None,
            "engines": engines,
            "latexmk": latexmk_info,
        }

    def inspect_bin(name: str, ver_args: list[str]) -> dict:
        candidate = bin_directory / name
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            return {"available": False, "path": None, "version": None}
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return {"available": False, "path": None, "version": None}
        if not resolved.is_relative_to(installation):
            return {"available": False, "path": None, "version": None}
        version = _probe_binary_version(candidate, bin_directory, ver_args) if probe else None
        return {"available": True, "path": str(candidate), "version": version}

    for name in ALLOWED_ENGINES:
        engines[name] = inspect_bin(name, ["--version"])
    latexmk_info = inspect_bin("latexmk", ["-norc", "-version"])
    sandbox_ok = sys.platform == "darwin" and _SANDBOX.is_file()
    any_ready = bool(latexmk_info["available"]) and sandbox_ok and any(
        info["available"] for info in engines.values()
    )
    return {
        "available": any_ready,
        "default_engine": "pdflatex",
        "allowed_engines": list(ALLOWED_ENGINES),
        "toolchain": str(installation),
        "engines": engines,
        "latexmk": latexmk_info,
    }


def _tools(engine: str = "pdflatex") -> tuple[Path, dict[str, Path]]:
    if engine not in ALLOWED_ENGINES:
        raise PaperError(f"unsupported TeX engine: {engine!r}")
    root = os.environ.get("SYNTH_NOTEBOOK_TEX_ROOT")
    binary = os.environ.get("SYNTH_NOTEBOOK_TEX_BIN")
    if not root or not binary:
        raise PaperError("TeX Live toolchain is unavailable")
    installation = Path(root)
    bin_directory = Path(binary)
    if not installation.is_absolute() or not bin_directory.is_absolute():
        raise PaperError("absolute trusted TeX paths required")
    installation = installation.resolve(strict=True)
    bin_directory = bin_directory.resolve(strict=True)
    tools = {}
    for name in (engine, "bibtex", "synctex", "latexmk"):
        path = bin_directory / name
        if not path.is_file() or not os.access(path, os.X_OK):
            raise PaperError(f"tool unavailable: {name}")
        if not path.resolve().is_relative_to(installation):
            raise PaperError("TeX runtime escapes configured installation")
        tools[name] = path
    if engine == "xelatex":
        driver = bin_directory / "xdvipdfmx"
        if driver.is_file() and os.access(driver, os.X_OK) and driver.resolve().is_relative_to(installation):
            tools["xdvipdfmx"] = driver
    if sys.platform != "darwin" or not _SANDBOX.is_file():
        raise PaperError("confined TeX execution unavailable")
    return installation, tools


def _latexmk_args(engine: str, job: str, root: str) -> list[str]:
    if engine not in ALLOWED_ENGINES:
        raise PaperError(f"unsupported TeX engine: {engine!r}")
    common = f"{engine} -no-shell-escape -interaction=nonstopmode -file-line-error -halt-on-error -synctex=1 %O %S"
    if engine == "pdflatex":
        return ["-norc", "-pdf", "-bibtex", "-synctex=1", "-jobname=" + job, "-pdflatex=" + common, root]
    if engine == "xelatex":
        return ["-norc", "-xelatex", "-bibtex", "-synctex=1", "-jobname=" + job, "-xelatex=" + common, root]
    return ["-norc", "-lualatex", "-bibtex", "-synctex=1", "-jobname=" + job, "-lualatex=" + common, root]


def validate_tex_path(value: str) -> str:
    """Validate a TeX-relative path before staging or passing to latexmk."""
    path = relative(value)
    for part in path.split("/"):
        if not part or len(part) > 128 or part.startswith((".", "-")) or ".." in part:
            raise PaperError("unsafe TeX filename")
        first_cat = unicodedata.category(part[0])
        if first_cat[0] not in ("L", "N") and part[0] != "_":
            raise PaperError("unsafe TeX filename")
        for ch in part:
            if ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F:
                raise PaperError("unsafe TeX filename")
            if ch in ("_", ".", "-"):
                continue
            cat = unicodedata.category(ch)
            if cat[0] in ("L", "N") or cat in ("Mn", "Mc"):
                continue
            raise PaperError("unsafe TeX filename")
    return path


def unsafe_names(paths: Iterable[str]) -> list[str]:
    """Files a build refuses by name. The refusal itself carries no project path."""
    refused = []
    for path in paths:
        try:
            validate_tex_path(path)
        except PaperError:
            refused.append(path)
    return refused


def _inventory(project: NotebookProject) -> dict[str, str]:
    return {path: digest(data) for path, data in sorted(scan(project).items())}


def preview(project: NotebookProject, state: Path, params: dict) -> dict:
    snapshot = project.read()
    root = validate_tex_path(params["root"])
    build_id = require_id(params["id"])
    engine = select_engine(params)
    inputs = _inventory(project)
    for path in inputs:
        validate_tex_path(path)
    details = inspect(project, root)
    reachable = {root}
    # Unrelated draft roots may be incomplete. Only literal dependencies
    # reachable from the chosen manuscript are prerequisites.
    for _ in range(len(details["files"])):
        before = len(reachable)
        for ref in details["references"]:
            if ref["source"] in reachable:
                reachable.update(ref["matches"])
        if len(reachable) == before:
            break
    missing = [
        ref
        for ref in details["references"]
        if ref["state"] == "missing" and ref["source"] in reachable
    ]
    installation, tools = _tools(engine)
    if installation.is_relative_to(project.root) or project.root.is_relative_to(installation):
        raise PaperError("trusted TeX installation overlaps project")
    review = manuscript_checks(project, state, reachable, inputs)
    body = {
        "id": build_id,
        "project_id": snapshot.project_id,
        "root": root,
        "project_revision": snapshot.revision,
        "inputs": inputs,
        "claim_review": review,
        "engine": engine,
        "engine_hint": details["engine_hints"].get(root),
        "source_files": sorted(reachable),
        "toolchain": str(installation),
        "tools": {
            name: {"path": str(path), "sha256": digest(path.read_bytes())}
            for name, path in tools.items()
        },
        "missing": missing,
        "timeout_seconds": 90,
        "shell_escape": False,
    }
    return {**body, "approval_digest": digest(canonical(body))}


def _latexmk_sandbox_profile(
    engine_entry: Path,
    xdvipdfmx_binary: Path | None = None,
) -> tuple[str, list[str]]:
    """Build Seatbelt profile and extra -D params for latexmk using pre-resolve engine name."""
    profile = _PROFILE + """
(allow process-fork)
(allow process-exec (literal "/bin/sh") (literal "/bin/bash") (literal "/usr/bin/perl")
  (literal (param "engine")) (literal (param "bibtex")))
(allow file-read* (literal "/usr/bin/perl") (literal "/bin/sh") (literal "/bin/bash") (subpath "/usr/share") (subpath "/Library/Perl"))
"""
    extra_defs: list[str] = []
    if xdvipdfmx_binary is not None:
        profile += '(allow process-exec (literal (param "xdvipdfmx")))\n'
        extra_defs.extend(["-D", f"xdvipdfmx={xdvipdfmx_binary.resolve()}"])
    # Check selected allowlisted symlink name before .resolve() so MacTeX xelatex->xetex
    # and lualatex->luahbtex symlinks retain read-only system font access.
    if engine_entry.name in {"xelatex", "lualatex"} or engine_entry.resolve().name in {"xelatex", "lualatex"}:
        profile += '(allow file-read* (subpath "/System/Library/Fonts") (subpath "/Library/Fonts"))\n'
    return profile, extra_defs


def _search_paths(stage: Path, folder: Path) -> dict[str, str]:
    """TeX looks beside the main file, then from the project's top folder, then in the toolchain.

    The way up is relative: kpathsea would expand some characters of an absolute stage path.
    """
    if folder == stage:
        return {}
    up = "/".join([".."] * len(folder.relative_to(stage).parts))
    return dict.fromkeys(("TEXINPUTS", "BIBINPUTS", "BSTINPUTS", "LUAINPUTS"), f".:{up}:")


def _run(
    executable: Path,
    arguments: list[str],
    installation: Path,
    stage: Path,
    folder: Path,
    *,
    cancel: Path | None,
    deadline: float,
    engine_binary: Path | None = None,
    xdvipdfmx_binary: Path | None = None,
) -> tuple[int, str]:
    if cancel is not None and cancel.exists():
        raise PaperError("cancelled")

    profile = _PROFILE
    launched = executable
    engine_entry = engine_binary or (executable.parent / "pdflatex")
    selected_engine = engine_entry.resolve()
    extra_defs: list[str] = []
    if executable.name == "latexmk":
        # Invoke the trusted script under the system Perl interpreter. Latexmk
        # uses a shell for its fixed compiler commands. Permit only that
        # interpreter, shell and reviewed TeX executables.
        launched = Path("/usr/bin/perl")
        profile, extra_defs = _latexmk_sandbox_profile(engine_entry, xdvipdfmx_binary)
        arguments = [str(executable), *arguments]
    argv = [
        str(_SANDBOX),
        "-D",
        f"exe={launched.resolve()}",
        "-D",
        f"engine={selected_engine}",
        "-D",
        f"bibtex={(executable.parent / 'bibtex').resolve()}",
        "-D",
        f"toolchain={installation}",
        "-D",
        f"stage={stage}",
        *extra_defs,
        "-p",
        profile,
        str(launched),
        *arguments,
    ]
    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            _GUARDIAN,
            str(os.getpid()),
            str(max(0, deadline - time.monotonic())),
            str(stage),
            str(_FILE_LIMIT),
            *argv,
        ],
        cwd=folder,
        env={
            "HOME": str(stage),
            "TMPDIR": str(stage),
            "PATH": str(executable.parent),
            "openin_any": "p",
            "openout_any": "p",
            **TRANSCRIPT_ENVIRONMENT,
            **_search_paths(stage, folder),
            "TEXMFVAR": str(stage / "texmf-var"),
            "TEXMFCONFIG": str(stage / "texmf-config"),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
    output = bytearray()
    assert child.stdout is not None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                if cancel is not None and cancel.exists():
                    raise PaperError("cancelled")
                if time.monotonic() > deadline:
                    raise PaperError("TeX build timed out")
                if not selector.select(0.1):
                    continue
                chunk = os.read(child.stdout.fileno(), 65536)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > _LIMIT:
                    raise PaperError("TeX output limit")
        code = child.wait(timeout=LIMITS.notebook_child_stop_seconds)
        if code == -signal.SIGKILL:
            # The supervisor kills its whole group, itself included, at one of its two limits.
            raise PaperError(
                "TeX build timed out" if time.monotonic() >= deadline - 1 else "TeX output limit"
            )
        if code and any(
            item.is_file() and not item.is_symlink() and item.stat().st_size >= _FILE_LIMIT
            for item in folder.iterdir()
        ):
            raise PaperError("TeX file size limit")
        return code, output.decode("utf-8", errors="replace")
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=LIMITS.notebook_child_stop_seconds)
        child.stdout.close()


def tool_version(
    executable: Path,
    installation: Path,
    scratch: Path,
    *,
    deadline: float,
    cancel: Path | None = None,
    engine_binary: Path | None = None,
) -> tuple[int, str]:
    """What a TeX program says about its version, asked in the build's own sandbox."""
    arguments = _VERSION_ARGUMENTS.get(executable.name, ["--version"])
    return _run(executable, arguments, installation, scratch, scratch, cancel=cancel, deadline=deadline,
                engine_binary=engine_binary)


def _status(project: NotebookProject, receipt: dict) -> dict:
    try:
        stale = receipt["inputs"] != _inventory(project)
    except (PaperError, OSError, ValueError):
        stale = True
    return {**receipt, "stale": stale}


def build(project: NotebookProject, state: Path, params: dict) -> dict:
    selected = preview(project, state, params)
    if selected["approval_digest"] != params["approval_digest"]:
        raise PaperError("build preview stale")
    installation = Path(selected["toolchain"])
    if installation.is_relative_to(state) or state.is_relative_to(installation):
        raise PaperError("trusted TeX installation overlaps owner state")
    run = state / ("build-" + selected["id"])
    try:
        run.mkdir(mode=0o700)
    except FileExistsError:
        record = _read_json(run / "receipt.json")
        if record["approval_digest"] != selected["approval_digest"]:
            raise PaperError("build ID already used")
        return _status(project, record)
    stage = run / "stage"
    stage.mkdir(mode=0o700)
    receipt = {
        **selected,
        "state": "in_doubt",
        "started_at_ns": time.time_ns(),
        "diagnostics": [],
        "locations": [],
        "pdf": None,
    }
    _private_json(run / "receipt.json", receipt)
    try:
        inputs = scan(project)
        if {path: digest(raw) for path, raw in sorted(inputs.items())} != selected["inputs"]:
            raise PaperError("source bytes changed")
        for path, data in inputs.items():
            target = stage / validate_tex_path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        engine = selected["engine"]
        installation, tools = _tools(engine)
        # As for a person: TeX runs beside the main file and leaves its results there.
        root = stage / validate_tex_path(selected["root"])
        folder = root.parent
        if selected["missing"]:
            receipt["locations"].extend(
                item.to_dict() for item in missing_inputs(selected["missing"])
            )
            raise PaperError("unresolved TeX inputs")
        deadline = time.monotonic() + selected["timeout_seconds"]
        cancel = run / "cancel"
        if any(
            digest(path.read_bytes()) != selected["tools"].get(name, {}).get("sha256")
            for name, path in tools.items()
        ):
            raise PaperError("toolchain bytes changed")
        versions = {}
        for tool in (engine, "bibtex", "synctex", "latexmk"):
            code, version = tool_version(
                tools[tool], installation, stage, cancel=cancel, deadline=deadline, engine_binary=tools[engine],
            )
            # Some SyncTeX builds have no --version flag. Record their exact
            # observed response and exit code alongside executable identity.
            versions[tool] = {"exit": code, "output": cut_text(version, LIMITS.notebook_paper_tool_output_chars)}
        receipt["versions"] = versions
        # Latexmk is explicitly told to ignore all user/project RC files. Its
        # fixed engine command disables TeX shell escape even for imported TeX.
        args = _latexmk_args(engine, _JOB, root.name)
        code, text = _run(
            tools["latexmk"], args, installation, stage, folder, cancel=cancel, deadline=deadline,
            engine_binary=tools[engine], xdvipdfmx_binary=tools.get("xdvipdfmx"),
        )
        (run / "diagnostics.log").write_text(text)
        if code:
            raise PaperError(f"latexmk exited {code}")
        if any(
            (stage / path).is_symlink()
            or digest((stage / path).read_bytes()) != selected["inputs"][path]
            for path in inputs
        ):
            raise PaperError("compiler modified staged source")
        pdf = folder / (_JOB + ".pdf")
        content = read_artifact(pdf)
        if not content.startswith(b"%PDF-"):
            raise PaperError(f"toolchain wrote no PDF: {pdf.name}")
        mapping = read_artifact(pdf.with_suffix(".synctex.gz"))
        receipt.update(
            state="succeeded", pdf=str(pdf), pdf_sha256=digest(content), synctex_sha256=digest(mapping)
        )
    except (PaperError, OSError, subprocess.SubprocessError) as exc:
        receipt.update(
            state="cancelled" if str(exc) == "cancelled" else "failed", diagnostics=[str(exc)]
        )
    finally:
        raw_log: str | None = None
        if (run / "diagnostics.log").is_file():
            receipt["log"] = str(run / "diagnostics.log")
            # latexmk reports first-pass reference warnings even when a later
            # pass has resolved them. Keep its complete transcript on disk.
            final_log = (stage / selected["root"]).with_name(_JOB + ".log")
            report = (
                final_log
                if receipt["state"] == "succeeded"
                and final_log.is_file()
                and not final_log.is_symlink()
                else run / "diagnostics.log"
            )
            with report.open("rb") as stream:
                raw_log = stream.read(_LIMIT).decode("utf-8", errors="replace")
            transcript = read_transcript(raw_log, selected["inputs"], selected["root"])
            receipt["diagnostics"].extend(transcript.diagnostics)
            receipt["locations"].extend(item.to_dict() for item in transcript.findings)
        _private_json(run / "receipt.json", receipt)
        from .notebook_paper_prism import record_build_outcome

        record_build_outcome(project, state, receipt, log_text=raw_log)
    return _status(project, receipt)


def _builds(project: NotebookProject, state: Path) -> list[dict]:
    result = []
    try:
        current = _inventory(project)
    except (PaperError, ValueError, OSError):
        current = None
    for index, build_directory in enumerate(state.iterdir()):
        if index >= 4096:
            raise PaperError("build receipt inventory limit")
        if (
            build_directory.name.startswith("build-")
            and (build_directory / "receipt.json").is_file()
        ):
            path = build_directory / "receipt.json"
            record = _read_json(path)
            record["stale"] = record["inputs"] != current
            record.setdefault("started_at_ns", path.stat().st_mtime_ns)
            result.append(record)
    return sorted(result, key=lambda item: (item["started_at_ns"], item["id"]))


def read_artifact(path: Path) -> bytes:
    """A finished file of a build, which the paper's own source has shaped. A link or a pipe is none."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        raise PaperError(f"build result cannot be opened: {path.name} ({error.strerror})") from error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise PaperError(f"build result is not a regular file: {path.name}")
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            content = stream.read(_FILE_LIMIT + 1)
    finally:
        os.close(descriptor)
    if len(content) > _FILE_LIMIT:
        raise PaperError(f"build result is too large: {path.name}")
    return content


def _navigation(project: NotebookProject, state: Path, action: str, params: dict) -> dict:
    receipt = _read_json(state / ("build-" + require_id(params["build_id"])) / "receipt.json")
    if receipt["state"] != "succeeded" or _status(project, receipt)["stale"]:
        raise PaperError("pdf_older_than_source")
    pdf = Path(receipt["pdf"])
    stage = state / ("build-" + receipt["id"]) / "stage"
    sync = pdf.with_suffix(".synctex.gz")
    if (
        digest(read_artifact(pdf)) != receipt["pdf_sha256"]
        or digest(read_artifact(sync)) != receipt["synctex_sha256"]
    ):
        raise PaperError("mapping artifact changed")
    installation, tools = _tools(receipt.get("engine", "pdflatex"))
    names = source_names(receipt["inputs"])
    if action == "source_to_pdf":
        path = names.get(unicodedata.normalize("NFC", relative(params["path"])))
        if path is None:
            raise PaperError("unknown TeX source")
        line = int(params["line"])
        column = int(params.get("column", 1))
        source = recorded_source(sync, stage, path)
        if source is None:
            raise PaperError("source not used in this PDF")
        arguments = ["view", "-i", f"{line}:{column}:{source}", "-o", str(pdf)]
    else:
        page = int(params["page"])
        x, y = float(params["x"]), float(params["y"])
        arguments = ["edit", "-o", f"{page}:{x}:{y}:{pdf}"]
    code, output = _run(
        tools["synctex"],
        arguments,
        installation,
        stage,
        pdf.parent,
        cancel=None,
        deadline=time.monotonic() + 10,
    )
    if code:
        raise PaperError("PDF place lookup failed")
    results = []
    for match in re.findall(
        r"SyncTeX result begin(.*?)SyncTeX result end", output, flags=re.DOTALL
    ):
        entries = dict(line.split(":", 1) for line in match.splitlines() if ":" in line)
        if "Input" in entries:
            source = Path(entries["Input"])
            source = source if source.is_absolute() else pdf.parent / source
            if not source.resolve().is_relative_to(stage):
                raise PaperError("PDF names a source outside its build")
            mapped = str(source.resolve().relative_to(stage))
            entries["Input"] = names.get(unicodedata.normalize("NFC", mapped), mapped)
        results.append(entries)
    if not results:
        raise PaperError("line_not_in_pdf" if action == "source_to_pdf" else "place_not_in_source")
    return {"build_id": receipt["id"], "results": results}


def dispatch(project: NotebookProject, state: Path, action: str, params: dict) -> dict:
    if action == "engines":
        probe = params.get("probe", True)
        if type(probe) is not bool:
            raise PaperError("invalid probe flag")
        return detect_engines(probe=probe)
    if action == "build_preview":
        selected = preview(project, state, params)
        return {**selected, "asks": unapproved(state, selected, _builds(project, state))}
    if action == "build":
        return build(project, state, params)
    if action == "builds":
        return {"builds": _builds(project, state)}
    if action == "cancel":
        run = state / ("build-" + require_id(params["build_id"]))
        if not (run / "receipt.json").is_file():
            raise PaperError("unknown build ID")
        (run / "cancel").touch(exist_ok=True)
        return {"state": "cancellation_requested"}
    if action in {"pdf", "pdf_preview", "pdf_copy"}:
        receipt = _read_json(state / ("build-" + require_id(params["build_id"])) / "receipt.json")
        if receipt["state"] != "succeeded":
            raise PaperError("PDF unavailable")
        source = Path(receipt["pdf"])
        content = read_artifact(source)
        if digest(content) != receipt["pdf_sha256"]:
            raise PaperError("PDF changed")
        if action == "pdf":
            if len(content) > 16 * 1024 * 1024:
                raise PaperError("PDF exceeds viewer size limit")
            return {
                "base64": base64.b64encode(content).decode("ascii"),
                "sha256": receipt["pdf_sha256"],
                "stale": _status(project, receipt)["stale"],
            }
        target = relative(params["path"])
        if not target.endswith(".pdf"):
            raise PaperError("PDF target required")
        portable = params.get("portable", False)
        if type(portable) is not bool:
            raise PaperError("invalid PDF option")
        if portable:
            from .notebook_pdf import static_copy

            content = static_copy(content)
        body = {
            "build_id": receipt["id"],
            "pdf_sha256": receipt["pdf_sha256"],
            "copy_sha256": digest(content),
            "portable": portable,
            "path": target,
            "stale": _status(project, receipt)["stale"],
            "project_revision": project.read().revision,
        }
        response = {**body, "approval_digest": digest(canonical(body))}
        if action == "pdf_preview":
            if portable:
                response["base64"] = base64.b64encode(content).decode("ascii")
            return response
        if params["approval_digest"] != response["approval_digest"]:
            raise PaperError("PDF copy preview stale")
        with directory(project, target) as (descriptor, filename):
            fd = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=descriptor,
            )
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(descriptor)
        return response
    if action in {"source_to_pdf", "pdf_to_source"}:
        return _navigation(project, state, action, params)
    raise PaperError("unknown paper action")
