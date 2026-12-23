"""Gate provider calls on durable, workspace-local controller decisions."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from core import check, encode


def executable():
    bundled = Path(__file__).resolve().parents[2] / "bin/orchestra-cli"
    path = os.environ.get("SYNTH_RESEARCH_ORCHESTRA_CLI")
    if path is None:
        path = str(bundled) if bundled.is_file() else shutil.which("orchestra-cli")
    check(
        path
        and Path(path).is_absolute()
        and Path(path).is_file()
        and os.access(path, os.X_OK),
        "orchestra_cli_unavailable",
    )
    return path


def current(w, key):
    row = w.db.execute("SELECT receipt FROM decisions WHERE trial=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def decide(w, trial, kind, **fields):
    key, sha = trial["id"], trial["hash"]
    previous = current(w, key)
    check((previous is None) == (kind == "start"), "missing_or_duplicate_start")
    folder = w.home / "orchestra"
    check(not folder.is_symlink(), "unsafe_journal")
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (sha + ".journal")
    check(not path.is_symlink(), "unsafe_journal")
    check(not path.exists() if kind == "start" else path.is_file(), "journal_conflict")
    request = {"trial_digest": sha, "kind": kind, **fields}
    try:
        result = subprocess.run(
            [executable(), "rhodes", str(path)],
            input=encode(request).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            env={},
            cwd=folder,
        )
        check(
            result.returncode == 0 and len(result.stdout) <= 4096, "orchestra_refused"
        )
        receipt = json.loads(result.stdout)
    except (
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
        UnicodeError,
    ) as exc:
        raise ValueError("orchestra_failed") from exc
    check(isinstance(receipt, dict), "invalid_decision")
    if kind == "replay":
        check(
            encode(receipt) == encode({**previous, "parity": True}),
            "orchestra_diverged",
        )
        return receipt
    step = fields.get("step", -1) + 1
    decision = (
        "cancelled"
        if kind == "cancel"
        else ("complete" if step == trial["total"] else "dispatch")
    )
    expected = {
        "schema": "orchestra.rhodes.receipt.v1",
        "trial_digest": sha,
        "decision": decision,
        "step": step if decision == "dispatch" else None,
        "sequence": previous["sequence"] + 1 if previous else 1,
        "state_digest": receipt.get("state_digest"),
    }
    check(
        receipt == expected
        and type(receipt["sequence"]) is int
        and (receipt["step"] is None or type(receipt["step"]) is int)
        and isinstance(receipt["state_digest"], str)
        and re.fullmatch("[0-9a-f]{64}", receipt["state_digest"]),
        "invalid_decision",
    )
    w.db.execute("INSERT OR REPLACE INTO decisions VALUES(?,?)", (key, encode(receipt)))
    w.emit("rhodes", "orchestra." + decision, key, receipt)
    return receipt
