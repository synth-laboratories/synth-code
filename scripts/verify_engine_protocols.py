#!/usr/bin/env python3
"""Check finite Engine V2 protocol models and require race witnesses."""

import argparse
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

MODELS = (
    ("subscribe_resync", ("prefixMatches", "recoveredMatchesFresh"), ("resyncCrossesCommit",)),
    (
        "turn_handoff",
        ("atMostOnce", "noStrandedSteer", "deliveryAuthority"),
        ("lateReplyAfterHandoff", "contendersRace"),
    ),
    (
        "ui_layout_cas",
        ("protectedSurface", "cas"),
        ("concurrentWriterRefused", "unsafeProposalRefused"),
    ),
    (
        "rex_split_custody",
        ("noBlindRetry", "noDuplicatePane", "renamedPaneSurvives", "installedCapabilityFence"),
        (
            "timeoutThenLookup", "provenRetry", "renameRacesClose",
            "installedRefusesClose", "installedMissingStaysInDoubt",
        ),
    ),
    (
        "hotswap_recovery",
        ("engineKeepsTurn", "engineKeepsApproval", "attachMatchesFresh", "noStaleInstall"),
        ("recoversAfterDetachedCommit", "oldSnapshotCrossesExec"),
    ),
)

SEED = "0x1234"
VERIFY_STEPS = 8
SAMPLE_STEPS = 18
SAMPLES = 2000


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quint", default="quint", help="Quint 0.35.0 executable")
    parser.add_argument("--model", choices=[model for model, _, _ in MODELS])
    parser.add_argument("--simulate", action="store_true", help="sample instead of model checking")
    args = parser.parse_args()
    quint = shutil.which(args.quint)
    if quint is None:
        parser.error(f"Quint executable not found: {args.quint}")
    quint = str(Path(quint).resolve())
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix=".engine-protocols-", dir=root) as scratch:
        for model, invariants, observations in MODELS:
            if args.model is not None and args.model != model:
                continue
            path = root / "specs" / f"{model}.qnt"
            print(f"Checking {model}", flush=True)
            simulation = [
                quint,
                "run",
                str(path),
                "--backend=typescript",
                f"--seed={SEED}",
                f"--max-samples={SAMPLES}",
                f"--max-steps={SAMPLE_STEPS}",
                "--verbosity=1",
                "--invariants",
                *invariants,
            ]
            if args.simulate:
                subprocess.run(simulation, cwd=scratch, check=True, timeout=120)
            else:
                subprocess.run(
                    [
                        quint,
                        "verify",
                        str(path),
                        f"--max-steps={VERIFY_STEPS}",
                        "--verbosity=1",
                        "--invariants",
                        *invariants,
                    ],
                    cwd=scratch,
                    check=True,
                    timeout=120,
                )
            for observation in observations:
                subprocess.run(
                    [*simulation, f"--observation={observation}"],
                    cwd=scratch,
                    check=True,
                    timeout=120,
                )


if __name__ == "__main__":
    main()
