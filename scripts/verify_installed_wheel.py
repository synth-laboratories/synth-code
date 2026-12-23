"""Check approval and journal behavior through the installed native runtime."""

import argparse
from importlib.metadata import version
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from synth_code.client import Client, Rejected


def verify(root: Path) -> None:
    state, workspace = root / "state", root / "workspace"
    state.mkdir(mode=0o700)
    workspace.mkdir(mode=0o700)
    launcher = Path(sys.executable).parent / "synth-code-daemon"
    client = Client(state, "release-smoke")
    daemon = subprocess.Popen([str(launcher), str(state), str(workspace)])
    try:
        deadline = time.monotonic() + 15
        while True:
            if daemon.poll() is not None:
                raise RuntimeError(f"installed daemon exited {daemon.returncode}")
            try:
                client.send("describe")
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

        client.send("start")
        expected = "Approved from the installed wheel.\n"
        edit = client.send("propose", effect="first-edit", name="notes.txt", content=expected)
        path = workspace / "notes.txt"
        try:
            client.send("execute", effect="first-edit")
        except Rejected as error:
            assert "approval_required" in str(error), error
        else:
            raise AssertionError("write executed before approval")
        assert not path.exists()
        client.send("approve", effect="first-edit", digest=edit["digest"])
        receipt = client.send("execute", effect="first-edit")
        assert receipt["outcome"] == "complete", receipt
        assert path.read_text() == expected
        client.send("execute", effect="first-edit")
        history = client.send("trace", after=0)
        assert sum(row["kind"] == "effect.succeeded" for row in history) == 1
    finally:
        if daemon.poll() is None:
            daemon.terminate()
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--macos-major", type=int)
    args = parser.parse_args()
    assert sys.version_info[:2] == (3, 11), sys.version
    installed = version("synth-code")
    assert installed == args.version, installed
    macos = platform.mac_ver()[0]
    if args.macos_major is not None:
        assert macos.partition(".")[0] == str(args.macos_major), macos
        assert platform.machine() == "arm64", platform.machine()
    with TemporaryDirectory(prefix="sc-wheel-") as name:
        verify(Path(name).resolve())
    print(f"Verified synth-code {installed} on Python {platform.python_version()} (macOS {macos})")


if __name__ == "__main__":
    main()
