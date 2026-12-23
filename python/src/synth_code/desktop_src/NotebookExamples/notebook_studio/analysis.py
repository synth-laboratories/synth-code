"""Per-world paired differences from the retained GEPA evaluation."""

import json
import math
from pathlib import Path

config = json.loads(Path("parameters.json").read_text())
comparison = json.loads(Path("craftax-r1.json").read_text())
rows = []
for index, record in enumerate(comparison["rows"], start=1):
    candidate = record["candidate"]
    baseline = record["baseline"]
    if candidate["seed"] != baseline["seed"]:
        raise ValueError("Unpaired seed")
    difference = candidate["score"] - baseline["score"]
    if abs(difference) <= max(math.ulp(candidate["score"]), math.ulp(baseline["score"])):
        difference = 0.0
    rows.append({"id": record["world"], "x": index, "y": config["scale"] * difference})
print(json.dumps({"rows": rows}))
