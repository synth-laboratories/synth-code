"""Build and manage the paired macOS application from bundled Swift sources."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distributions, version
from pathlib import Path
from typing import Any

from .desktop_notebook import APP_SCRIPTS as NOTEBOOK_SCRIPTS
from .desktop_notebook import STUDIO_PANELS as NOTEBOOK_STUDIO_PANELS
from .desktop_notebook import (
    NotebookPlan,
    NotebookSources,
)
from .desktop_notebook import plan as plan_notebook
from .desktop_notebook import render_studio_html as render_notebook_studio_html
from .desktop_notebook import stage as stage_notebook
from .edition import BUILD_EDITION, Edition
from .known_notebooks import installed_owner
from .limits import LIMITS
from .process_group import signal_group

__all__ = [
    "BUNDLE_ID",
    "NAME",
    "NOTEBOOK_SCRIPTS",
    "NOTEBOOK_STUDIO_PANELS",
    "REQUIRED_ASSETS",
    "RESOURCES",
    "SIGN",
    "SOURCE",
    "SWIFT_SOURCES",
    "parsers",
    "render_notebook_studio_html",
    "run",
]

BUNDLE_ID = "ai.usesynth.code.SideAngel.local"
NAME = "Synth Code"
SOURCE = Path(__file__).with_name("desktop_src")
SIGN = "/usr/bin/codesign"
XCRUN = "/usr/bin/xcrun"
OPEN = "/usr/bin/open"
ATTACH_MANIFEST_BYTES_MAX = LIMITS.desktop_attach_manifest_bytes_max
ATTACH_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

# Reviewed public v0.0.6 Swift source set compiled into Synth Code.app.
SWIFT_SOURCES: tuple[str, ...] = (
    "App.swift", "AuthSession.swift", "AutomationCard.swift", "AutomationDrawer.swift",
    "AutomationGraph.swift", "StandingStack.swift", "BlockAnswerFetch.swift", "BlockContract.swift",
    "BlockPanel.swift", "BlockPanelModel.swift", "EvidenceDocument.swift", "EvidencePanel.swift",
    "LocalJob.swift",
    "McpAppsWebViewBridge.swift",  # release:mcp
    "SessionStream.swift", "PluginModels.swift", "PanelChips.swift", "PanelOpeners.swift",
    "PanelPill.swift", "InlinePlace.swift", "InlineViewCard.swift", "InlineViewHost.swift",
    "ResultCard.swift", "ResultCardView.swift", "RunPlan.swift",
    "LocalModelStatus.swift", "ResearchComparison.swift", "ThreadFrameDecoder.swift",
    "PanelPillActions.swift", "PanelPillRow.swift", "PanelPillWindow.swift", "AgentIncident.swift",
    "AgentMessages.swift", "AgentRoster.swift", "RoleAccess.swift", "StatusMenu.swift",
    "ToolCallRow.swift", "ThreadStates.swift", "RecordedThreads.swift", "ComposerMenu.swift",
    "ComposerCommands.swift", "ChangeQueue.swift", "SessionCopy.swift", "SwarmDetail.swift",
    "BoxWorkflowDetail.swift", "ThreadLinkPopover.swift", "ChautauquaInspector.swift",
    "ChautauquaPrism.swift", "ApprovalCard.swift", "ApprovalReview.swift", "ConversationTable.swift",
    "PillManager.swift", "CodexTurns.swift", "SearchResult.swift", "FormulaPictures.swift",
    "FormulaReader.swift", "PluginConfirmation.swift", "UsageReader.swift", "UsageCard.swift",
    "UsageDocument.swift", "KeptDrafts.swift", "Notifier.swift", "SpokenDraft.swift",
    "PanelHeader.swift", "BlockStanding.swift", "StateMark.swift", "BridgePushCoordinator.swift",
    "BridgeStream.swift", "CliBootstrap.swift", "CodePane.swift", "CodeScreen.swift", "Codex.swift",
    "Desktop.swift", "Input.swift", "LocalModel.swift", "Manager.swift", "ModelPickerPopover.swift",
    "PanelLayout.swift", "Pill.swift", "PluginsView.swift", "PortalsView.swift", "Presence.swift",
    "ResearchLiteViews.swift", "ResearchRecords.swift", "Runtime.swift", "Settings.swift",
    "SignInPlace.swift", "ExtraFolder.swift", "SecurityDialogs.swift", "Setup.swift",
    "VisualPanel.swift", "Windows.swift",
)
RESOURCES: tuple[str, ...] = ("SynthCode.icns", "Models.json", "ModelRunner.py")
REQUIRED_ASSETS: tuple[str, ...] = ("Info.plist", "SideAngel.entitlements", *RESOURCES)


@dataclass(frozen=True, slots=True)
class _NotebookAssets:
    swift_files: tuple[Path, ...]
    plan: NotebookPlan


def parsers(parser: Any) -> None:
    """Register `synth-code desktop` subcommands."""
    commands = parser.add_subparsers(dest="desktop_action", required=True)
    for name in ("install", "update", "doctor", "open", "uninstall"):
        command = commands.add_parser(name)
        if name != "uninstall" and BUILD_EDITION is Edition.BETA:
            selector = command.add_mutually_exclusive_group()
            selector.add_argument("--ui-v2", dest="ui_v2", action="store_true", default=None,
                                  help="Select the pinned local v2 desktop")
            selector.add_argument("--no-ui-v2", dest="ui_v2", action="store_false",
                                  help="Select the original desktop")
        command.add_argument(
            "--applications-dir",
            type=Path,
            default=Path.home() / "Applications",
            help="Directory that holds Synth Code.app (default: ~/Applications)",
        )
        if name == "open":
            command.add_argument(
                "--attach",
                action="store_true",
                help="Attach the selected CLI run on launch",
            )
            if BUILD_EDITION is Edition.BETA:
                command.add_argument(
                    "--include-run", action="append", metavar="RUN",
                    help="Also list this recorded v2 workspace run. Repeat for up to 99 additional runs.",
                )
            command.add_argument(
                "--also-attach",
                type=Path,
                metavar="PATH",
                help="Attach a second ready local run from a JSON manifest",
            )


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _distribution_version() -> str:
    # Prefer the package's own pyproject.toml or co-located dist-info over
    # an unrelated synth-code distribution elsewhere on sys.path.
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        parsed = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        project = parsed.get("project", {})
        found = project.get("version")
        if project.get("name") == "synth-code" and isinstance(found, str) and found:
            return found
    package_root = Path(__file__).resolve().parents[1]
    for dist in distributions(path=[str(package_root)]):
        name = (dist.metadata.get("Name") or "").lower().replace("_", "-")
        if name == "synth-code" and dist.version:
            return dist.version
    try:
        return version("synth-code")
    except PackageNotFoundError:
        return "0.0.0"


def _source_dir() -> Path:
    if (SOURCE / "App.swift").is_file():
        root = SOURCE
    elif BUILD_EDITION is Edition.BETA:
        checkout = Path(__file__).resolve().parents[2] / "macos" / "SideAngel"
        if not (checkout / "App.swift").is_file():
            raise ValueError("Missing desktop sources. Install the desktop-enabled Synth Code wheel.")
        root = checkout
    else:
        raise ValueError("Missing desktop sources. Install the desktop-enabled Synth Code wheel.")
    missing = [name for name in (*SWIFT_SOURCES, *REQUIRED_ASSETS) if not (root / name).is_file()]
    if missing:
        raise ValueError(f"Incomplete desktop sources; missing: {', '.join(missing)}")
    return root


def _client_executable() -> Path:
    candidates = [
        Path(sysconfig.get_path("scripts")) / "synth-code",
        Path(sys.executable).with_name("synth-code"),
    ]
    which = shutil.which("synth-code")
    if which:
        candidates.append(Path(which))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ValueError("Could not locate the synth-code CLI executable.")


_ORIG_SUBPROCESS_RUN = subprocess.run


def _terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    """Stop PROC's process group cleanly: SIGTERM -> grace -> SIGKILL."""
    # communicate() may time out on a pipe inherited by a grandchild even
    # after the leader exits. Only the disappearance of the group proves exit.
    grace = LIMITS.rex_lua_listener_stop_grace_seconds
    for stop in (signal.SIGTERM, signal.SIGKILL):
        if not signal_group(proc.pid, stop):
            break
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=LIMITS.transport_child_exit_seconds)


