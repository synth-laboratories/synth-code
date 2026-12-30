"""The `mcp_run` child: an offline, credential-free Python process that sees read tools as functions.

The child runs the model's script under the same isolation as `workspace_evaluator` (macOS
`sandbox-exec` deny-default profile, Linux `bwrap --unshare-all`): no network, no file reads outside
the interpreter, an environment of `LC_ALL=C` only, and resource limits. Its only channel out is a pair
of pipes to the parent `mcp_host` process; every bound function is one JSON frame on that pipe, and the
parent makes the real call. The bootstrap is stdlib-only so `-I -S` needs no site-packages.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

from .. import bubblewrap, bubblewrap_filter
from ..seatbelt import HOMEBREW_LIBRARIES

# Same rules as workspace_evaluator._MAC_PROFILE, without the snapshot: the child reads nothing but
# the interpreter. Network is denied by `(deny default)`.
_MAC_PROFILE: Final = """(version 1)
(deny default)
(allow process-fork process-exec)
(allow sysctl-read)
(allow file-read* (subpath "/System") (subpath "/usr/lib")
  (subpath (param "python"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom"))
(allow file-read-metadata)
"""

BOOTSTRAP: Final = r'''import json, keyword, linecache, os, resource, signal, sys, traceback
rpc_in = os.fdopen(int(sys.argv[1]), "r", encoding="utf-8")
rpc_out = os.fdopen(int(sys.argv[2]), "w", encoding="utf-8")
os.environ.pop("PWD", None)  # bwrap sets PWD=/ after --clearenv; the script sees LC_ALL=C only
setup = json.loads(rpc_in.readline())


def _limit(kind, value):
    try:
        resource.setrlimit(kind, (value, value))
    except (ValueError, OSError):
        pass  # macOS refuses to lower RLIMIT_AS; the wall clock and RLIMIT_CPU still hold


_limit(resource.RLIMIT_CPU, setup["cpu"])
_limit(resource.RLIMIT_AS, setup["memory"])
_limit(resource.RLIMIT_FSIZE, setup["output"] + 65536)
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)


class McpToolError(Exception):
    """A read call the host answered with an error; `code` is the host's typed code."""

    def __init__(self, code, cause):
        super().__init__(f"{code}: {cause}")
        self.code = code
        self.cause = cause


class _Stdout:
    def __init__(self, raw, cap):
        self.raw, self.left = raw, cap

    def write(self, text):
        data = str(text).encode("utf-8", "replace")
        keep = data[: max(self.left, 0)]
        self.left -= len(keep)
        if keep:
            self.raw.write(keep)
        return len(text)

    def flush(self):
        self.raw.flush()


sys.stdout = _Stdout(open(1, "wb", closefd=False), setup["output"])


def _frame(tool, arguments):
    rpc_out.write(json.dumps({"tool": tool, "arguments": arguments}) + "\n")
    rpc_out.flush()
    line = rpc_in.readline()
    if not line:
        os._exit(3)  # the parent ended the run
    reply = json.loads(line)
    if reply["ok"]:
        return reply["value"]
    raise McpToolError(reply["code"], reply["cause"])


class _Server:
    def __init__(self, name, reads, writes):
        self._name, self._reads, self._writes = name, frozenset(reads), frozenset(writes)

    def __getattr__(self, tool):
        if tool in self._reads or tool in self._writes:
            # A write is not callable here: the parent refuses the frame (mcp_run_write_refused).
            return lambda **arguments: _frame(tool, arguments)
        raise AttributeError(f"{self._name} has no read tool {tool!r}; read tools: {sorted(self._reads)}")

    def __dir__(self):
        return sorted(self._reads)


server = _Server(setup["server"], setup["reads"], setup["writes"])
namespace = {"__name__": "__mcp_run__", "McpToolError": McpToolError, "server": server}
if setup["server"].isidentifier() and not keyword.iskeyword(setup["server"]):
    namespace[setup["server"]] = server
source = setup["script"]
linecache.cache["<script>"] = (len(source), None, source.splitlines(True), "<script>")
status = 0
try:
    exec(compile(source, "<script>", "exec"), namespace)
except SystemExit as stop:
    status = 0 if stop.code in (None, 0) else 1
except BaseException as error:
    status = 1
    frames = [f for f in traceback.extract_tb(error.__traceback__) if f.filename == "<script>"]
    lines = [f"  line {f.lineno}: {(f.line or '').strip()}" for f in frames]
    sys.stderr.write("\n".join(["Traceback (script):", *lines, *traceback.format_exception_only(error)]).rstrip() + "\n")
finally:
    sys.stdout.flush()
os._exit(status)
'''


# bwrap runs the child as its own child and exits 128+N when the child dies by signal N; the bootstrap
# itself only ever exits 0 or 1, so these statuses can only mean a signal.
_BWRAP_SIGNAL_EXIT_BASE: Final = 128


def killed_by(status: int, signals: frozenset[int]) -> bool:
    """Whether the child's exit `status` (direct, or through bwrap) means it died by one of `signals`."""
    if status < 0:
        return -status in signals
    return sys.platform == "linux" and status - _BWRAP_SIGNAL_EXIT_BASE in signals


class SandboxUnsupported(Exception):
    """This host has no working offline sandbox; `run` refuses rather than run unsandboxed."""


def _bubblewrap() -> str:
    try:
        return bubblewrap.require()
    except bubblewrap.SandboxRefused as error:
        raise SandboxUnsupported(f"{sys.platform} ({error})") from error


def command(rpc_in: int, rpc_out: int) -> list[str]:
    """The sandboxed child command; `rpc_in`/`rpc_out` are the child's ends of the two pipes."""
    python = Path(sys.executable).resolve(strict=True)
    prefix = Path(sys.base_prefix).resolve(strict=True)
    entry = [str(python), "-I", "-S", "-B", "-c", BOOTSTRAP, str(rpc_in), str(rpc_out)]
    if sys.platform == "darwin":
        return ["/usr/bin/sandbox-exec", "-D", f"python={prefix}", "-p", _MAC_PROFILE + HOMEBREW_LIBRARIES, *entry]
    if sys.platform == "linux":
        wrapped = [_bubblewrap(), "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
                   "--dev", "/dev", "--proc", "/proc", "--chdir", "/", "--clearenv", "--setenv", "LC_ALL", "C"]
        system = ("/usr", "/bin", "/lib", "/lib64")
        for path in system:
            if Path(path).exists():
                wrapped.extend(("--ro-bind", path, path))
        if not any(prefix.is_relative_to(path) for path in system):
            wrapped.extend(("--ro-bind", str(prefix), str(prefix)))
        return bubblewrap_filter.closed([*wrapped, "--", *entry])
    raise SandboxUnsupported(sys.platform)
