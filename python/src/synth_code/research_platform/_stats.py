"""Statistical helpers and exact Student-t critical values for matched evaluators."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

__all__ = ("SUPPORTED_CONFIDENCE_LEVELS", "paired_t_critical")

_T_TABLE_95: Final[Mapping[int, float]] = {
    1: 12.706204736, 2: 4.302652730, 3: 3.182446305, 4: 2.776445105, 5: 2.570581836,
    6: 2.446911851, 7: 2.364624252, 8: 2.306004135, 9: 2.262157163, 10: 2.228138852,
    11: 2.200985160, 12: 2.178812830, 13: 2.160368656, 14: 2.144786688, 15: 2.131449546,
    16: 2.119905299, 17: 2.109815578, 18: 2.100922040, 19: 2.093024054, 20: 2.085963447,
    21: 2.079613845, 22: 2.073873068, 23: 2.068657610, 24: 2.063898562, 25: 2.059538553,
    26: 2.055529439, 27: 2.051830516, 28: 2.048407142, 29: 2.045229642, 30: 2.042272456,
}

_T_TABLE_90: Final[Mapping[int, float]] = {
    1: 6.313751515, 2: 2.919985580, 3: 2.353363435, 4: 2.131846786, 5: 2.015048373,
    6: 1.943180281, 7: 1.894578605, 8: 1.859548038, 9: 1.833112933, 10: 1.812461123,
    11: 1.795884819, 12: 1.782287556, 15: 1.753050356, 20: 1.724718243, 25: 1.708140761,
    30: 1.697260887,
}

_T_TABLE_99: Final[Mapping[int, float]] = {
    1: 63.656741163, 2: 9.924843201, 3: 5.840909299, 4: 4.604094871, 5: 4.032142984,
    6: 3.707428021, 7: 3.499483297, 8: 3.355387331, 9: 3.249835542, 10: 3.169272673,
    11: 3.105806516, 12: 3.054539589, 15: 2.946712883, 20: 2.845339710, 25: 2.787435814,
    30: 2.749995654,
}

_Z_BY_CONFIDENCE: Final[Mapping[float, float]] = {
    0.90: 1.6448536269514722,
    0.95: 1.959963984540054,
    0.99: 2.5758293035489004,
}

SUPPORTED_CONFIDENCE_LEVELS: Final[frozenset[float]] = frozenset(_Z_BY_CONFIDENCE.keys())


def paired_t_critical(df: int, confidence_level: float = 0.95) -> float:
    """Return two-sided Student-t critical value for df >= 1 and confidence in {0.90, 0.95, 0.99}."""
    from .evaluators import EvaluatorError

    if type(df) is not int or df < 1:
        raise EvaluatorError("invalid_df", f"degrees of freedom must be int >= 1 (got {df!r}).")
    if confidence_level not in _Z_BY_CONFIDENCE:
        raise EvaluatorError(
            "unsupported_confidence_level",
            f"confidence_level must be one of {sorted(_Z_BY_CONFIDENCE)} (got {confidence_level!r}).",
        )
    table = {0.90: _T_TABLE_90, 0.95: _T_TABLE_95, 0.99: _T_TABLE_99}[confidence_level]
    if df in table:
        return table[df]
    z = _Z_BY_CONFIDENCE[confidence_level]
    g1 = (z**3 + z) / 4.0
    g2 = (5.0 * z**5 + 16.0 * z**3 + 3.0 * z) / 96.0
    g3 = (3.0 * z**7 + 19.0 * z**5 + 17.0 * z**3 - 15.0 * z) / 384.0
    return z + g1 / df + g2 / (df**2) + g3 / (df**3)