def _run_bounded(
    argv: Sequence[str],
    *,
    timeout: float,
    capture_output: bool = False,
    stdout: int | None = None,
    text: bool = False,
    check: bool = False,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run ARGV in a dedicated session with bounded timeout and process-group teardown."""
    cmd = list(argv)
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        kwargs: dict[str, Any] = {
            "timeout": timeout,
            "start_new_session": True,
        }
        if capture_output:
            kwargs["capture_output"] = True
        elif stdout is not None:
            kwargs["stdout"] = stdout
        if text:
            kwargs["text"] = True
        if env is not None:
            kwargs["env"] = dict(env)
        return subprocess.run(cmd, check=check, **kwargs)

    stdout_pipe = subprocess.PIPE if capture_output else stdout
    stderr_pipe = subprocess.PIPE if capture_output else None
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=stdout_pipe,
        stderr=stderr_pipe,
        text=text,
        env=dict(env) if env is not None else None,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        with suppress(OSError, subprocess.SubprocessError):
            proc.communicate(timeout=LIMITS.transport_child_exit_seconds)
        raise
    except BaseException:
        _terminate_process_group(proc)
        raise
    result: subprocess.CompletedProcess[Any] = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=out, stderr=err)
    return result


def _toolchain() -> tuple[str, str]:
    try:
        compiler_probe = _run_bounded(
            [XCRUN, "--find", "swiftc"],
            timeout=LIMITS.account_http_timeout_seconds,
            capture_output=True,
            text=True,
            check=False,
        )
        sdk_probe = _run_bounded(
            [XCRUN, "--sdk", "macosx", "--show-sdk-path"],
            timeout=LIMITS.account_http_timeout_seconds,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Timed out probing Apple Command Line Tools.") from exc
    compiler = compiler_probe.stdout.strip()
    sdk = sdk_probe.stdout.strip()
    if compiler_probe.returncode or not compiler or sdk_probe.returncode or not sdk or not Path(sdk).is_dir():
        raise ValueError("Install Apple Command Line Tools with xcode-select --install.")
    return compiler, sdk


def _owned(app: Path) -> dict[str, Any] | None:
    if app.is_symlink():
        raise ValueError(f"Refusing a symlink at {app}")
    if not app.exists():
        return None
    if not app.is_dir():
        raise ValueError(f"Unmanaged application at {app}. Choose another --applications-dir.")
    contents = app / "Contents"
    plist_path = contents / "Info.plist"
    if contents.is_symlink() or plist_path.is_symlink():
        raise ValueError(f"Refusing a symlink inside {app}")
    if not plist_path.is_file():
        raise ValueError(f"Unmanaged application at {app}. Choose another --applications-dir.")
    try:
        info = plistlib.loads(plist_path.read_bytes())
    except plistlib.InvalidFileException as exc:
        raise ValueError(f"Unmanaged application at {app}. Choose another --applications-dir.") from exc
    if not isinstance(info, dict) or info.get("CFBundleIdentifier") != BUNDLE_ID or info.get("SynthCodeLocalBuild") is not True:
        raise ValueError(f"Unmanaged application at {app}. Choose another --applications-dir.")
    return info


def _running_app_pids(app: Path) -> list[int]:
    """Return PIDs of processes whose executable resides inside `app/Contents/MacOS/`."""
    macos_dir = app.resolve() / "Contents" / "MacOS"
    if not macos_dir.is_dir():
        return []
    prefix = str(macos_dir) + os.sep
    try:
        probe = _run_bounded(
            ["/bin/ps", "-axo", "pid=,comm="],
            timeout=LIMITS.client_hello_timeout_seconds,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if probe.returncode != 0:
        return []
    pids: list[int] = []
    self_pid = os.getpid()
    for line in probe.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid == self_pid:
            continue
        if parts[1].strip().startswith(prefix):
            pids.append(pid)
    return sorted(pids)


def _require_not_running(app: Path, action: str) -> None:
    """Refuse to replace or remove an app bundle while processes rooted inside it are running (W26E-02)."""
    pids = _running_app_pids(app)
    if pids:
        pid_list = ", ".join(str(pid) for pid in pids)
        raise ValueError(
            f"Refusing to {action} {app} while it is running (PID {pid_list}). "
            f"Quit {NAME} first and retry."
        )


def _verify(app: Path) -> None:
    _run_bounded(
        [SIGN, "--verify", "--deep", "--strict", str(app)],
        timeout=LIMITS.oauth_http_timeout_seconds,
        check=True,
    )


def _publish(staged: Path, app: Path, replacing: bool) -> None:
    # Darwin's exclusive rename prevents overwrites. Swap retains the old
    # bundle in the temporary directory until the new one is in place.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    swap, exclusive = 2, 4
    if rename(os.fsencode(staged), os.fsencode(app), swap if replacing else exclusive):
        raise OSError(ctypes.get_errno(), "Could not install desktop", str(app))


@contextmanager
def _install_stage(
    app: Path, previous: dict | None, prefix: str, validate: Callable[[Path], None],
) -> Iterator[Path]:
    """Keep the previous app until the actual destination, including its signature, passes."""
    app.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=app.parent, prefix=prefix))
    staged = scratch / app.name
    keep = False
    try:
        original = app.lstat() if previous is not None else None
        yield staged
        validate(staged)
        if _owned(app) != previous or (original and not os.path.samestat(original, app.lstat())):
            raise ValueError("Application changed during staging.")
        if previous is not None:
            _require_not_running(app, "replace")
        incoming = staged.lstat()
        _publish(staged, app, previous is not None)
        keep = True
        try:
            if original and not os.path.samestat(original, staged.lstat()):
                raise ValueError("Application changed during exchange.")
            validate(app)
            if not os.path.samestat(incoming, app.lstat()):
                raise ValueError("Application changed after exchange.")
        except BaseException:
            # Do not exchange a concurrent install. Preserve both locations on failed recovery.
            try:
                if not os.path.samestat(incoming, app.lstat()):
                    raise ValueError("Another install changed the desktop.")
                if original is None:
                    _publish(app, staged, False)
                else:
                    _publish(staged, app, True)
                    if not os.path.samestat(original, app.lstat()) or _owned(app) != previous:
                        raise ValueError("The previous desktop changed during recovery.")
            except (OSError, ValueError) as exc:
                raise ValueError(f"Desktop recovery incomplete. Staging folder retained at {scratch}") from exc
            keep = False
            raise
        keep = False
    finally:
        if not keep:
            shutil.rmtree(scratch)


def _require_regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or invalid {label}: {path}")
    return path


def _detect_notebook_assets(source_dir: Path) -> _NotebookAssets | None:
    swift_files = tuple(sorted(source_dir.glob("Notebook*.swift")))
    studio_dir = source_dir / "NotebookStudio"
    if not swift_files and not studio_dir.exists():
        return None
    if not swift_files or studio_dir.is_symlink() or not studio_dir.is_dir():
        raise ValueError("Incomplete notebook desktop sources: both Notebook*.swift and NotebookStudio/ are required.")
    for swift_path in swift_files:
        _require_regular_file(swift_path, "Notebook Swift source")
    if source_dir == SOURCE:
        sources = NotebookSources.distribution(Path(__file__).resolve().parent)
    else:
        sources = NotebookSources.checkout(Path(__file__).resolve().parents[2])
    return _NotebookAssets(swift_files=swift_files, plan=plan_notebook(sources))


def _notebook_local_config(app: Path) -> dict[str, str]:
    state_dir = installed_owner(Path.home(), os.environ).resolve()
    library_dir = state_dir.with_name("library")
    resolved_app = app.resolve(strict=False)
    for directory in (state_dir, library_dir):
        if directory.is_relative_to(resolved_app):
            raise ValueError("Notebook state and library paths must stay outside the application bundle.")
    return {
        "SYNTH_NOTEBOOK_PYTHON": str(Path(sys.executable).resolve()),
        "SYNTH_NOTEBOOK_STATE": str(state_dir),
        "SYNTH_NOTEBOOK_LIBRARY": str(library_dir),
        "SYNTH_NOTEBOOK_HOST_HOME": str(Path.home().resolve()),
    }


def _metadata(client: Path, source_dir: Path) -> dict[str, Any]:
    sources = {name: _digest(source_dir / name) for name in sorted((*SWIFT_SOURCES, *REQUIRED_ASSETS))}
    notebook = _detect_notebook_assets(source_dir)
    if notebook is not None:
        for path in notebook.swift_files:
            sources[path.name] = _digest(path)
        for path in notebook.plan.studio_files:
            sources[f"NotebookStudio/{path.name}"] = _digest(path)
        for item in notebook.plan.files:
            sources[f"Notebook/{item.target}"] = _digest(item.source)
        sources["Notebook/katex.min.js"] = _digest(notebook.plan.katex)
    manifest_digest = hashlib.sha256(
        json.dumps(sources, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    metadata: dict[str, Any] = {
        "CFBundleExecutable": NAME,
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleShortVersionString": _distribution_version(),
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": "15.0",
        "SynthCodeLocalBuild": True,
        "SynthCodeClientPath": str(client),
        "SynthCodeClientSHA256": _digest(client),
        "SynthCodeSourceSHA256": manifest_digest,
        "SynthCodeSourceManifest": sources,
    }
    if notebook is not None:
        metadata["LSUIElement"] = False
        metadata["SynthCodeNotebookIncluded"] = True
    return metadata


def _build(
    app: Path,
    metadata: dict[str, Any],
    previous: dict[str, Any] | None,
    source_dir: Path,
    compiler: str,
    sdk: str,
) -> None:
    notebook = _detect_notebook_assets(source_dir)
    client = Path(metadata["SynthCodeClientPath"])

    def validate(target: Path) -> None:
        _verify(target)
        info = _owned(target)
        if info is None or any(info.get(key) != value for key, value in metadata.items()):
            raise ValueError("The desktop bundle changed during installation.")
        if _metadata(client, source_dir) != metadata:
            raise ValueError("Desktop inputs changed during build. Retry the install.")

    with _install_stage(app, previous, ".synth-build-", validate) as staged:
        scratch_dir = staged.parent
        module_cache = scratch_dir / "module-cache"
        build_tmp = scratch_dir / "tmp"
        module_cache.mkdir()
        build_tmp.mkdir()
        contents = staged / "Contents"
        resources = contents / "Resources"
        macos_dir = contents / "MacOS"
        resources.mkdir(parents=True)
        macos_dir.mkdir()

        info = plistlib.loads((source_dir / "Info.plist").read_bytes())
        info.update(metadata)
        (contents / "Info.plist").write_bytes(plistlib.dumps(info))
        for resource in RESOURCES:
            shutil.copyfile(source_dir / resource, resources / resource)
        if notebook is not None:
            stage_notebook(notebook.plan, resources, _notebook_local_config(app))

        print(f"Building {NAME} {info['CFBundleShortVersionString']} locally…", flush=True)
        swift_files = [str(source_dir / name) for name in SWIFT_SOURCES]
        extra_flags: list[str] = []
        if str(source_dir / "McpAppsWebViewBridge.swift") in swift_files:  # release:mcp
            extra_flags.extend(("-D", "SYNTH_MCP_APPS"))  # release:mcp
        if notebook is not None:
            swift_files.extend(str(path) for path in notebook.swift_files)
            extra_flags.extend(("-D", "SYNTH_NOTEBOOK"))
        build_env = {**os.environ, "CLANG_MODULE_CACHE_PATH": str(module_cache), "TMPDIR": str(build_tmp)}
        _run_bounded(
            [
                compiler,
                "-sdk",
                sdk,
                "-module-cache-path",
                str(module_cache),
                "-O",
                "-warnings-as-errors",
                "-j",
                "2",
                "-swift-version",
                "5",
                "-parse-as-library",
                "-target",
                "arm64-apple-macosx15.0",
                *extra_flags,
                *swift_files,
                "-o",
                str(macos_dir / NAME),
            ],
            timeout=LIMITS.policy_build_timeout_seconds,
            check=True,
            env=build_env,
        )
        _run_bounded(
            [
                SIGN,
                "--force",
                "--sign",
                "-",
                "--timestamp=none",
                "--entitlements",
                str(source_dir / "SideAngel.entitlements"),
                str(staged),
            ],
            timeout=LIMITS.oauth_http_timeout_seconds,
            check=True,
        )


def _check_platform() -> None:
    min_macos_major = 15
    version_text = platform.mac_ver()[0]
    major = int(version_text.split(".", 1)[0]) if version_text and version_text.split(".", 1)[0].isdigit() else 0
    if platform.system() != "Darwin" or platform.machine() != "arm64" or major < min_macos_major:
        raise ValueError("Desktop requires Apple silicon and macOS 15 or later.")


def _unique_json_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate field in --also-attach manifest: {key!r}")
        fields[key] = value
    return fields


def _attach_directory(value: str, field: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError(
            f"--also-attach {field} must be an existing absolute directory without symlinks."
        )
    return path


def _secondary_connection(path: Path, primary: dict[str, Any]) -> dict[str, Any]:
    from .session import state_for

    path = path.absolute()
    if path.resolve(strict=True) != path:
        raise ValueError("--also-attach manifest path must not contain symlinks.")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("--also-attach manifest must be a regular file.")
        data = stream.read(ATTACH_MANIFEST_BYTES_MAX + 1)
    if len(data) > ATTACH_MANIFEST_BYTES_MAX:
        raise ValueError("--also-attach manifest exceeds its byte limit.")
    try:
        fields = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_json_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("--also-attach manifest must be a UTF-8 JSON object.") from error
    if not isinstance(fields, dict) or set(fields) != {"workspace", "run", "state"}:
        raise ValueError("--also-attach manifest requires exactly workspace, run, and state.")
    if any(not isinstance(value, str) or not value or "\0" in value for value in fields.values()):
        raise ValueError("--also-attach manifest fields must be nonempty strings without NULs.")
    workspace = _attach_directory(fields["workspace"], "workspace")
    state = _attach_directory(fields["state"], "state")
    run = fields["run"]
    if not ATTACH_RUN.fullmatch(run):
        raise ValueError("--also-attach run must be a local run identifier.")
    if workspace.is_relative_to(state) or state.is_relative_to(workspace):
        raise ValueError("--also-attach workspace and state directories must be separate.")
    primary_workspace = Path(primary["workspace"])
    primary_state = (
        Path(primary["state"]) if "state" in primary else state_for(primary_workspace).resolve()
    )
    if workspace == primary_workspace and run == primary["run"]:
        raise ValueError("--also-attach duplicates the primary workspace and run.")
    if state == primary_state and workspace != primary_workspace:
        raise ValueError("--also-attach state cannot be shared across workspaces.")
    return {
        "workspace": str(workspace),
        "run": run,
        "state": str(state),
        "executable": primary["executable"],
        "digest": primary["digest"],
    }


def _verify_secondary_server(connection: dict[str, Any]) -> None:
    from .client import Client
    from .session import check_runtime_identity, expected_runtime_sha256

    state = Path(connection["state"])
    socket = state / "agent.sock"
    if not stat.S_ISSOCK(socket.lstat().st_mode):
        raise ValueError(f"--also-attach expected a local server socket at {socket}.")
    with Client(state, connection["run"]) as client:
        status = client.send("describe")
        if Path(status["target"]).resolve(strict=True) != Path(connection["workspace"]):
            raise ValueError("--also-attach server belongs to a different workspace.")
        check_runtime_identity(state, status, expected_runtime_sha256(state))
        if client.send("snapshot")["profile"] is None:
            raise ValueError("--also-attach run has no ready session.")


def _open_app(app: Path, args: dict[str, Any], client: Path, metadata: dict[str, Any]) -> None:
    command = [OPEN, str(app), "--args", "-workspaceOnLaunch", "YES"]
    also_attach = args.get("also_attach")
    if also_attach is not None and not args.get("attach"):
        raise ValueError("--also-attach requires --attach.")
    if args.get("attach"):
        workspace = Path(args["workspace"]).resolve()
        connection: dict[str, Any] = {
            "workspace": str(workspace),
            "run": args["run"],
            "executable": str(client),
            "digest": metadata["SynthCodeClientSHA256"],
        }
        if args.get("state"):
            connection["state"] = str(Path(args["state"]).resolve())
        connections = [connection]
        if also_attach is not None:
            secondary = _secondary_connection(also_attach, connection)
            _verify_secondary_server(secondary)
            connections.append(secondary)
        serve = [str(client), "--local-client", "--workspace", connection["workspace"], "--run", connection["run"]]
        if "state" in connection:
            serve.extend(["--state", connection["state"]])
        receipt = _run_bounded(
            [*serve, "serve"],
            timeout=LIMITS.daemon_startup_timeout_seconds,
            stdout=subprocess.PIPE,
            check=True,
        )
        if json.loads(receipt.stdout).get("ready") is not True:
            raise ValueError("Workspace server unavailable.")
        # Read usage for the attached CLI account. Desktop login and logout
        # continue to operate on the app's own account.
        home = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        command[1:1] = ["--env", f"SYNTH_ATTACHED_USAGE_HOME={Path(home).expanduser().resolve()}"]
        data = json.dumps(connections).encode("utf-8").hex()
        command.extend(["-noHistory", "YES", "-connections", f"<{data}>"])
    _run_bounded(command, timeout=LIMITS.oauth_http_timeout_seconds, check=True)


def _manage(args: dict[str, Any]) -> None:
    _check_platform()
    applications_dir = args["applications_dir"].expanduser().resolve()
    app = applications_dir / f"{NAME}.app"
    action = args["desktop_action"]
    previous = _owned(app)
    if action == "uninstall":
        if previous is not None:
            _require_not_running(app, "uninstall")
            shutil.rmtree(app)
            print(f"Removed {app}. Session data retained.")
        return

    if BUILD_EDITION is Edition.BETA:
        from . import desktop_canary

        if desktop_canary.selected(args, previous):
            client = _client_executable().resolve(strict=True)
            version = _distribution_version()
            if action in ("install", "update"):
                if previous is not None:
                    _require_not_running(app, action)
                desktop_canary.install(app, previous, client, version)
                print(f"Installed {app} · v2")
            elif action == "open":
                desktop_canary.open_app(app, args, client, version)
            else:
                desktop_canary.verify(app, client, version)
                print(f"Verified {NAME} {version} · v2 package and CLI match")
            return
    elif args.get("ui_v2") is not None or args.get("include_run"):
        raise ValueError("The v2 desktop is unavailable in this edition.")

    if args.get("include_run"):
        raise ValueError("--include-run requires a v2 desktop.")
    source_dir = _source_dir()
    client = _client_executable().resolve(strict=True)
    metadata = _metadata(client, source_dir)
    current = previous is not None and all(previous.get(key) == value for key, value in metadata.items())

    if action in ("install", "update", "doctor"):
        compiler, sdk = _toolchain()
        if action == "doctor":
            print(f"Swift compiler  {compiler}\nmacOS SDK       {sdk}\nCLI             {client}\nApplication     {app}")
        elif action == "update" or not current:
            if previous is not None:
                _require_not_running(app, action)
            _build(app, metadata, previous, source_dir, compiler, sdk)
            print(f"Installed {app}")
            return

    if not current:
        raise ValueError("Desktop missing or out of date. Run synth-code desktop install.")
    _verify(app)
    if action == "open":
        _open_app(app, args, client, metadata)
    else:
        print(f"Verified {NAME} {metadata['CFBundleShortVersionString']} · local signature and CLI match")


def run(args: dict[str, Any], parser: Any) -> int:
    """Execute the parsed `synth-code desktop` command."""
    try:
        _manage(args)
    except subprocess.TimeoutExpired as exc:
        executable = exc.cmd[0] if isinstance(exc.cmd, (list, tuple)) and exc.cmd else str(exc.cmd)
        parser.error(f"{executable} timed out after {exc.timeout}s")
    except subprocess.CalledProcessError as exc:
        executable = exc.cmd[0] if isinstance(exc.cmd, (list, tuple)) and exc.cmd else str(exc.cmd)
        parser.error(f"{executable} failed with exit code {exc.returncode}")
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        parser.error(str(exc))
    return 0
