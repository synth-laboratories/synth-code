"""One provider step per Rhodes case, or the case's own fixture."""

from __future__ import annotations

from typing import Any

import model_step

__all__ = ["predict"]


def predict(spec: dict[str, Any], case: dict[str, Any]) -> tuple[str, dict[str, int] | None]:
    if spec["model"] == "fixture":
        return case["prediction"], None
    return model_step.step(spec, case["prompt"], stand_in="stand_in" in spec)
