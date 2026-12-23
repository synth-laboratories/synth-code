"""Constructed example analysis for the local notebook worker."""

import json
from pathlib import Path

raw = json.loads(Path("matched.json").read_text())
params = json.loads(Path("parameters.json").read_text())
baseline = {row["seed"]: row["score"] for row in raw["baseline"]["observations"]}
rows = [
    {
        "id": f"seed-{row['seed']}",
        "x": row["seed"],
        "y": (row["score"] - baseline[row["seed"]]) * params["scale"],
    }
    for row in raw["candidate"]["observations"]
]
print(json.dumps({"rows": rows}))
